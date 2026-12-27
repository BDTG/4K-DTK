"""The Library's author directory and the story filter it shares with posts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from dtk.core.db import session_scope
from dtk.db.models import ArchivedAuthor, ArchivedContent
from tests.integration import test_api_support as support
from tests.integration.test_api_support import envelope, signed_in

api_app = support.api_app
client = support.client

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 27, 6, 0, tzinfo=UTC)


async def seed_archive() -> None:
    async with session_scope() as session:
        session.add_all(
            [
                ArchivedAuthor(
                    platform="douyin",
                    uid="sec_a",
                    unique_id="author_a",
                    nickname="Author A",
                    avatar_url="https://example/a.jpg",
                    signature="first line",
                    follower_count=1200,
                    verified=True,
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                ),
                ArchivedAuthor(
                    platform="douyin",
                    uid="sec_b",
                    unique_id="author_b",
                    nickname="Author B",
                    avatar_url="https://example/b.jpg",
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                ),
            ]
        )
        rows = [
            ("501", "sec_a", NOW, None),
            ("502", "sec_a", NOW - timedelta(days=2), None),
            ("503", "sec_a", NOW - timedelta(days=1), True),
            ("504", "sec_b", NOW - timedelta(days=5), None),
        ]
        for content_id, uid, created, story in rows:
            session.add(
                ArchivedContent(
                    platform="douyin",
                    content_id=content_id,
                    kind="video",
                    web_url=f"https://www.douyin.com/video/{content_id}",
                    title=f"post {content_id}",
                    description="",
                    author_uid=uid,
                    author_nickname="Author A" if uid == "sec_a" else "Author B",
                    platform_created_at=created,
                    is_story=story,
                    tags=[],
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                )
            )


async def test_authors_come_most_recent_first_with_counts(client: Any) -> None:
    await signed_in(client)
    await seed_archive()

    body = envelope(await client.get("/api/v1/archive/authors"))["data"]
    items = body["items"]

    assert [row["uid"] for row in items] == ["sec_a", "sec_b"]
    first = items[0]
    assert first["nickname"] == "Author A"
    assert first["avatar_url"] == "https://example/a.jpg"
    assert first["verified"] is True
    assert first["follower_count"] == 1200
    assert first["posts"] == 3
    assert first["stories"] == 1
    assert first["latest_post_at"].startswith("2026-12-27T06:00:00")
    assert first["latest_story_at"].startswith("2026-12-26T06:00:00")
    second = items[1]
    assert (second["uid"], second["posts"], second["stories"]) == ("sec_b", 1, 0)
    assert second["latest_story_at"] is None


async def test_authors_pages_walk_without_repeating(client: Any) -> None:
    await signed_in(client)
    await seed_archive()

    first = envelope(await client.get("/api/v1/archive/authors", params={"limit": 1}))["data"]
    assert [row["uid"] for row in first["items"]] == ["sec_a"]
    assert first["has_more"] is True
    second = envelope(
        await client.get("/api/v1/archive/authors", params={"limit": 1, "cursor": first["cursor"]})
    )["data"]
    assert [row["uid"] for row in second["items"]] == ["sec_b"]
    assert second["has_more"] is False

    junk = envelope(await client.get("/api/v1/archive/authors", params={"cursor": "not-a-cursor"}))[
        "data"
    ]
    assert junk["items"] == []


async def test_authors_search_by_nickname_or_handle(client: Any) -> None:
    await signed_in(client)
    await seed_archive()

    by_name = envelope(await client.get("/api/v1/archive/authors", params={"q": "Author B"}))[
        "data"
    ]
    by_handle = envelope(await client.get("/api/v1/archive/authors", params={"q": "author_a"}))[
        "data"
    ]
    one = envelope(await client.get("/api/v1/archive/authors", params={"author_uid": "sec_a"}))[
        "data"
    ]

    assert [row["uid"] for row in by_name["items"]] == ["sec_b"]
    assert [row["uid"] for row in by_handle["items"]] == ["sec_a"]
    assert [row["uid"] for row in one["items"]] == ["sec_a"]


async def test_story_filter_separates_stories_from_other_posts(client: Any) -> None:
    await signed_in(client)
    await seed_archive()

    stories = envelope(await client.get("/api/v1/archive", params={"story": "true"}))["data"]
    others = envelope(await client.get("/api/v1/archive", params={"story": "false"}))["data"]

    assert [row["content_id"] for row in stories["items"]] == ["503"]
    assert stories["items"][0]["story"] is True
    assert sorted(row["content_id"] for row in others["items"]) == ["501", "502", "504"]


async def test_authors_need_a_session(client: Any) -> None:
    response = await client.get("/api/v1/archive/authors")
    assert response.status_code == 401


async def test_an_alias_merges_into_the_main_account(client: Any) -> None:
    await signed_in(client)
    await seed_archive()

    linked = await client.post(
        "/api/v1/archive/authors/douyin/sec_b/alias", json={"main_uid": "sec_a"}
    )
    assert linked.status_code == 200, linked.text
    assert envelope(linked)["data"] == {
        "platform": "douyin",
        "alias_uid": "sec_b",
        "main_uid": "sec_a",
    }

    listed = envelope(await client.get("/api/v1/archive/authors"))["data"]["items"]
    main = next(row for row in listed if row["uid"] == "sec_a")
    alias = next(row for row in listed if row["uid"] == "sec_b")
    assert main["posts"] == 4  # own 3 plus the alias's one
    assert [a["uid"] for a in main["aliases"]] == ["sec_b"]
    assert main["alias_of"] is None
    assert alias["alias_of"] == {"uid": "sec_a", "nickname": "Author A"}
    assert alias["posts"] == 1  # its own count, shown on its profile

    merged = envelope(
        await client.get("/api/v1/archive", params={"platform": "douyin", "author_uid": "sec_a"})
    )["data"]["items"]
    assert sorted(row["content_id"] for row in merged) == ["501", "502", "503", "504"]


async def test_unlinking_restores_the_side_account(client: Any) -> None:
    await signed_in(client)
    await seed_archive()
    await client.post("/api/v1/archive/authors/douyin/sec_b/alias", json={"main_uid": "sec_a"})

    removed = await client.delete("/api/v1/archive/authors/douyin/sec_b/alias")
    assert envelope(removed)["data"] == {"removed": True}

    listed = envelope(await client.get("/api/v1/archive/authors"))["data"]["items"]
    main = next(row for row in listed if row["uid"] == "sec_a")
    alias = next(row for row in listed if row["uid"] == "sec_b")
    assert main["posts"] == 3
    assert main["aliases"] == []
    assert alias["alias_of"] is None

    again = await client.delete("/api/v1/archive/authors/douyin/sec_b/alias")
    assert envelope(again)["data"] == {"removed": False}


async def test_alias_links_refuse_self_chains_and_strangers(client: Any) -> None:
    await signed_in(client)
    await seed_archive()

    itself = await client.post(
        "/api/v1/archive/authors/douyin/sec_a/alias", json={"main_uid": "sec_a"}
    )
    missing = await client.post(
        "/api/v1/archive/authors/douyin/sec_a/alias", json={"main_uid": "sec_zzz"}
    )
    assert itself.status_code == 400
    assert missing.status_code == 404

    await client.post("/api/v1/archive/authors/douyin/sec_b/alias", json={"main_uid": "sec_a"})
    duplicate = await client.post(
        "/api/v1/archive/authors/douyin/sec_b/alias", json={"main_uid": "sec_b"}
    )
    chain = await client.post(
        "/api/v1/archive/authors/douyin/sec_a/alias", json={"main_uid": "sec_b"}
    )
    assert duplicate.status_code == 400
    assert chain.status_code == 400
