"""Original-upload promotion for media downloads.

The web detail response's ``bit_rate`` ladder tops out at transcodes: for one
measured post the highest gear was a 2160x2880 file at 3 Mbps while the upload
the author actually sent was 2160x2880 at 17 Mbps - same pixels, nothing like
the same picture. The original is reachable through exactly one more endpoint,
``/aweme/v1/play/?ratio=default``, which 302-redirects to it on the CDN. The
ladder never contains that tier, so no amount of choosing better from it helps.

The mechanism and its two guards follow jiji262/douyin-downloader's
``_maybe_promote_original_candidate``:

* **Compare real sizes before preferring the original.** An upscaled re-encode
  can be *larger* than the original while looking worse; promoting on "is
  original" alone would trade quality away for bytes.
* **Probe with a one-byte range.** The original can be several times the size
  of the selected gear, and a download that will not be used should not be
  paid for.

The probe costs one extra ranged request per video download, so it happens at
download time only - never during parsing, where a bulk job would multiply the
cost by every post it touches. Anything that fails leaves the plan exactly as
it was; the ladder's streams are still there and still downloadable.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from dtk.core.logging import get_logger
from dtk.core.types import IdentityState, Platform
from dtk.media.plan import Plan
from dtk.signing import SigningSession
from dtk.signing.base import RequestSpec as SigningRequestSpec
from dtk.signing.base import StaticFingerprint
from dtk.transport.base import RequestSpec as TransportRequestSpec
from dtk.transport.base import TransportIdentity

log = get_logger(__name__)

#: The endpoint that 302s to the upload. ``ratio`` names a transcode tier, and
#: which tier you ask for decides which asset comes back - so the ratio is a
#: question with several right answers, not a constant.
PLAY_URL: Final = "https://www.douyin.com/aweme/v1/play/"

#: The probe is one ranged byte; ten seconds is generous for a signature and a
#: redirect, and a slow CDN should cost the download nothing but the fallback.
PROBE_TIMEOUT: Final = 10.0

_RANGE: Final = "bytes=0-0"

#: ``content-range: bytes 0-0/<total>`` - the file's real size, which is what
#: the promotion decision is made on.
_CONTENT_RANGE: Final = re.compile(r"bytes\s+\d+-\d+/(\d+)")

#: Ratio strings Douyin's play endpoint answers, keyed by the SHORT edge they
#: correspond to. The short edge is the smaller of width/height, so a portrait
#: 1080x1920 is keyed at 1080 and a landscape 1920x1080 at 1080 too - which is
#: why this is keyed on the shorter number and not on height.
RATIO_BY_SHORT_EDGE: Final[Mapping[int, str]] = MappingProxyType(
    {
        480: "360p",
        540: "360p",
        640: "480p",
        720: "540p",
        854: "720p",
        960: "720p",
        1080: "1080p",
        1280: "1080p",
        1440: "1440p",
        2160: "1440p",
        2560: "1440p",
    }
)

#: What ``ratio=default`` is worth asking for at all. It names no tier, and on
#: some posts it lands on the upload (measured: 29.5 MB where the ladder topped
#: out at 3.3 MB) while on others it lands on a transcode below the ladder's own
#: best (measured: 1.9 MB against a 20.65 MB upload for the same 1080x1920 post).
#: So it stays in the rotation as a second question, not as the only one.
DEFAULT_RATIO: Final = "default"


def _probe_params(uri: str, ratio: str) -> dict[str, str]:
    return {
        "video_id": uri,
        "ratio": ratio,
        "line": "0",
        "is_play_url": "1",
        "watermark": "0",
        "source": "PackSourceEnum_PUBLISH",
    }


def ratio_answers(media: Mapping[str, Any] | None) -> list[str]:
    """The ratios one probe run will ask, in order. For the log line."""
    named = ladder_ratio(media)
    return [named, DEFAULT_RATIO] if named else [DEFAULT_RATIO]


def ladder_ratio(media: Mapping[str, Any] | None) -> str | None:
    """The ratio that names the best rendition the ladder says it has.

    Douyin names renditions by their short edge, so this is the ladder's own
    geometry read back into the vocabulary the play endpoint speaks. Returns
    ``None`` when the manifest declares no usable geometry, which leaves only
    ``default`` to ask.
    """
    best = 0
    streams: list[Mapping[str, Any]] = []
    video = (media or {}).get("video")
    if isinstance(video, Mapping):
        streams.append(video)
    alternates = (media or {}).get("streams")
    if isinstance(alternates, list):
        streams.extend(entry for entry in alternates if isinstance(entry, Mapping))
    for stream in streams:
        try:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
        except (TypeError, ValueError):
            continue
        if width <= 0 or height <= 0:
            continue
        short_edge = min(width, height)
        if short_edge > best:
            best = short_edge
    return RATIO_BY_SHORT_EDGE.get(best)


async def _usable_identity(pool: Any, session: AsyncSession) -> Any:
    """One identity to sign the probe with, or ``None`` when the pool is dry.

    A signed-in identity is preferred, and this preference is the difference
    between getting the upload and not. ``/aweme/v1/play/`` is one of the
    endpoints Douyin serves to logged-in sessions and refuses to guests: the
    probe then 403s after its redirect and the ladder's top transcode stands.
    Since the pool is mostly guest jars, picking the first candidate means
    picking a guest almost every time, so the walk is sorted rather than
    taken in whatever order the pool returned.
    """
    fallback: Any = None
    for state in (IdentityState.ACTIVE, IdentityState.COOLING, IdentityState.DEGRADED):
        for candidate in await pool.candidates(session, Platform.DOUYIN, state):
            identity = await pool.load(session, candidate.identity_id)
            if identity is None:
                continue
            if getattr(identity, "authenticated", False):
                return identity
            if fallback is None:
                fallback = identity
    return fallback


def _total_size(content_range: str | None) -> int | None:
    if not content_range:
        return None
    match = _CONTENT_RANGE.match(content_range.strip())
    if not match:
        return None
    total = int(match.group(1))
    return total if total > 0 else None


async def probe_original(
    pool: Any,
    transport: Any,
    signers: Any,
    session: AsyncSession,
    uri: str,
    media: Mapping[str, Any] | None = None,
) -> tuple[str, int] | None:
    """Return ``(cdn_url, size)`` for the biggest upload we can reach, or ``None``.

    Several ratios are asked of the endpoint and the largest answer wins. The
    ratio that names the ladder's own top tier comes first because it is the
    one that reliably reaches the upload on a post whose ladder tops out at
    1080p; ``default`` is asked second because it is the one that reaches it on
    a 4K post. Asking only one of them loses a measurable share of uploads -
    measured on the same 1080x1920 post, ``default`` returned 1.9 MB where
    ``1080p`` returned the 20.65 MB upload, and the size guard then correctly
    discarded the smaller one as a downgrade.

    ``None`` is the common answer and never an error: no usable identity, a
    refused signature, a WAF page, or a probe that found nothing better all
    mean "keep the plan as it was".
    """
    try:
        identity = await _usable_identity(pool, session)
    except Exception as exc:
        log.warning("media.original.identity_failed", error=str(exc))
        return None
    if identity is None:
        return None

    sender = TransportIdentity(
        id=identity.id,
        platform=Platform.DOUYIN,
        cookies=identity.cookies,
        fingerprint=identity.fingerprint,
        proxy_url=identity.proxy_url,
    )

    ratios: list[str] = []
    named = ladder_ratio(media)
    if named:
        ratios.append(named)
    if DEFAULT_RATIO not in ratios:
        ratios.append(DEFAULT_RATIO)

    best: tuple[str, int] | None = None
    for ratio in ratios:
        probed = await _probe_once(sender, transport, signers, uri, ratio)
        if probed is None:
            continue
        if best is None or probed[1] > best[1]:
            best = probed
    return best


async def _probe_once(
    sender: TransportIdentity,
    transport: Any,
    signers: Any,
    uri: str,
    ratio: str,
) -> tuple[str, int] | None:
    """One signed ranged request for one ratio. ``None`` for anything unusable."""
    params = _probe_params(uri, ratio)
    try:
        signed = await signers.sign(
            SigningRequestSpec.get(PLAY_URL, params),
            StaticFingerprint.of(sender.fingerprint),
            SigningSession(
                cookies=sender.cookies,
                proxy_url=sender.proxy_url,
                identity_id=str(sender.id),
            ),
            platform=Platform.DOUYIN,
        )
    except Exception as exc:  # a signer outage is not a download failure
        log.warning("media.original.sign_failed", ratio=ratio, error=str(exc))
        return None

    headers = dict(signed.headers or {})
    headers["Range"] = _RANGE
    headers.setdefault("Referer", "https://www.douyin.com/")
    spec = TransportRequestSpec(
        # The signed query travels byte for byte, exactly as signed.
        url=signed.signed_url(PLAY_URL) if signed.query else PLAY_URL,
        method="GET",
        params=None if signed.query else {k: str(v) for k, v in params.items()},
        headers=headers,
        endpoint="media.original_probe",
    )
    try:
        response = await transport.request(sender, spec, PROBE_TIMEOUT)
    except Exception as exc:
        log.warning("media.original.probe_failed", error=str(exc))
        return None

    content_type = (response.header("content-type") or "").split(";")[0].strip().lower()
    final_url = response.final_url or PLAY_URL

    # A 200 with an HTML body is a WAF page, not the upload - and treating a
    # rejection as a video is how a download list fills with error pages.
    if response.status in (301, 302, 307, 308):
        location = response.header("location")
        if not location or PLAY_URL in location:
            return None
        final_url = location
    elif content_type.startswith("video/") or content_type == "application/octet-stream":
        size = _total_size(response.header("content-range"))
        if size and PLAY_URL not in final_url:
            return final_url, size
        return None
    else:
        return None

    # The transport did not follow the redirect; ask the CDN itself, where the
    # one-byte range carries the total size back in its content-range.
    probe = TransportRequestSpec(
        url=final_url,
        method="GET",
        headers={"Range": _RANGE},
        endpoint="media.original_probe",
    )
    try:
        head = await transport.request(sender, probe, PROBE_TIMEOUT)
    except Exception as exc:
        log.warning("media.original.probe_failed", error=str(exc))
        return None
    size = _total_size(head.header("content-range"))
    if size:
        return final_url, size
    return None


def _promote(plan: Plan, original_url: str) -> Plan:
    """Put the upload first among the video mirrors, keeping every fallback."""
    items = []
    promoted = False
    for item in plan.items:
        if not promoted and item.kind == "video":
            mirrors = (
                original_url,
                *(url for url in item.mirrors if url != original_url),
            )
            items.append(replace(item, mirrors=mirrors))
            promoted = True
        else:
            items.append(item)
    return replace(plan, items=tuple(items)) if promoted else plan


async def maybe_promote(
    pool: Any,
    transport: Any,
    signers: Any,
    session: AsyncSession,
    media: Mapping[str, Any] | None,
    plan: Plan,
) -> Plan:
    """Promote the upload over the ladder when it is worth the bytes.

    ``media`` is the parsed manifest as the archive stores it. Only Douyin is
    known to answer ``/aweme/v1/play/`` this way; other platforms keep their
    plan untouched.
    """
    video = (media or {}).get("video")
    if not isinstance(video, dict):
        return plan
    uri = video.get("uri")
    if not uri:
        # Parsed before this build knew to keep the uri; the ladder it already
        # has is still the best on offer.
        return plan

    probed = await probe_original(pool, transport, signers, session, str(uri), media)
    if not probed:
        return plan
    original_url, original_size = probed

    selected_url = next(
        (item.mirrors[0] for item in plan.items if item.kind == "video" and item.mirrors),
        None,
    )
    streams: list[Mapping[str, Any]] = [video]
    alternates = (media or {}).get("streams")
    if isinstance(alternates, list):
        streams.extend(entry for entry in alternates if isinstance(entry, Mapping))
    selected = next(
        (
            stream
            for stream in streams
            if selected_url is not None
            and (
                stream.get("url") == selected_url
                or (isinstance(stream.get("urls"), list) and selected_url in stream["urls"])
            )
        ),
        {},
    )
    try:
        selected_size = int(selected.get("size_bytes") or 0)
    except (TypeError, ValueError):
        selected_size = 0
    if selected_size and original_size <= selected_size:
        log.info(
            "media.original.skipped",
            reason="ladder_gear_is_not_smaller",
            original_size=original_size,
            selected_size=selected_size,
        )
        return plan

    log.info(
        "media.original.promoted",
        original_size=original_size,
        selected_size=selected_size,
        ratio=ratio_answers(media),
    )
    return _promote(plan, original_url)
