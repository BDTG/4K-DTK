"""Douyin 24-hour stories through the app-only mobile API.

The web endpoints drop stories on purpose: ``/aweme/v1/web/aweme/detail/``
answers ``aweme_detail: null`` with ``filter_reason: story_25_filter``, whether
or not the caller is logged in. The app endpoints return the post:

- ``POST /service/2/device_register/`` on ``log.snssdk.com`` issues a
  device_id/install_id pair. Invented ids get an empty body, not an error.
- ``GET /aweme/v1/story/profile/list/`` lists an author's active stories
  (last 7 days) keyed on their numeric uid (``to_uid``), and needs a logged-in
  Douyin cookie. The authenticated identity DTK already holds supplies that.
- ``GET /aweme/v1/play/`` on the video's uri resolves the direct file; for a
  video story the ladder's own ``play_addr`` may hold no URLs.

All requests carry the mobile signature (X-Gorgon / X-Argus / X-Ladon, from
SignerPy). The rest of this module is HTTP plus shaping: what is logged stays
in :mod:`dtk.worker.ops.archive_stories`.
"""

from __future__ import annotations

import binascii
import copy
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from dtk.core.errors import Internal
from dtk.core.logging import get_logger
from dtk.db.models import StoryDevice
from dtk.models.content import Content
from dtk.platforms.douyin import parser

log = get_logger(__name__)

MOBILE_USER_AGENT = (
    "com.ss.android.ugc.aweme/390500 (Linux; U; Android 13; zh_CN; Pixel 6; "
    "Build/TQ3A.230805.001; Cronet/TTNetVersion:6b6f6e6e 2024-04-10 "
    "QuicVersion:47946d2a 2024-03-28)"
)
PLAY_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
REGISTER_HOSTS = ("log.snssdk.com", "api.amemv.com")
MOBILE_HOST = "aweme.snssdk.com"
STORY_PATH = "/aweme/v1/story/profile/list/"
PROFILE_PATH = "/aweme/v1/user/profile/other/"
PLAY_RATIOS = ("default", "1080p", "720p", "540p", "480p")
SIGN_PROFILES = (
    {"license_id": 1611921764, "version": 8404},
    {"license_id": 1611921764, "version": 4404},
)

APP_PARAMS: dict[str, str] = {
    "aid": "1128",
    "app_name": "aweme",
    "version_code": "390500",
    "version_name": "39.5.0",
    "device_platform": "android",
    "os": "android",
    "os_version": "13",
    "ssmix": "a",
    "language": "zh",
    "channel": "wandoujia_aweme",
    "device_type": "Pixel 6",
    "device_brand": "google",
    "resolution": "1080*2400",
    "dpi": "420",
    "host_abi": "arm64-v8a",
    "manifest_version_code": "390500",
    "update_version_code": "390500",
    "ac": "wifi",
}


@dataclass(frozen=True, slots=True)
class MobileDevice:
    device_id: str
    iid: str
    cdid: str
    openudid: str


def _sign(params: dict[str, Any], cookie: str) -> dict[str, str]:
    """Signed headers for one mobile query. SignerPy only imported on use."""
    from SignerPy import sign, trace_id

    query = urlencode(params)
    signed = sign(
        params=query,
        cookie=cookie or None,
        aid=1128,
        license_id=SIGN_PROFILES[0]["license_id"],
        version=SIGN_PROFILES[0]["version"],
        platform=0,
        sdk_version_str="v05.01.02-alpha.7-ov-android",
        sdk_version=83952160,
    )
    return {
        **signed,
        "User-Agent": MOBILE_USER_AGENT,
        "x-tt-trace-id": trace_id(str(params.get("device_id") or "")),
        "sdk-version": "2",
        "passport-sdk-version": "203226",
        **({"Cookie": cookie} if cookie else {}),
    }


def _register_query() -> dict[str, Any]:
    from SignerPy import get

    params = get({**APP_PARAMS, "app_type": "normal", "cpu_support64": "true"})
    params.setdefault("cdid", str(uuid.uuid4()))
    params.setdefault("openudid", binascii.hexlify(os.urandom(8)).decode())
    return params


def _register_payload(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "magic_tag": "ss_app_log",
        "header": {
            "display_name": "\u6296\u97f3",
            "aid": 1128,
            "channel": "wandoujia_aweme",
            "package": "com.ss.android.ugc.aweme",
            "app_version": "39.5.0",
            "version_code": 390500,
            "manifest_version_code": 390500,
            "update_version_code": 390500,
            "sdk_version": "3.9.5",
            "sdk_target_version": 29,
            "os": "Android",
            "os_version": "13",
            "os_api": 33,
            "device_model": "Pixel 6",
            "device_brand": "google",
            "device_manufacturer": "Google",
            "cpu_abi": "arm64-v8a",
            "release_build": "TQ3A.230805.001",
            "density_dpi": 420,
            "display_density": "xhdpi",
            "resolution": "1080x2400",
            "language": "zh",
            "timezone": 8,
            "region": "CN",
            "tz_name": "Asia/Shanghai",
            "cdid": params["cdid"],
            "openudid": params["openudid"],
            "clientudid": str(uuid.uuid4()),
            "google_aid": "",
            "req_id": str(uuid.uuid4()),
        },
        "_gen_time": int(time.time()),
    }


