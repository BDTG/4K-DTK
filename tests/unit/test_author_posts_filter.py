"""Author post pages keep only the author they were fetched for.

Douyin fills the tail of an author_posts page with recommended posts by other
authors; parsed unfiltered, a backfill archived and downloaded them under the
recommendation's own name.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from dtk.core.config import Config
from dtk.worker import registry

FIXTURE = Path(__file__).parent.parent / "fixtures" / "douyin" / "user_posts_page1.json"
AUTHOR = "MS4wLjABAAAA_SYNTHETIC_DOUYIN_AUTHOR_0001"


def _payload() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _parse(payload: dict, author: str):
    call = registry.resolve(
        "douyin.author_posts", {"author_id": author, "count": 20}, Config.defaults()
    )
    return call.parse(payload)


def test_own_posts_all_survive() -> None:
    page = _parse(_payload(), AUTHOR)
    assert [item.content_id for item in page.items] == [
        "7000000000000000001",
        "7000000000000000002",
    ]


def test_recommended_post_of_another_author_is_dropped() -> None:
    payload = _payload()
    foreign = payload["aweme_list"][1]
    foreign["author"]["sec_uid"] = "MS4wLjABAAAA_SOMEONE_ELSE"
    foreign["author"]["uid"] = "9999999999999999999"

    page = _parse(payload, AUTHOR)

    assert [item.content_id for item in page.items] == ["7000000000000000001"]
    assert page.has_more is True
    assert page.cursor == "1716300000000"


def test_a_page_with_only_recommendations_is_an_empty_page() -> None:
    payload = _payload()
    payload = copy.deepcopy(payload)
    for item in payload["aweme_list"]:
        item["author"]["sec_uid"] = "MS4wLjABAAAA_SOMEONE_ELSE"

    page = _parse(payload, AUTHOR)

    assert page.items == []
