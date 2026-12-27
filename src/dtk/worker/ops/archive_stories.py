"""Scan one author's Douyin 24-hour stories and archive them.

The web detail endpoint hides stories, so this is the only path that stores
them: the app story list (see :mod:`dtk.platforms.douyin.story`) needs the
logged-in identity's cookie, a registered app device and the numeric uid of
the author. New story ids are archived with ``is_story`` set, then queued for
download through the ordinary download path when ``watchlist.download_media``
is on - so a story that disappears after 24 hours stays on disk like any
other post.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import select, update

from dtk.core.errors import DtkError, InvalidParam
from dtk.core.logging import get_logger
from dtk.core.types import Platform
from dtk.db.models import ArchivedAuthor, ArchivedContent, Identity
from dtk.platforms.douyin import story
from dtk.services import archive, download_requests
from dtk.services.fetch import FetchContext
from dtk.worker import registry

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from dtk.worker.ops import OperationDeps

log = get_logger(__name__)


async def _authenticated_cookie(deps: OperationDeps, session: AsyncSession) -> str | None:
    """The cookie of an active, logged-in Douyin identity, or None.

    The app story list refuses an anonymous call (status 5, invalid parameter), so
    without a logged-in identity there is nothing to scan.
    """
    row = (
        (
            await session.execute(
                select(Identity)
                .where(
                    Identity.platform == Platform.DOUYIN.value,
                    Identity.authenticated.is_(True),
                    Identity.state == "active",
                    Identity.retired_at.is_(None),
                )
                .order_by(Identity.last_used_at.desc().nullslast())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if row is None or not row.cookies_encrypted:
        return None
    return deps.cipher.decrypt(row.cookies_encrypted, aad=str(row.id))


async def _web_numeric_uid(deps: OperationDeps, session: AsyncSession, sec_uid: str) -> str | None:
    """Read the numeric uid from the web profile read, for accounts whose app
    profile endpoint answers an empty body (some accounts do)."""
    fetch = deps.fetch
    if fetch is None:
        return None
    config = deps.config()
    call = registry.resolve("douyin.author_profile", {"sec_user_id": sec_uid}, config)
    captured: dict[str, str] = {}

    def capture(payload: Mapping[str, Any]) -> Any:
        model = call.parse(payload)
        user = payload.get("user") if isinstance(payload, Mapping) else None
        raw_uid = str((user or {}).get("uid") or "") if isinstance(user, Mapping) else ""
        if raw_uid.isdigit():
            captured["uid"] = raw_uid
        return model

    try:
        await fetch.fetch(
            session,
            call.platform,
            call.endpoint,
            call.params,
            parse=capture,
            cache_ttl=0,
            ctx=FetchContext(),
        )
    except DtkError as exc:
        log.warning("archive.stories.profile_error", author=sec_uid[:12], error=exc.code.value)
        return None
    except Exception as exc:  # a profile read must not sink the story scan
        log.warning(
            "archive.stories.profile_error",
            author=sec_uid[:12],
            error=f"{type(exc).__name__}: {str(exc)[:120]}",
        )
        return None
    return captured.get("uid")


async def _numeric_uid(
    deps: OperationDeps,
    session: AsyncSession,
    client: httpx.AsyncClient,
    device: story.MobileDevice,
    cookie: str,
    sec_uid: str,
) -> str | None:
    author = await session.get(ArchivedAuthor, (Platform.DOUYIN.value, sec_uid))
    if author is not None and author.numeric_uid:
        return author.numeric_uid
    uid = await story.resolve_numeric_uid(client, device, cookie, sec_uid)
    if uid is None:
        uid = await _web_numeric_uid(deps, session, sec_uid)
    if uid and author is not None:
        author.numeric_uid = uid
    return uid


async def run(
    deps: OperationDeps, session: AsyncSession, params: Mapping[str, Any]
) -> dict[str, Any]:
    config = deps.config()
    platform = str(params.get("platform") or Platform.DOUYIN.value)
    if platform != Platform.DOUYIN.value:
        raise InvalidParam("stories are only available for douyin")
    author_id = str(params.get("author_id") or "").strip()
    if not author_id:
        raise InvalidParam("author_id is required")

    cookie = await _authenticated_cookie(deps, session)
    if cookie is None:
        return {
            "platform": platform,
            "author_id": author_id,
            "skipped": "no authenticated douyin identity",
        }

    async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
        device = await story.ensure_device(session, client)
        numeric_uid = await _numeric_uid(deps, session, client, device, cookie, author_id)
        if not numeric_uid:
            return {
                "platform": platform,
                "author_id": author_id,
                "skipped": "numeric uid could not be resolved",
            }
        items = await story.fetch_story_items(client, device, cookie, numeric_uid)

        existing: set[str] = set()
        if items:
            ids = [str(item["aweme_id"]) for item in items]
            existing = set(
                (
                    await session.execute(
                        select(ArchivedContent.content_id).where(
                            ArchivedContent.platform == platform,
                            ArchivedContent.content_id.in_(ids),
                            ArchivedContent.is_story.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )

        contents = []
        skipped: list[str] = []
        for item in items:
            item_id = str(item["aweme_id"])
            if item_id in existing:
                continue
            try:
                if story.is_video_story(item):
                    video = item.get("video") or {}
                    play_addr = video.get("play_addr") or {}
                    uri = str(play_addr.get("uri") or "")
                    resolved = await story.resolve_play_url(client, uri) if uri else None
                    if resolved is not None:
                        item = story.with_play_url(item, resolved[0], resolved[1])
                    elif not play_addr.get("url_list"):
                        skipped.append(f"{item_id}: no play url")
                        continue
                contents.append(story.parse_story_item(item))
            except Exception as exc:
                skipped.append(f"{item_id}: {type(exc).__name__}: {str(exc)[:120]}")

        archived = 0
        started = 0
        if contents:
            archived = await archive.record(
                session, contents, store_raw=bool(config.get("archive.store_raw"))
            )
            await session.execute(
                update(ArchivedContent)
                .where(
                    ArchivedContent.platform == platform,
                    ArchivedContent.content_id.in_([c.content_id for c in contents]),
                )
                .values(is_story=True)
            )
            await session.execute(
                update(ArchivedAuthor)
                .where(
                    ArchivedAuthor.platform == platform,
                    ArchivedAuthor.uid == author_id,
                    ArchivedAuthor.numeric_uid.is_(None),
                )
                .values(numeric_uid=numeric_uid)
            )
            await session.commit()
            if deps.downloader is not None and bool(config.get("watchlist.download_media")):
                for content in contents:
                    try:
                        result = await download_requests.start(
                            session,
                            config=config,
                            downloader_configured=True,
                            url=None,
                            platform=Platform.DOUYIN,
                            content_id=content.content_id,
                            skip_existing=True,
                        )
                        if not result.reused:
                            started += 1
                    except Exception as exc:
                        skipped.append(
                            f"{content.content_id}: download {type(exc).__name__}: {str(exc)[:100]}"
                        )

        summary = {
            "platform": platform,
            "author_id": author_id,
            "stories": len(items),
            "existing": len(existing),
            "archived": archived,
            "downloads_started": started,
            "skipped": skipped[:10],
        }
        log.info(
            "archive.stories.done",
            platform=platform,
            author_id=author_id,
            stories=len(items),
            existing=len(existing),
            archived=archived,
            downloads_started=started,
            skipped=len(skipped),
        )
        return summary


__all__ = ["run"]