async def _register(client: httpx.AsyncClient) -> MobileDevice | None:
    params = _register_query()
    query = urlencode(params)
    headers = {
        **_sign(params, ""),
        "Content-Type": "application/json; charset=utf-8",
        "sdk-version": "2",
        "User-Agent": MOBILE_USER_AGENT,
    }
    body = json.dumps(_register_payload(params), ensure_ascii=False, separators=(",", ":"))
    for host in REGISTER_HOSTS:
        try:
            response = await client.post(
                f"https://{host}/service/2/device_register/?{query}",
                headers=headers,
                content=body.encode(),
                timeout=20,
            )
            payload = response.json()
        except Exception as exc:
            log.warning("douyin.story.register_failed", host=host, error=type(exc).__name__)
            continue
        device_id = str(payload.get("device_id_str") or payload.get("device_id") or "")
        iid = str(payload.get("install_id_str") or payload.get("install_id") or "")
        if device_id and iid and device_id != "0" and iid != "0":
            return MobileDevice(
                device_id=device_id,
                iid=iid,
                cdid=str(params["cdid"]),
                openudid=str(params["openudid"]),
            )
    return None


async def ensure_device(session: Any, client: httpx.AsyncClient) -> MobileDevice:
    """The platform's app device row, registered once and reused."""
    row = await session.get(StoryDevice, "douyin")
    if row is not None:
        return MobileDevice(
            device_id=row.device_id, iid=row.iid, cdid=row.cdid, openudid=row.openudid
        )
    device = await _register(client)
    if device is None:
        raise Internal("could not register a Douyin app device for the story API")
    session.add(
        StoryDevice(
            platform="douyin",
            device_id=device.device_id,
            iid=device.iid,
            cdid=device.cdid,
            openudid=device.openudid,
            updated_at=datetime.now(UTC),
        )
    )
    await session.flush()
    return device


def _app_params(device: MobileDevice) -> dict[str, Any]:
    ts = int(time.time())
    return {
        "os": "android",
        "os_api": "33",
        "os_version": "13",
        "device_platform": "android",
        "device_type": "Pixel 6",
        "device_brand": "google",
        "host_abi": "arm64-v8a",
        "resolution": "1080*2400",
        "dpi": "420",
        "language": "zh",
        "region": "CN",
        "sys_region": "CN",
        "locale": "zh_CN",
        "mcc_mnc": "46000",
        "carrier_region": "CN",
        "timezone_name": "Asia/Shanghai",
        "timezone_offset": "28800",
        "ac": "wifi",
        "channel": "wandoujia_aweme",
        "aid": "1128",
        "app_name": "aweme",
        "version_code": "390500",
        "version_name": "39.5.0",
        "update_version_code": "390500",
        "device_id": device.device_id,
        "iid": device.iid,
        "install_id": device.iid,
        "openudid": device.openudid,
        "cdid": device.cdid,
        "ssmix": "a",
        "ts": str(ts),
        "_rticket": str(int(time.time() * 1000)),
        "app_type": "normal",
    }


async def _mobile_get(
    client: httpx.AsyncClient,
    path: str,
    extra: dict[str, Any],
    device: MobileDevice,
    cookie: str,
) -> dict[str, Any] | None:
    params = _app_params(device)
    params.update(extra)
    query = urlencode(params)
    url = f"https://{MOBILE_HOST}{path}?{query}"
    try:
        response = await client.get(url, headers=_sign(params, cookie), timeout=25)
    except Exception as exc:
        log.warning("douyin.story.request_failed", path=path, error=type(exc).__name__)
        return None
    if response.status_code != 200 or not response.content:
        log.warning("douyin.story.request_status", path=path, status=response.status_code)
        return None
    try:
        payload = response.json()
    except ValueError:
        log.warning("douyin.story.request_non_json", path=path)
        return None
    if str(payload.get("status_code", "0")) != "0":
        log.warning(
            "douyin.story.request_refused",
            path=path,
            status_code=payload.get("status_code"),
            status_msg=str(payload.get("status_msg") or "")[:80],
        )
        return None
    return payload if isinstance(payload, dict) else None


