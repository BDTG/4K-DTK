"""The app-only story helpers: filtering, shaping and the mobile signature."""

from __future__ import annotations

from dtk.platforms.douyin import story


def _item(aweme_id: str, *, sec_uid: str, uid: str, images: bool = False) -> dict:
    return {
        "aweme_id": aweme_id,
        "aweme_type": 68 if images else 109,
        "create_time": 1798221985,
        "desc": "",
        "author": {"sec_uid": sec_uid, "uid": uid, "nickname": "x"},
        "images": [{"url_list": ["https://example/i.jpg"]}] if images else [],
        "video": {
            "duration": 0 if images else 7667,
            "play_addr": {"uri": "v2700fgi0000", "url_list": ["https://example/v.mp4"]},
        },
        "statistics": {},
    }


def test_story_items_keep_only_the_requested_author_and_dedupe() -> None:
    payload = {
        "active_data": {
            "data": [
                _item("1", sec_uid="SEC_A", uid="111"),
                _item("1", sec_uid="SEC_A", uid="111"),  # same id twice
                _item("2", sec_uid="SEC_B", uid="222"),  # recommendation of another author
                _item("3", sec_uid="", uid="111"),  # author without sec_uid, uid matches
            ]
        }
    }
    items = story.collect_story_items(payload["active_data"], numeric_uid="111")

    assert [item["aweme_id"] for item in items] == ["1", "3"]


def test_story_items_walk_nested_lists_without_author_known() -> None:
    payload = {"months": [{"items": [_item("9", sec_uid="S", uid="1")]}]}
    items = story.collect_story_items(payload)
    assert [item["aweme_id"] for item in items] == ["9"]


def test_a_video_story_is_an_item_without_images() -> None:
    assert story.is_video_story(_item("1", sec_uid="S", uid="1")) is True
    assert story.is_video_story(_item("2", sec_uid="S", uid="1", images=True)) is False


def test_with_play_url_points_the_video_at_the_resolved_file() -> None:
    item = _item("1", sec_uid="S", uid="1")
    original_urls = list(item["video"]["play_addr"]["url_list"])

    shaped = story.with_play_url(item, "https://cdn/big.mp4", 52_736_813)

    assert shaped["video"]["play_addr"]["url_list"] == ["https://cdn/big.mp4"]
    assert shaped["video"]["play_addr"]["data_size"] == 52_736_813
    assert item["video"]["play_addr"]["url_list"] == original_urls  # not mutated


def test_the_mobile_signature_carries_its_headers_and_the_cookie() -> None:
    device = story.MobileDevice(device_id="7300000000000000001", iid="2", cdid="c", openudid="o")
    params = story._app_params(device)

    headers = story._sign(params, "sessionid=abc")

    for name in ("x-gorgon", "x-argus", "x-ladon", "x-khronos", "x-tt-trace-id"):
        assert headers.get(name), name
    assert headers["Cookie"] == "sessionid=abc"
