"""Keeping parsed content after the task result expires.

Before this, a parsed post lived 24 hours in ``tasks.result`` and then was gone.
The instance could still say that a request happened (``request_log``) and how
many plays a video had at time T (``content_snapshots``), but not what the video
was called, who made it, or what tags it carried. This module is the current-state
half; ``content_snapshots`` remains the history half, and the two join on
``(platform, content_id)``.

Three rules shape everything here.

**Writing is never worth failing a task over.** The same discipline
``dtk.services.snapshots`` already follows: a failed archive write is logged and
swallowed, because the caller asked for data and got it, and losing the archive
row is a smaller harm than turning a successful fetch into an error.

**A cache hit archives nothing.** ``FetchService`` returns the cached dict without
invoking the parser, so there is no model to archive. That is mostly benign - a hit
means the same content was archived under half an hour ago - but it means
``last_seen_at`` undercounts, and the doc says so rather than pretending otherwise.

**Classification is derived, never inferred.** Every derived column is a pure
function of fields the parser already returned, so a rule change is a backfill
rather than a re-crawl, and nothing here reaches for a model.
docs/design/README.md records AI content analysis as a non-goal.
"""

from __future__ import annotations

import base64
import binascii
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import delete, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from dtk.core.errors import InvalidParam, NotFound
from dtk.core.logging import get_logger
from dtk.db.base import affected
from dtk.db.models import (
    ArchivedAuthor,
    ArchivedContent,
    AuthorAlias,
    CollectionItem,
    MediaDownload,
)
from dtk.models import Author, Content, Page

log = get_logger(__name__)

#: Upper bound in milliseconds for each duration bucket. The boundaries follow
#: what the platforms themselves treat as different formats rather than round
#: numbers: under a minute is the classic short, up to three is what both apps
#: allow by default, and beyond that is long-form.
DURATION_BUCKETS: Final[tuple[tuple[int, str], ...]] = (
    (60_000, "short"),
    (180_000, "medium"),
)
LONG_BUCKET: Final = "long"

#: Shorter-edge pixel thresholds, as exclusive upper bounds. Keyed on the shorter
#: edge because a portrait 1080x1920 and a landscape 1920x1080 are the same
#: quality, and keying on height would call one of them four times the other.
#:
#: The names follow what the numbers are called in the wild: a 720-pixel shorter
#: edge is "hd", not the tier below it. Writing them as the bound each tier stops
#: at, rather than the bound it starts from, is what got this off by one tier on
#: the first attempt.
RESOLUTION_CLASSES: Final[tuple[tuple[int, str], ...]] = (
    (720, "sd"),
    (1080, "hd"),
    (1440, "fhd"),
    (2160, "2k"),
)
HIGHEST_RESOLUTION: Final = "uhd"

#: A script counts as present when it is at least a fifth of the letters.
MIXED_SCRIPT_RATIO: Final = 5

UNKNOWN: Final = "unknown"


def duration_bucket(duration_ms: int | None) -> str:
    """Bucket a duration. ``None`` stays unknown rather than becoming ``short``."""
    if duration_ms is None or duration_ms <= 0:
        return UNKNOWN
    for ceiling, name in DURATION_BUCKETS:
        if duration_ms < ceiling:
            return name
    return LONG_BUCKET


def orientation_of(width: int | None, height: int | None) -> str:
    """Portrait, landscape or square, from the video's own geometry."""
    if not width or not height or width <= 0 or height <= 0:
        return UNKNOWN
    if width == height:
        return "square"
    return "portrait" if height > width else "landscape"


def resolution_class(width: int | None, height: int | None) -> str:
    """Quality tier from the shorter edge."""
    if not width or not height or width <= 0 or height <= 0:
        return UNKNOWN
    shorter = min(width, height)
    for ceiling, name in RESOLUTION_CLASSES:
        if shorter < ceiling:
            return name
    return HIGHEST_RESOLUTION


def script_of(*texts: str | None) -> str:
    """Whether the text is CJK, Latin, both, or too short to tell.

    Decides which search path a query should take: Postgres' built-in text
    search parsers do not segment Chinese, so a CJK description has to be matched
    by trigram substring rather than by lexeme. Getting this wrong is silent -
    the search simply returns nothing - which is why it is stored rather than
    guessed at query time.

    Counted over letters only. Emoji, punctuation and digits say nothing about
    which language a caption is in, and a caption that is mostly emoji would
    otherwise flip class on one stray character.
    """
    cjk = latin = 0
    for text in texts:
        for char in text or "":
            if not char.isalpha():
                continue
            name = unicodedata.name(char, "")
            if name.startswith(("CJK", "HIRAGANA", "KATAKANA", "HANGUL")):
                cjk += 1
            elif "LATIN" in name:
                latin += 1
    if not cjk and not latin:
        return UNKNOWN
    if cjk and latin:
        # Both have to be substantial. A brand name or a hashtag inside an
        # otherwise Chinese caption is not a bilingual caption, and calling it
        # one would send the query down the wrong search path.
        #
        # The threshold is a proportion and nothing cleverer, which means it
        # cannot tell a long Chinese caption containing "iPhone" from a short
        # one that is genuinely half English - at equal proportions they are the
        # same string as far as this function can see. Twenty percent is where
        # the common case falls on the right side; a caption near the boundary
        # gets an arguable answer either way, and only chooses which index the
        # search uses first.
        total = cjk + latin
        if min(cjk, latin) * MIXED_SCRIPT_RATIO >= total:
            return "mixed"
        return "cjk" if cjk > latin else "latin"
    return "cjk" if cjk else "latin"