async def resolve_numeric_uid(
    client: httpx.AsyncClient, device: MobileDevice, cookie: str, sec_uid: str
) -> str | None:
    """The numeric ``uid`` behind a sec_uid, via the app's profile endpoint.

    Some accounts answer this endpoint with an empty body; the caller has a
    web fallback for that case. ``None`` here means "ask the other way".
    """
    payload = await _mobile_get(client, PROFILE_PATH, {"sec_user_id": sec_uid}, device, cookie)
    if payload is None:
        return None
    user = payload.get("user")
    uid = str((user or {}).get("uid") or "") if isinstance(user, dict) else ""
    return uid if uid.isdigit() else None


async def fetch_story_items(
    client: httpx.AsyncClient, device: MobileDevice, cookie: str, numeric_uid: str
) -> list[dict[str, Any]]:
    """Active stories (last 7 days) for one numeric uid, author-filtered."""
    payload = await _mobile_get(
        client,
        STORY_PATH,
        {
            "to_uid": numeric_uid,
            "offset": "0",
            "story_ttl": "7",
            "active_data_size": "20",
            "month_data_size": "4",
            "insert_ids": "",
            "delete_ids": "",
        },
        device,
        cookie,
    )
    if payload is None:
        return []
    return collect_story_items(payload.get("active_data"), numeric_uid=numeric_uid)


def collect_story_items(
    bucket: Any, *, sec_uid: str | None = None, numeric_uid: str | None = None
) -> list[dict[str, Any]]:
    """Every aweme-like dict in a story payload, one per aweme id, in order.

    The list mixes the author's own stories with recommendation entries of
    other authors (a live scan of a watched list carried another author's
    post), so a caller that knows whose list it is must say so; an item that
    names an author is kept only when it matches one of the two ids.
    """
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    def check(node: dict[str, Any]) -> bool:
        if not (node.get("aweme_id") and ("video" in node or "images" in node)):
            return False
        item_id = str(node["aweme_id"])
        raw_author = node.get("author")
        author: dict[str, Any] = raw_author if isinstance(raw_author, dict) else {}
        author_sec = str(author.get("sec_uid") or "")
        author_uid = str(author.get("uid") or "")
        matches = (sec_uid and author_sec == sec_uid) or (numeric_uid and author_uid == numeric_uid)
        if (sec_uid or numeric_uid) and author and not matches:
            return True
        if item_id not in seen:
            seen.add(item_id)
            found.append(node)
        return True

    def visit(node: Any) -> None:
        if isinstance(node, list):
            for child in node:
                visit(child)
        elif isinstance(node, dict) and not check(node):
            for child in node.values():
                visit(child)

    visit(bucket)
    return found


async def resolve_play_url(client: httpx.AsyncClient, video_uri: str) -> tuple[str, int] | None:
    """The largest direct file behind ``/aweme/v1/play/`` for one uri."""
    best: tuple[str, int] | None = None
    headers = {"User-Agent": PLAY_USER_AGENT, "Referer": "https://www.douyin.com/"}
    for ratio in PLAY_RATIOS:
        api = f"https://{MOBILE_HOST}/aweme/v1/play/?video_id={video_uri}&ratio={ratio}&line=0"
        try:
            response = await client.head(api, headers=headers, timeout=20, follow_redirects=True)
            length = int(response.headers.get("content-length", 0))
        except Exception:
            continue
        if length and (best is None or length > best[1]):
            best = (str(response.url), length)
    return best


def is_video_story(item: dict[str, Any]) -> bool:
    images = item.get("images")
    return not (isinstance(images, list) and images)


def with_play_url(item: dict[str, Any], url: str, size: int) -> dict[str, Any]:
    """A copy of the item whose video stream points at the resolved file."""
    prepared = copy.deepcopy(item)
    raw_video = prepared.get("video")
    video: dict[str, Any] = raw_video if isinstance(raw_video, dict) else {}
    raw_addr = video.get("play_addr")
    play_addr: dict[str, Any] = raw_addr if isinstance(raw_addr, dict) else {}
    play_addr["url_list"] = [url]
    play_addr["data_size"] = size
    video["play_addr"] = play_addr
    prepared["video"] = video
    return prepared


def parse_story_item(item: dict[str, Any], *, now: datetime | None = None) -> Content:
    """Parse one story aweme with the ordinary Douyin parser.

    The app payload's aweme object has the same shape as the web detail's, so
    the parser that already knows video/image albums does the work; only the
    wrapping differs.
    """
    return parser.parse_content({"aweme_detail": item}, fetched_at=now or datetime.now(UTC))


__all__ = [
    "MobileDevice",
    "collect_story_items",
    "ensure_device",
    "fetch_story_items",
    "is_video_story",
    "parse_story_item",
    "resolve_numeric_uid",
    "resolve_play_url",
    "with_play_url",
]
