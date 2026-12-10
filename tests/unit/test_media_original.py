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

    # The mirrors are untouched - the probe found nothing bigger - but the plan
    # now says so instead of returning silently.
    assert result.items == plan.items
    assert any("download again" in note for note in result.skipped)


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


class _Response:
    """The slice of a transport response the probe reads."""

    def __init__(
        self, status: int, headers: dict[str, str] | None = None, final_url: str | None = None
    ) -> None:
        self.status = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.final_url = final_url

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class _Signer:
    """Signs by returning the request untouched; the transport is the fake here."""

    async def sign(self, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(headers={}, query=None, signed_url=lambda url: url)


class _Transport:
    """Answers `/aweme/v1/play/` with a redirect, then the CDN hop with a script.

    Calls alternate: an odd one is the play endpoint, an even one is the CDN the
    redirect named. ``cdn_statuses`` is consumed one entry per CDN hop, and
    anything past the end answers 403, which is what the platform does when it
    refuses a link it has just signed.
    """

    def __init__(self, cdn_answers: list[int | tuple[int, int]], size: int = 50_788_292) -> None:
        self._answers = list(cdn_answers)
        self._size = size
        self.calls = 0
        self.last_spec: Any = None
        self.play_specs: list[Any] = []

    async def request(self, identity: Any, spec: Any, timeout: float | None = None) -> _Response:
        self.calls += 1
        self.last_spec = spec
        if spec.params is not None:
            self.play_specs.append(spec)
        if self.calls % 2:
            return _Response(302, {"location": "https://v9.douyinvod.com/upload.mp4"})
        answer = self._answers.pop(0) if self._answers else 403
        status, size = answer if isinstance(answer, tuple) else (answer, self._size)
        if status == 200:
            return _Response(
                200,
                {"content-type": "video/mp4", "content-range": f"bytes 0-0/{size}"},
                final_url=spec.url,
            )
        return _Response(status, {"content-type": "text/html"})


def _pool() -> SimpleNamespace:
    identity = SimpleNamespace(
        id="identity-1",
        authenticated=False,
        cookies={},
        fingerprint={},
        proxy_url=None,
    )
    return SimpleNamespace(
        candidates=AsyncMock(return_value=[SimpleNamespace(identity_id="identity-1")]),
        load=AsyncMock(return_value=identity),
    )


MEDIA_4K = {"video": {"uri": "video-uri", "width": 2160, "height": 3840}}


@pytest.mark.asyncio
async def test_a_refused_cdn_hop_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 403 on the CDN hop is the platform refusing a link it just signed, and
    it is intermittent: measured three of four downloads on one post, same
    identity and parameters. Without the second question the ladder's transcode
    is stored and the post reads as its own smaller file."""
    monkeypatch.setattr(original, "PROBE_RETRY_DELAY", 0)
    transport = _Transport([403, 403, 200])

    probed = await original.probe_original(
        _pool(), transport, _Signer(), None, "video-uri", MEDIA_4K
    )

    assert probed == ("https://v9.douyinvod.com/upload.mp4", 50_788_292)


@pytest.mark.asyncio
async def test_the_probe_gives_up_after_its_attempt_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal is retried, but not forever: the ladder stays downloadable and
    the download must not hang behind a probe that will never succeed."""
    monkeypatch.setattr(original, "PROBE_RETRY_DELAY", 0)
    transport = _Transport([])
    ratios = len(original.ratio_answers(MEDIA_4K))

    probed = await original.probe_original(
        _pool(), transport, _Signer(), None, "video-uri", MEDIA_4K
    )

    assert probed is None
    # Two requests per attempt (play, then the CDN hop), for every ratio, and
    # both passes run: the unsigned one, then the signed fallback, because a
    # total refusal is exactly what the fallback is for.
    assert transport.calls == 2 * 2 * original.PROBE_ATTEMPTS * ratios


@pytest.mark.asyncio
async def test_an_answer_below_the_ladder_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A small answer is a reason to ask again, not a result: the endpoint picks
    the tier itself, so `ratio=1440p` on a 4K post can come back as 4.2 MB while
    the ladder holds 6.59 MB and the upload is 50.79 MB."""
    monkeypatch.setattr(original, "PROBE_RETRY_DELAY", 0)
    transport = _Transport([(200, 4_206_819), (200, 50_788_292)])

    probed = await original.probe_original(
        _pool(), transport, _Signer(), None, "video-uri", MEDIA_4K, min_bytes=6_588_954
    )

    assert probed == ("https://v9.douyinvod.com/upload.mp4", 50_788_292)


@pytest.mark.asyncio
async def test_a_ratio_that_repeats_one_small_answer_is_not_asked_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only refusals are worth repeating. A ratio that answers the same small
    asset twice maps to that asset on this post, and spending the rest of the
    budget on it just makes the download wait."""
    monkeypatch.setattr(original, "PROBE_RETRY_DELAY", 0)
    transport = _Transport([(200, 4_206_819), (200, 4_206_819), (200, 4_206_819)])

    probed = await original.probe_original(
        _pool(), transport, _Signer(), None, "video-uri", MEDIA_4K, min_bytes=6_588_954
    )

    # The best of a bad lot is still returned; maybe_promote's guard then
    # declines it. What must not happen is four identical questions per ratio.
    assert probed == ("https://v9.douyinvod.com/upload.mp4", 4_206_819)
    assert transport.calls < 2 * original.PROBE_ATTEMPTS * len(original.ratio_answers(MEDIA_4K))


class _CountingSigner:
    """Signs by adding a query, and counts how often it was asked to."""

    def __init__(self) -> None:
        self.calls = 0

    async def sign(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return SimpleNamespace(
            headers={"X-Signed": "1"},
            query={"a_bogus": "stub"},
            signed_url=lambda url: f"{url}?a_bogus=stub",
        )


class _SignedOnlyTransport:
    """Refuses the play call unless it is signed, and answers the CDN after."""

    def __init__(self, size: int = 50_788_292) -> None:
        self._size = size
        self.last_spec: Any = None

    async def request(self, identity: Any, spec: Any, timeout: float | None = None) -> _Response:
        self.last_spec = spec
        url = spec.url or ""
        is_play = "aweme/v1/play" in url or spec.params is not None
        if is_play:
            if spec.params is not None:
                return _Response(403, {"content-type": "text/html"})
            return _Response(302, {"location": "https://v9.douyinvod.com/upload.mp4"})
        return _Response(
            200,
            {"content-type": "video/mp4", "content-range": f"bytes 0-0/{self._size}"},
            final_url=url,
        )


@pytest.mark.asyncio
async def test_the_probe_asks_without_a_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    """The play endpoint answers a plain GET: 6 of 6 calls on 2026-12-09, no
    cookie and no a_bogus, with `ratio=default` carrying the 57.27 MB upload.
    Signing it added a failure mode and no benefit, so it is not signed."""
    monkeypatch.setattr(original, "PROBE_RETRY_DELAY", 0)
    signer = _CountingSigner()
    transport = _Transport([(200, 50_788_292)])

    probed = await original.probe_original(_pool(), transport, signer, None, "video-uri", MEDIA_4K)

    assert probed == ("https://v9.douyinvod.com/upload.mp4", 50_788_292)
    assert signer.calls == 0
    assert transport.play_specs, "the unsigned probe should have sent the params itself"
    assert transport.play_specs[0].params.get("video_id") == "video-uri"
    assert not any(k in transport.play_specs[0].params for k in ("a_bogus", "X-Bogus", "msToken"))


@pytest.mark.asyncio
async def test_a_post_that_only_answers_when_signed_still_promotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unsigned path is the normal one, not the only one: a post behind a
    gate we have not mapped still gets its upload from the signed fallback."""
    monkeypatch.setattr(original, "PROBE_RETRY_DELAY", 0)
    signer = _CountingSigner()
    transport = _SignedOnlyTransport()

    probed = await original.probe_original(_pool(), transport, signer, None, "video-uri", MEDIA_4K)

    assert probed == ("https://v9.douyinvod.com/upload.mp4", 50_788_292)
    assert signer.calls >= 1