def _video_geometry(content: Content) -> tuple[int | None, int | None]:
    """Width and height of the best stream we know about.

    Best means largest, not "the main stream": ``media.video`` is the
    watermark-free ``play_addr`` pick, whose 1080p geometry is the smaller
    truth about a post whose ladder tops out at 2160x2880. Taking the main
    stream's numbers labelled every UHD post ``fhd`` - true of one rendition,
    wrong about the best file this instance can store.
    """
    best: tuple[int, int] | None = None
    for stream in (content.media.video, *content.media.streams):
        if (
            stream is not None
            and stream.width
            and stream.height
            and (best is None or stream.width * stream.height > best[0] * best[1])
        ):
            best = (stream.width, stream.height)
    if best is not None:
        return best
    for image in content.media.images:
        if image.width and image.height:
            return image.width, image.height
    return None, None


def _first_url(images: Sequence[Any]) -> str | None:
    for image in images:
        if getattr(image, "url", None):
            return str(image.url)
    return None


def content_row(content: Content, *, now: datetime, store_raw: bool) -> dict[str, Any]:
    """One archived content row, classification included."""
    width, height = _video_geometry(content)
    return {
        "platform": content.platform.value,
        "content_id": content.content_id,
        "kind": content.kind.value,
        "web_url": content.web_url,
        "title": content.title or "",
        "description": content.description or "",
        "platform_created_at": content.created_at,
        "duration_ms": content.duration_ms,
        "author_uid": content.author.uid,
        "author_nickname": content.author.nickname,
        "music_id": content.music.music_id if content.music else None,
        "music_title": content.music.title if content.music else None,
        "tags": list(content.tags),
        "location": content.location,
        "cover_url": _first_url(content.media.covers),
        # The whole media block, mirror lists included, so a download can be
        # retried without re-parsing. The signed links inside expire; `web_url`
        # is what survives.
        "media": content.media.model_dump(mode="json"),
        "orientation": orientation_of(width, height),
        "duration_bucket": duration_bucket(content.duration_ms),
        "resolution_class": resolution_class(width, height),
        "script": script_of(content.title, content.description),
        "availability": "deleted"
        if content.is_deleted
        else "private"
        if content.is_private
        else "live",
        "raw": content.raw if store_raw else None,
        "first_seen_at": now,
        "last_seen_at": now,
    }


def author_row(author: Author, *, now: datetime, store_raw: bool) -> dict[str, Any]:
    """One archived author row."""
    stats = author.stats
    return {
        "platform": author.platform.value,
        "uid": author.uid,
        "unique_id": author.unique_id,
        "nickname": author.nickname,
        "signature": author.signature,
        "avatar_url": str(author.avatar.url) if author.avatar and author.avatar.url else None,
        "web_url": author.web_url,
        "verified": author.verified,
        "follower_count": stats.follower_count if stats else None,
        "following_count": stats.following_count if stats else None,
        "content_count": stats.content_count if stats else None,
        "total_digg": stats.total_digg if stats else None,
        "raw": author.raw if store_raw else None,
        "first_seen_at": now,
        "last_seen_at": now,
    }


