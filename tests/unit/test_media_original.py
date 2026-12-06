"""Which ratio the upload probe asks for, and why more than one.

The play endpoint's `ratio` names a transcode tier, so asking for the wrong one
returns a smaller asset rather than an error. Measured 2026-10-09 on
post 7660771801462698725 (1080x1920): `default` returned 1.9 MB while
`1080p` returned the 20.65 MB upload, and the size guard then correctly threw
the smaller one away as a downgrade. On a 4K post the two roles swap, which is
why both are asked and the larger answer wins.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from dtk.core.types import Platform
from dtk.media import original
from dtk.media import plan as planner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected_urls",
    [
        {"url": "https://v9.douyinvod.com/selected.mp4"},
        {"urls": ["https://v9.douyinvod.com/selected.mp4"]},
    ],
)
async def test_promotion_compares_the_first_selected_mirror(
    monkeypatch: pytest.MonkeyPatch, selected_urls: dict[str, Any]
) -> None:
    main = "https://v9-v2-mps-cdn.douyinvod.com/main.mp4"
    selected = "https://v9.douyinvod.com/selected.mp4"
    media = {
        "video": {"uri": "video-id", "url": main, "size_bytes": 100, "width": 720, "height": 1280},
        "streams": [
            {**selected_urls, "size_bytes": 200, "width": 1080, "height": 1920},
        ],
    }
    plan = planner.build(media, Platform.DOUYIN, max_file_bytes=1000)
    assert plan.items[0].mirrors[0] == selected
    monkeypatch.setattr(
        original, "probe_original", AsyncMock(return_value=(main + "?original", 150))
    )

    result = await original.maybe_promote(None, None, None, None, media, plan)

    assert result is plan


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_size", [None, "unknown", 100])
async def test_unknown_or_smaller_selected_size_allows_promotion(
    monkeypatch: pytest.MonkeyPatch, selected_size: Any
) -> None:
    selected = "https://v9.douyinvod.com/selected.mp4"
    upload = "https://v9.douyinvod.com/upload.mp4"
    media = {
        "video": {
            "uri": "video-id",
            "url": "https://v9.douyinvod.com/main.mp4",
            "size_bytes": 1000,
        },
        "streams": [{"url": selected, "size_bytes": selected_size, "width": 1080, "height": 1920}],
    }
    plan = planner.build(media, Platform.DOUYIN, max_file_bytes=2000)
    monkeypatch.setattr(original, "probe_original", AsyncMock(return_value=(upload, 150)))

    result = await original.maybe_promote(None, None, None, None, media, plan)

    assert result.items[0].mirrors == (upload, *plan.items[0].mirrors)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["candidates", "load"])
async def test_pool_failure_keeps_the_plan(failure: str) -> None:
    media = {"video": {"uri": "video-id", "url": "https://v9.douyinvod.com/main.mp4"}}
    plan = planner.build(media, Platform.DOUYIN, max_file_bytes=1000)
    pool = SimpleNamespace(
        candidates=AsyncMock(return_value=[SimpleNamespace(identity_id="identity")]),
        load=AsyncMock(),
    )
    getattr(pool, failure).side_effect = RuntimeError("pool unavailable")

    result = await original.maybe_promote(pool, None, None, None, media, plan)

    assert result is plan


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.DOUYIN, Platform.TIKTOK])
async def test_worker_probes_only_douyin(
    monkeypatch: pytest.MonkeyPatch, platform: Platform
) -> None:
    from dtk.worker.ops import media_download

    download = SimpleNamespace(platform=platform.value)
    row = SimpleNamespace(platform=platform.value, media={"video": {"uri": "video-id"}})
    plan = planner.Plan()
    config = {"media.enabled": True, "media.max_file_bytes": 1000}
    deps = SimpleNamespace(
        downloader=SimpleNamespace(configured=True),
        config=lambda: config,
        pool=None,
        transport=None,
        signers=None,
    )
    monkeypatch.setattr(media_download.downloads, "get", AsyncMock(return_value=download))
    # `_content` answers with the row it read AND the identity that fetched it,
    # so a fake row alone now fails at `source.row`.
    monkeypatch.setattr(
        media_download, "_content", AsyncMock(return_value=media_download._Source(row))
    )
    monkeypatch.setattr(media_download.downloads, "adopt", AsyncMock())
    monkeypatch.setattr(media_download.downloads, "plan_for", lambda *args, **kwargs: plan)
    monkeypatch.setattr(media_download.downloads, "fail", AsyncMock())
    promote = AsyncMock(return_value=plan)
    monkeypatch.setattr(original, "maybe_promote", promote)

    await media_download.run(deps, None, {"download_id": str(uuid4())})

    assert promote.await_count == (1 if platform == Platform.DOUYIN else 0)


def manifest(*geometries: tuple[int, int], watermarked: bool = False) -> dict[str, Any]:
    return {
        "video": {"width": 1080, "height": 1920, "watermark": False},
        "streams": [{"width": w, "height": h, "watermark": watermarked} for w, h in geometries],
    }


class TestLadderRatio:
    def test_a_1080p_post_asks_for_1080p(self) -> None:
        """The short edge names the tier: a portrait 1080x1920 is 1080p, not
        1920p, and asking for the wrong name gets a smaller file back."""
        assert original.ladder_ratio(manifest((1080, 1920))) == "1080p"

    def test_a_landscape_post_uses_the_same_short_edge(self) -> None:
        assert original.ladder_ratio(manifest((1920, 1080))) == "1080p"

    def test_a_4k_post_asks_for_1440p(self) -> None:
        assert original.ladder_ratio(manifest((2160, 3840))) == "1440p"

    def test_the_largest_stream_wins_not_the_first(self) -> None:
        """The parser leads with the 1080p play_addr; the tier asked about must
        be the one the whole ladder agrees is best."""
        assert original.ladder_ratio(manifest((720, 1280), (2160, 3840))) == "1440p"

    def test_no_geometry_leaves_only_default(self) -> None:
        assert original.ladder_ratio({"video": {"url": "https://cdn/v.mp4"}}) is None
        assert original.ladder_ratio(None) is None
        assert original.ladder_ratio({}) is None

    def test_an_unusable_geometry_is_ignored_rather_than_fatal(self) -> None:
        assert original.ladder_ratio(manifest((0, 0), (1440, 2560))) == "1440p"

    def test_junk_where_a_number_belongs_does_not_raise(self) -> None:
        broken = {"video": {"width": "wide", "height": None}, "streams": []}
        assert original.ladder_ratio(broken) is None


class TestRatioAnswers:
    def test_both_ratios_are_asked_when_the_geometry_is_known(self) -> None:
        assert original.ratio_answers(manifest((1080, 1920))) == ["1080p", "default"]

    def test_default_is_asked_alone_without_geometry(self) -> None:
        assert original.ratio_answers(None) == ["default"]

    def test_default_is_never_asked_twice(self) -> None:
        """A ladder that somehow names `default` must not cost two requests
        for the same answer."""
        answers = original.ratio_answers({"video": {"width": 1, "height": 1}})
        assert answers.count(original.DEFAULT_RATIO) == 1

    def test_every_ratio_the_map_can_produce_is_one_douyin_accepts(self) -> None:
        # A typo here would be answered as an unknown ratio and silently look
        # like a downgrade rather than an error.
        assert set(original.RATIO_BY_SHORT_EDGE.values()) <= {
            "360p",
            "480p",
            "540p",
            "720p",
            "1440p",
            "1080p",
        }

    @pytest.mark.parametrize(
        ("width", "height"),
        [(480, 854), (540, 960), (720, 1280), (1080, 1920), (1440, 2560), (2160, 3840)],
    )
    def test_no_common_post_geometry_is_left_unanswered(self, width: int, height: int) -> None:
        """A geometry with no ratio would silently fall back to asking
        `default` alone - which is the downgrade this whole change exists to
        stop, arriving through the back door."""
        assert original.ladder_ratio({"video": {"width": width, "height": height}}) is not None
