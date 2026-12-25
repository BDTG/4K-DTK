"""The stored-file endpoint gets its own wider rate-limit bucket.

One Library page asks for a cover per card, so a page of two hundred posts is
two hundred file requests in a minute: charged to the API's 120-a-minute
budget they answer 429 halfway down and the covers stay blank. The file bucket
is wider and separate, so the API's own budget is untouched.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from dtk.api import deps
from dtk.core.errors import RateLimited


class _FakeRedis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.ttls: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, ttl: int) -> None:
        self.ttls[key] = ttl


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)


def _principal() -> SimpleNamespace:
    return SimpleNamespace(
        subject="user:7",
        api_key_id=None,
        user_id="u7",
        rate_limit_per_min=None,
    )


def _request() -> SimpleNamespace:
    return SimpleNamespace(
        client=None,
        state=SimpleNamespace(),
        app=SimpleNamespace(state=SimpleNamespace(config={"api.default_rate_limit_per_min": 120})),
    )


async def test_a_wall_of_covers_fits_the_media_bucket(monkeypatch) -> None:
    redis = _FakeRedis()
    monkeypatch.setattr(deps, "get_redis", lambda: redis)
    monkeypatch.setattr(deps, "datetime", _FixedDatetime)
    request = _request()
    principal = _principal()

    for _ in range(130):
        await deps.enforce_media_rate_limit(request, principal)

    assert len(redis.counts) == 1
    key = next(iter(redis.counts))
    assert key.endswith(":media")
    assert redis.counts[key] == 130
    assert request.state.rate_limit[0] == 120 * deps.MEDIA_RATE_MULTIPLIER


async def test_a_media_reading_script_still_stops(monkeypatch) -> None:
    redis = _FakeRedis()
    monkeypatch.setattr(deps, "get_redis", lambda: redis)
    monkeypatch.setattr(deps, "datetime", _FixedDatetime)

    for _ in range(120 * deps.MEDIA_RATE_MULTIPLIER):
        await deps.enforce_media_rate_limit(_request(), _principal())
    with pytest.raises(RateLimited):
        await deps.enforce_media_rate_limit(_request(), _principal())


async def test_media_requests_do_not_spend_the_api_budget(monkeypatch) -> None:
    redis = _FakeRedis()
    monkeypatch.setattr(deps, "get_redis", lambda: redis)
    monkeypatch.setattr(deps, "datetime", _FixedDatetime)

    # 130 file reads exhaust what the API's own 120-a-minute budget would
    # allow, yet the API bucket is untouched and the 121st API call goes on to
    # set the 429, not to inherit it.
    for _ in range(130):
        await deps.enforce_media_rate_limit(_request(), _principal())
    api_request = _request()
    for _ in range(120):
        await deps.enforce_rate_limit(api_request, _principal())
    with pytest.raises(RateLimited):
        await deps.enforce_rate_limit(api_request, _principal())
    media = [k for k in redis.counts if k.endswith(":media")]
    api = [k for k in redis.counts if not k.endswith(":media")]
    assert len(media) == 1 and redis.counts[media[0]] == 130
    assert len(api) == 1 and redis.counts[api[0]] == 121