def _upsert(model: Any, rows: list[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    """Insert or refresh, keeping the earliest ``first_seen_at`` we ever saw.

    ``LEAST`` rather than "leave it alone": a backfill can legitimately archive a
    post whose real first sighting is older than the row already present, and
    taking the minimum is correct in both directions.

    A column is only overwritten when the new row actually carries a value, so a
    list endpoint's abbreviated author cannot blank a signature that a full
    profile fetch had already filled in.
    """
    statement = insert(model).values(rows)
    excluded = statement.excluded
    table = model.__table__

    updates: dict[str, Any] = {
        column.name: func.coalesce(excluded[column.name], table.c[column.name])
        for column in table.columns
        if column.name not in keys and column.name not in {"first_seen_at", "last_seen_at"}
    }
    updates["last_seen_at"] = excluded.last_seen_at
    updates["first_seen_at"] = func.least(excluded.first_seen_at, table.c.first_seen_at)
    return statement.on_conflict_do_update(index_elements=list(keys), set_=updates)


async def record(
    session: AsyncSession,
    parsed: Iterable[Any],
    *,
    store_raw: bool = False,
    now: datetime | None = None,
) -> int:
    """Archive everything archivable in one task's parsed models.

    Returns how many content rows were written, for the caller's log line. Author
    rows ride along: every Content carries one, and an author seen only as the
    byline of a post is still worth having.
    """
    stamp = now or datetime.now(UTC)
    contents: dict[tuple[str, str], dict[str, Any]] = {}
    authors: dict[tuple[str, str], dict[str, Any]] = {}

    for model in parsed:
        for item in _iter_models(model):
            if isinstance(item, Content):
                contents[(item.platform.value, item.content_id)] = content_row(
                    item, now=stamp, store_raw=store_raw
                )
                authors[(item.author.platform.value, item.author.uid)] = author_row(
                    item.author, now=stamp, store_raw=store_raw
                )
            elif isinstance(item, Author):
                # A full profile fetch beats the abbreviated author on a post, so
                # it is written last and wins the dictionary slot.
                authors[(item.platform.value, item.uid)] = author_row(
                    item, now=stamp, store_raw=store_raw
                )

    if authors:
        await session.execute(_upsert(ArchivedAuthor, list(authors.values()), ("platform", "uid")))
    if contents:
        await session.execute(
            _upsert(ArchivedContent, list(contents.values()), ("platform", "content_id"))
        )
    return len(contents)


def _iter_models(model: Any) -> Iterable[Any]:
    """A parsed result is one model or a page of them."""
    if isinstance(model, Page):
        yield from model.items
        return
    yield model


__all__ = [
    "DEFAULT_PAGE",
    "DURATION_BUCKETS",
    "MAX_PAGE",
    "RESOLUTION_CLASSES",
    "ArchiveFilter",
    "author_row",
    "authors",
    "content_row",
    "count",
    "duration_bucket",
    "get",
    "link_alias",
    "orientation_of",
    "record",
    "remove",
    "resolution_class",
    "script_of",
    "search",
    "stats",
    "unlink_alias",
]


# --------------------------------------------------------------------------
# Reading it back
#
# content_snapshots has been written to since install and has no console reader
# at all - a write-only table is the mistake this half exists to avoid making
# twice.
# --------------------------------------------------------------------------


#: Rows per page, and the ceiling a caller can ask for. Bounded because the row
#: carries the whole media block, so a page of 500 is megabytes.
DEFAULT_PAGE: Final = 50
MAX_PAGE: Final = 200


@dataclass(frozen=True, slots=True)
class ArchiveFilter:
    """What a caller may narrow the archive by."""

    platform: str | None = None
    author_uid: str | None = None
    tag: str | None = None
    kind: str | None = None
    duration_bucket: str | None = None
    availability: str | None = None
    query: str | None = None
    seen_after: datetime | None = None
    seen_before: datetime | None = None
    #: Only posts in this collection. A hand-made set, so it is the one filter
    #: here that is not a property of the post.
    collection_id: uuid.UUID | None = None
    #: True for posts whose media is on this instance's disk right now, False
    #: for the rest, None for both. Like the collection filter this is a fact
    #: about what was kept rather than about the post.
    stored: bool | None = None
    #: True for Douyin 24-hour stories (the app-only items), False for every
    #: other post, None for both. NULL is "not known to be one": the ordinary
    #: archive never chooses a value, only the story scan sets True.
    story: bool | None = None
    #: The resolved author group of `author_uid`: the main account plus its
    #: side accounts (aliases). Filled by `_expand_aliases` when the author is
    #: linked; None means `author_uid` is a plain one-author filter.
    author_uids: tuple[str, ...] | None = None
    #: Only these posts, by (platform, content_id): a hand-picked selection,
    #: which is what exporting the console's selected cards sends. None for no
    #: restriction; an empty tuple matches nothing.
    keys: tuple[tuple[str, str], ...] | None = None


def _cursor_encode(row: ArchivedContent) -> str:
    """Keyset cursor: the sort key of the last row handed out.

    Never OFFSET. The archive is written to while a client walks it, so an
    offset silently skips and repeats rows - the failure mode where a caller
    believes they have everything and does not.

    The sort key is the post's own publish time (``platform_created_at``),
    newest first, exactly what the Library orders by. A post whose publish
    date the platform never gave carries ``-`` and sorts after every dated
    row, so the marker survives the round trip as a missing timestamp rather
    than as a year-1 date.
    """
    stamp = (
        row.platform_created_at.astimezone(UTC).isoformat()
        if row.platform_created_at is not None
        else "-"
    )
    return base64.urlsafe_b64encode(f"{stamp}|{row.platform}|{row.content_id}".encode()).decode(
        "ascii"
    )


def _cursor_decode(cursor: str) -> tuple[datetime | None, str, str] | None:
    try:
        stamp, platform, content_id = (
            base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8").split("|", 2)
        )
        return None if stamp == "-" else datetime.fromisoformat(stamp), platform, content_id
    except (ValueError, UnicodeDecodeError, binascii.Error):
        # A cursor the caller invented or truncated. Refusing beats starting
        # over from the top, which would look like an infinite feed.
        return None


#: The escape character for a LIKE pattern built from caller input. Backslash
#: rather than anything exotic so the SQL reads the way anyone would expect.
LIKE_ESCAPE: Final = "\\"


def escape_like(term: str) -> str:
    """Neutralize the wildcards in a substring a caller typed.

    The escape character has to go first, or escaping `%` would produce a
    pattern whose own escape is then escaped.
    """
    return (
        term.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
        .replace("%", f"{LIKE_ESCAPE}%")
        .replace("_", f"{LIKE_ESCAPE}_")
    )


def _search_clause(term: str) -> Any:
    """Match a search term against title and description.

    Trigram ILIKE, not full-text search. Postgres' built-in parsers do not
    segment Chinese: `to_tsvector` over a Douyin description yields a handful of
    giant lexemes, and a search for a two-character word matches nothing - in
    silence, on the platform most of this archive comes from. A substring match
    backed by the GIN trigram indexes is the honest thing available without
    adding a component README rules out, and it behaves the same in both scripts.
    """
    # Escaped, because the caller typed a substring and not a LIKE pattern.
    # Unescaped, `q=%` returned the entire archive and `q=L_D` matched "LED" -
    # and both characters are ordinary in captions and handles. Not an
    # injection (the value is still bound), just wrong answers, including on
    # the export, which would stream everything for `q=%`.
    pattern = f"%{escape_like(term)}%"
    return or_(
        ArchivedContent.title.ilike(pattern, escape=LIKE_ESCAPE),
        ArchivedContent.description.ilike(pattern, escape=LIKE_ESCAPE),
    )


def _apply(statement: Any, spec: ArchiveFilter) -> Any:
    if spec.platform:
        statement = statement.where(ArchivedContent.platform == spec.platform)
    if spec.author_uids is not None:
        statement = statement.where(ArchivedContent.author_uid.in_(list(spec.author_uids)))
    elif spec.author_uid:
        statement = statement.where(ArchivedContent.author_uid == spec.author_uid)
    if spec.tag:
        # `contains` on a Postgres array is the @> operator, which the GIN index
        # on `tags` serves; ANY(...) would not use it.
        statement = statement.where(ArchivedContent.tags.contains([spec.tag]))
    if spec.kind:
        statement = statement.where(ArchivedContent.kind == spec.kind)
    if spec.duration_bucket:
        statement = statement.where(ArchivedContent.duration_bucket == spec.duration_bucket)
    if spec.availability:
        statement = statement.where(ArchivedContent.availability == spec.availability)
    if spec.seen_after:
        statement = statement.where(ArchivedContent.last_seen_at >= spec.seen_after)
    if spec.seen_before:
        statement = statement.where(ArchivedContent.last_seen_at <= spec.seen_before)
    if spec.collection_id is not None:
        # EXISTS rather than a join: a post is in a collection at most once, but
        # the planner does not know that from the schema, and a join here would
        # be one more thing to remember if that ever stopped being true.
        statement = statement.where(
            select(literal(1))
            .where(
                CollectionItem.collection_id == spec.collection_id,
                CollectionItem.platform == ArchivedContent.platform,
                CollectionItem.content_id == ArchivedContent.content_id,
            )
            .exists()
        )
    if spec.story is True:
        statement = statement.where(ArchivedContent.is_story.is_(True))
    elif spec.story is False:
        statement = statement.where(
            or_(ArchivedContent.is_story.is_(False), ArchivedContent.is_story.is_(None))
        )
    if spec.stored is not None:
        statement = statement.where(_stored_clause() if spec.stored else ~_stored_clause())
    if spec.keys is not None:
        statement = statement.where(
            tuple_(ArchivedContent.platform, ArchivedContent.content_id).in_(list(spec.keys))
        )
    if spec.query and spec.query.strip():
        statement = statement.where(_search_clause(spec.query.strip()))
    return statement


def _stored_clause() -> Any:
    """Whether this instance is holding the post's media right now.

    The same three conditions :func:`dtk.services.downloads.stored_for` uses, so
    the filter and the badge on the card cannot disagree about what "downloaded"
    means. `files_removed_at` is the one that matters: eviction keeps the row on
    purpose, and counting an evicted download as stored would offer a play
    button for bytes that are gone.
    """
    return (
        select(literal(1))
        .where(
            MediaDownload.platform == ArchivedContent.platform,
            MediaDownload.content_id == ArchivedContent.content_id,
            MediaDownload.state == "done",
            MediaDownload.files_removed_at.is_(None),
        )
        .exists()
    )


async def search(
    session: AsyncSession,
    spec: ArchiveFilter,
    *,
    limit: int = DEFAULT_PAGE,
    cursor: str | None = None,
    group_by: str | None = None,
) -> tuple[list[ArchivedContent], str | None]:
    """One page of the archive, newest post first by publish date.

    The Library reads this list and a person reads the Library: what they
    want at the top is what was published last, not what this instance
    happened to re-parse last. ``platform_created_at`` is that order; a post
    without a publish date sorts after every dated one.

    ``group_by="author"`` keeps one author's posts together across the page
    boundary: pages are built from whole author groups, the author who
    published most recently first, and a group is never split between two
    pages. The page may therefore hold more rows than ``limit`` (never fewer
    groups than one), because giving half an author to one page and half to
    the next is the split the caller asked to avoid. Inside a group the order
    stays newest published first.

    Returns the rows and the cursor for the next page, or None when this was the
    last one. An unreadable cursor yields an empty page rather than silently
    restarting from the top.
    """
    spec = await _expand_aliases(session, spec)
    if group_by == "author":
        return await _search_by_author(session, spec, limit=limit, cursor=cursor)
    if group_by is not None:
        raise ValueError(f"unknown group_by: {group_by}")

    size = max(1, min(limit, MAX_PAGE))
    statement = _apply(select(ArchivedContent), spec)

    if cursor:
        decoded = _cursor_decode(cursor)
        if decoded is None:
            return [], None
        stamp, platform, content_id = decoded
        # Strict "less than" on the whole sort key, so a page boundary that
        # falls inside a group of rows sharing a timestamp neither repeats nor
        # skips one. Undated rows sit after every dated one; a boundary among
        # them is compared on the tie-breakers alone.
        if stamp is None:
            statement = statement.where(
                ArchivedContent.platform_created_at.is_(None),
                tuple_(ArchivedContent.platform, ArchivedContent.content_id)
                < tuple_(literal(platform), literal(content_id)),
            )
        else:
            statement = statement.where(
                or_(
                    tuple_(
                        ArchivedContent.platform_created_at,
                        ArchivedContent.platform,
                        ArchivedContent.content_id,
                    )
                    < tuple_(literal(stamp), literal(platform), literal(content_id)),
                    ArchivedContent.platform_created_at.is_(None),
                )
            )

    statement = statement.order_by(
        ArchivedContent.platform_created_at.desc().nullslast(),
        ArchivedContent.platform.desc(),
        ArchivedContent.content_id.desc(),
    ).limit(size + 1)

    rows = list((await session.scalars(statement)).all())
    if len(rows) > size:
        return rows[:size], _cursor_encode(rows[size - 1])
    return rows, None


def _author_cursor_encode(latest: datetime | None, platform: str, author_uid: str) -> str:
    """Keyset cursor for author-grouped pages: the last author handed out.

    The sort key is that author's newest publish time under the current
    filter, then the author's identity. ``-`` marks an author whose posts all
    lack a publish date and so sort after every dated one.
    """
    stamp = latest.astimezone(UTC).isoformat() if latest is not None else "-"
    return base64.urlsafe_b64encode(f"g|{stamp}|{platform}|{author_uid}".encode()).decode("ascii")


def _author_cursor_decode(cursor: str) -> tuple[datetime | None, str, str] | None:
    try:
        kind, stamp, platform, author_uid = (
            base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8").split("|", 3)
        )
        if kind != "g" or not author_uid:
            return None
        return (None if stamp == "-" else datetime.fromisoformat(stamp)), platform, author_uid
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None


async def _search_by_author(
    session: AsyncSession,
    spec: ArchiveFilter,
    *,
    limit: int,
    cursor: str | None,
) -> tuple[list[ArchivedContent], str | None]:
    """One page of whole author groups, most recently published author first.

    Pages are cut only between authors: authors are taken newest-publish first
    until the page holds at least ``limit`` posts, and the author crossing that
    mark is kept whole. A single author with more posts than ``limit`` fills a
    page alone. The cursor names the last author placed, so the next page
    starts at the next author, never in the middle of one.
    """
    size = max(1, min(limit, MAX_PAGE))
    latest = func.max(ArchivedContent.platform_created_at)
    stats = _apply(
        select(
            ArchivedContent.platform,
            ArchivedContent.author_uid,
            latest.label("latest"),
            func.count().label("posts"),
        ),
        spec,
    ).group_by(ArchivedContent.platform, ArchivedContent.author_uid)
    if cursor:
        decoded = _author_cursor_decode(cursor)
        if decoded is None:
            return [], None
        at, platform, author_uid = decoded
        # Authors of one page are ordered by newest publish time, then uid and
        # platform descending; "after" a cursor is the strict less-than of that
        # whole key, with undated authors after every dated one.
        if at is None:
            stats = stats.having(latest.is_(None)).having(
                tuple_(ArchivedContent.author_uid, ArchivedContent.platform)
                < tuple_(literal(author_uid), literal(platform))
            )
        else:
            stats = stats.having(
                or_(
                    tuple_(latest, ArchivedContent.author_uid, ArchivedContent.platform)
                    < tuple_(literal(at), literal(author_uid), literal(platform)),
                    latest.is_(None),
                )
            )
    # At most size + 1 authors are needed: every author has at least one post,
    # so the running total reaches `size` within that many rows, and one extra
    # row says whether another author follows.
    stats = stats.order_by(
        latest.desc().nullslast(),
        ArchivedContent.author_uid.desc(),
        ArchivedContent.platform.desc(),
    ).limit(size + 1)
    authors = list((await session.execute(stats)).all())
    if not authors:
        return [], None

    chosen = []
    total = 0
    for author in authors:
        chosen.append(author)
        total += author.posts
        if total >= size:
            break
    has_more = len(chosen) < len(authors)

    pairs = [(author.platform, author.author_uid) for author in chosen]
    statement = (
        _apply(select(ArchivedContent), spec)
        .where(tuple_(ArchivedContent.platform, ArchivedContent.author_uid).in_(pairs))
        .order_by(
            ArchivedContent.platform_created_at.desc().nullslast(),
            ArchivedContent.platform.desc(),
            ArchivedContent.content_id.desc(),
        )
    )
    rows = list((await session.execute(statement)).scalars())
    group_of = {pair: index for index, pair in enumerate(pairs)}
    # Python's sort is stable, so rows inside one author keep their published
    # order; placing whole author blocks is all this adds.
    rows.sort(key=lambda row: group_of[(row.platform, row.author_uid)])
    last = chosen[-1]
    next_cursor = (
        _author_cursor_encode(last.latest, last.platform, last.author_uid) if has_more else None
    )
    return rows, next_cursor


async def remove(session: AsyncSession, keys: Sequence[tuple[str, str]]) -> int:
    """Delete archived posts by (platform, content_id), returning how many went.

    The only destructive operation this module has. Everything else here is a
    read, and the archive's whole reason for existing is to outlive the
    platform - so removing a row is something a person asks for explicitly,
    never something a sweep decides.

    Collection membership goes with the row, by the foreign key's cascade.
    Snapshots do not: `content_snapshots` is a time series about what the post's
    numbers were doing, its rows are true whether or not the post is still in
    the archive, and the hypertable has its own retention.
    """
    if not keys:
        return 0
    result = await session.execute(
        delete(ArchivedContent).where(
            tuple_(ArchivedContent.platform, ArchivedContent.content_id).in_(list(keys))
        )
    )
    await session.flush()
    return affected(result)


async def count(session: AsyncSession, spec: ArchiveFilter) -> int:
    """How many rows match, for the console's header."""
    statement = _apply(select(func.count()).select_from(ArchivedContent), spec)
    return int((await session.scalar(statement)) or 0)


async def get(session: AsyncSession, platform: str, content_id: str) -> ArchivedContent | None:
    return await session.get(ArchivedContent, (platform, content_id))


async def stale_availability(
    session: AsyncSession, *, older_than: datetime, limit: int
) -> list[ArchivedContent]:
    """Archived posts still believed live whose existence was checked longest ago.

    Rows already known to be gone are excluded, and deliberately: a deleted
    post is a settled fact, and re-asking the platform about it forever would
    spend the identity pool proving something already known. A post that comes
    back is a real case and a rarer one; it is left for an operator to re-parse.
    """
    rows = (
        (
            await session.execute(
                select(ArchivedContent)
                .where(
                    ArchivedContent.availability == "live",
                    or_(
                        ArchivedContent.availability_checked_at.is_(None),
                        ArchivedContent.availability_checked_at < older_than,
                    ),
                )
                .order_by(ArchivedContent.availability_checked_at.asc().nullsfirst())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def mark_availability(
    session: AsyncSession,
    platform: str,
    content_id: str,
    *,
    availability: str | None = None,
    now: datetime | None = None,
) -> None:
    """Stamp the check, and record the verdict when there is one.

    Called with no ``availability`` after a successful re-parse: the archive
    write has already refreshed the row from the observation, and overwriting
    it here from a second guess would be how the two disagree. All this adds is
    that the check happened.
    """
    values: dict[str, Any] = {"availability_checked_at": now or datetime.now(UTC)}
    if availability is not None:
        values["availability"] = availability
    await session.execute(
        update(ArchivedContent)
        .where(
            ArchivedContent.platform == platform,
            ArchivedContent.content_id == content_id,
        )
        .values(**values)
    )


def _alias_maps(
    rows: Sequence[AuthorAlias],
) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], list[str]]]:
    alias_to_main: dict[tuple[str, str], str] = {}
    main_to_aliases: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        alias_to_main[(row.platform, row.alias_uid)] = row.main_uid
        main_to_aliases.setdefault((row.platform, row.main_uid), []).append(row.alias_uid)
    return alias_to_main, main_to_aliases


async def _expand_aliases(session: AsyncSession, spec: ArchiveFilter) -> ArchiveFilter:
    """Replace `author_uid` with its whole group when the author is linked.

    Filtering by the main account returns its side accounts' posts too;
    filtering by a side account resolves to the same group, so a link on a
    content card lands on the main account's profile as a whole. An author
    with no link keeps the plain one-column filter.
    """
    if not spec.author_uid or not spec.platform or spec.author_uids is not None:
        return spec
    rows = list(
        (
            await session.scalars(select(AuthorAlias).where(AuthorAlias.platform == spec.platform))
        ).all()
    )
    if not rows:
        return spec
    alias_to_main = {row.alias_uid: row.main_uid for row in rows}
    main_uid = alias_to_main.get(spec.author_uid, spec.author_uid)
    group = tuple(sorted({main_uid, *(row.alias_uid for row in rows if row.main_uid == main_uid)}))
    if group == (spec.author_uid,):
        return spec
    return replace(spec, author_uid=None, author_uids=group)


async def link_alias(
    session: AsyncSession, platform: str, alias_uid: str, main_uid: str
) -> dict[str, str]:
    """Link one archived author as a side account of another.

    No chains: a side account cannot already be a side account, a main account
    cannot itself be a side account, and an author that already has side
    accounts cannot become one. Self-links are refused. All of these are
    InvalidParam rather than a new error code: the caller named a combination
    that has no meaning, not a resource that is missing.
    """
    if alias_uid == main_uid:
        raise InvalidParam("an author cannot be an alias of themselves")
    alias = await session.get(ArchivedAuthor, (platform, alias_uid))
    if alias is None:
        raise NotFound("this instance has not archived that side account")
    main = await session.get(ArchivedAuthor, (platform, main_uid))
    if main is None:
        raise NotFound("this instance has not archived that main account")
    if await session.get(AuthorAlias, (platform, alias_uid)) is not None:
        raise InvalidParam("this author is already linked as a side account")
    if await session.get(AuthorAlias, (platform, main_uid)) is not None:
        raise InvalidParam("that main account is itself a side account; detach it first")
    children = (
        await session.scalars(
            select(AuthorAlias.alias_uid).where(
                AuthorAlias.platform == platform, AuthorAlias.main_uid == alias_uid
            )
        )
    ).all()
    if children:
        raise InvalidParam("this author already has side accounts; detach them first")
    session.add(
        AuthorAlias(
            platform=platform,
            alias_uid=alias_uid,
            main_uid=main_uid,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    return {"platform": platform, "alias_uid": alias_uid, "main_uid": main_uid}


async def unlink_alias(session: AsyncSession, platform: str, alias_uid: str) -> bool:
    """Remove one side-account link. The posts stay where they were authored."""
    row = await session.get(AuthorAlias, (platform, alias_uid))
    if row is None:
        return False
    await session.delete(row)
    await session.flush()
    return True


async def authors(
    session: AsyncSession,
    *,
    platform: str | None = None,
    author_uid: str | None = None,
    query: str | None = None,
    limit: int = DEFAULT_PAGE,
    cursor: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """One page of authors this instance holds posts for, newest author first.

    The Library's landing view: one entry per author with the avatar and name
    the platform showed, plus the counts the author's page needs (posts and
    stories this instance archived, and when their newest one was published).
    Order is the same as the author-grouped archive - the author who published
    most recently first, undated authors after every dated one - and the
    cursor is that order's keyset.

    Side accounts are folded into their main account here: the main's counts
    include its aliases and its ``aliases`` list names them; an alias row
    keeps its own profile but carries ``alias_of`` (the main account) and its
    own, unmerged counts. Content rows themselves are never rewritten, so
    unlinking restores every count without losing which account published
    what. The group has few rows (one per author), so the fold happens here in
    Python after two indexed reads rather than in a self-join.
    """
    size = max(1, min(limit, MAX_PAGE))
    statement = select(ArchivedAuthor)
    if platform:
        statement = statement.where(ArchivedAuthor.platform == platform)
    if author_uid:
        statement = statement.where(ArchivedAuthor.uid == author_uid)
    if query and query.strip():
        pattern = f"%{escape_like(query.strip())}%"
        statement = statement.where(
            or_(
                ArchivedAuthor.nickname.ilike(pattern, escape=LIKE_ESCAPE),
                ArchivedAuthor.unique_id.ilike(pattern, escape=LIKE_ESCAPE),
            )
        )
    rows = list((await session.scalars(statement)).all())
    if not rows:
        return [], None

    stats_statement = select(
        ArchivedContent.platform,
        ArchivedContent.author_uid,
        func.count(),
        func.count().filter(ArchivedContent.is_story.is_(True)),
        func.max(ArchivedContent.platform_created_at),
        func.max(ArchivedContent.platform_created_at).filter(ArchivedContent.is_story.is_(True)),
    ).group_by(ArchivedContent.platform, ArchivedContent.author_uid)
    if platform:
        stats_statement = stats_statement.where(ArchivedContent.platform == platform)
    raw_stats: dict[tuple[str, str], tuple[int, int, datetime | None, datetime | None]] = {
        (p, uid): (int(posts or 0), int(stories or 0), latest, latest_story)
        for p, uid, posts, stories, latest, latest_story in (
            await session.execute(stats_statement)
        ).all()
    }
    all_authors = {
        (a.platform, a.uid): a for a in (await session.scalars(select(ArchivedAuthor))).all()
    }
    alias_rows = list((await session.scalars(select(AuthorAlias))).all())
    alias_to_main, main_to_aliases = _alias_maps(alias_rows)

    dated: list[tuple[datetime, str, str, dict[str, Any]]] = []
    undated: list[tuple[None, str, str, dict[str, Any]]] = []
    for author in rows:
        key = (author.platform, author.uid)
        own_posts, own_stories, own_latest, own_latest_story = raw_stats.get(
            key, (0, 0, None, None)
        )
        aliases_out: list[dict[str, Any]] = []
        alias_of: dict[str, Any] | None = None
        content_count_total: int | None = author.content_count
        if key in alias_to_main:
            main_key = (author.platform, alias_to_main[key])
            main_author = all_authors.get(main_key)
            alias_of = {
                "uid": main_key[1],
                "nickname": main_author.nickname if main_author is not None else None,
            }
            posts, stories, latest, latest_story = (
                own_posts,
                own_stories,
                own_latest,
                own_latest_story,
            )
        else:
            posts, stories, latest, latest_story = (
                own_posts,
                own_stories,
                own_latest,
                own_latest_story,
            )
            for alias_uid in sorted(main_to_aliases.get(key, [])):
                alias_key = (author.platform, alias_uid)
                a_posts, a_stories, a_latest, a_latest_story = raw_stats.get(
                    alias_key, (0, 0, None, None)
                )
                posts += a_posts
                stories += a_stories
                if a_latest is not None and (latest is None or a_latest > latest):
                    latest = a_latest
                if a_latest_story is not None and (
                    latest_story is None or a_latest_story > latest_story
                ):
                    latest_story = a_latest_story
                alias_author = all_authors.get(alias_key)
                if alias_author is not None:
                    aliases_out.append(
                        {
                            "uid": alias_author.uid,
                            "nickname": alias_author.nickname,
                            "unique_id": alias_author.unique_id,
                            "avatar_url": alias_author.avatar_url,
                        }
                    )
                    if alias_author.content_count is not None:
                        content_count_total = (content_count_total or 0) + alias_author.content_count
            aliases_out.sort(key=lambda row: (str(row["nickname"] or ""), str(row["uid"])))
        item = {
            "platform": author.platform,
            "uid": author.uid,
            "unique_id": author.unique_id,
            "nickname": author.nickname,
            "avatar_url": author.avatar_url,
            "signature": author.signature,
            "verified": bool(author.verified),
            "web_url": author.web_url,
            "follower_count": author.follower_count,
            "following_count": author.following_count,
            "content_count": author.content_count,
            "content_count_total": content_count_total,
            "total_digg": author.total_digg,
            "posts": int(posts),
            "stories": int(stories),
            "latest_post_at": latest.astimezone(UTC).isoformat() if latest is not None else None,
            "latest_story_at": latest_story.astimezone(UTC).isoformat()
            if latest_story is not None
            else None,
            "aliases": aliases_out,
            "alias_of": alias_of,
        }
        if latest is None:
            undated.append((None, author.uid, author.platform, item))
        else:
            dated.append((latest, author.uid, author.platform, item))

    dated.sort(key=lambda entry: (entry[0], entry[1], entry[2]), reverse=True)
    undated.sort(key=lambda entry: (entry[1], entry[2]), reverse=True)
    ordered: list[tuple[datetime | None, str, str, dict[str, Any]]] = [*dated, *undated]
    if cursor:
        decoded = _author_cursor_decode(cursor)
        if decoded is None:
            return [], None
        at, cursor_platform, cursor_uid = decoded
        if at is None:
            ordered = [
                entry
                for entry in ordered
                if entry[0] is None and (entry[1], entry[2]) < (cursor_uid, cursor_platform)
            ]
        else:
            ordered = [
                entry
                for entry in ordered
                if entry[0] is None
                or (entry[0], entry[1], entry[2]) < (at, cursor_uid, cursor_platform)
            ]
    has_more = len(ordered) > size
    page = ordered[:size]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = _author_cursor_encode(last[0], last[2], last[1])
    return [entry[3] for entry in page], next_cursor


async def stats(session: AsyncSession) -> dict[str, Any]:
    """Totals for the console, cheap enough to run on every page load."""
    contents = int((await session.scalar(select(func.count()).select_from(ArchivedContent))) or 0)
    authors = int((await session.scalar(select(func.count()).select_from(ArchivedAuthor))) or 0)
    by_platform = {
        str(platform): int(total)
        for platform, total in (
            await session.execute(
                select(ArchivedContent.platform, func.count()).group_by(ArchivedContent.platform)
            )
        ).all()
    }
    by_availability = {
        str(state): int(total)
        for state, total in (
            await session.execute(
                select(ArchivedContent.availability, func.count()).group_by(
                    ArchivedContent.availability
                )
            )
        ).all()
    }
    # How much of the above this instance is actually holding. The archive is
    # what was seen and a download is what was kept, and the console showed only
    # the first - so "46 douyin posts" read as 46 videos on the disk, which is
    # the number an operator watching a volume fill up actually wants.
    stored_by_platform = {
        str(platform): int(total)
        for platform, total in (
            await session.execute(
                select(ArchivedContent.platform, func.count())
                .where(_stored_clause())
                .group_by(ArchivedContent.platform)
            )
        ).all()
    }
    return {
        "contents": contents,
        "authors": authors,
        "by_platform": by_platform,
        "by_availability": by_availability,
        "stored": sum(stored_by_platform.values()),
        "stored_by_platform": stored_by_platform,
    }
