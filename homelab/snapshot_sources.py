"""Pluggable camera snapshot sources, tried in a configured order.

| Source | How | Resolution | Needs |
| --- | --- | --- | --- |
| google_home_web | GET /snapshot/{camera} on the nest-web-snapshot service, which copies the Google Home web live view's <video> frame | 1920x1080 in about 3 to 6 s | A signed-in Google browser session in that service |
| ha_webrtc_hold | This module's existing Home Assistant WebRTC client (camera.capture_snapshot), held until a real frame is at least min_width wide | 1920x1080 once the Nest stream steps up, after about 45 s; else the widest frame by hold_seconds | Home Assistant only |
| sdm_quick | The same client, first settled frame | 640x360 in a few seconds | Home Assistant only |

capture_chain tries each source in order and returns the first snapshot,
recording which sources failed before it (Snapshot.fallback), so every result
says where its pixels came from.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from aiohttp import ClientError, ClientSession, ClientTimeout

from .camera import (
    CameraError,
    Snapshot,
    SnapshotSettings,
    capture_snapshot,
    is_real_frame,
    luma_stats,
    new_image_ref,
    validate_camera,
)

LOGGER = logging.getLogger(__name__)
SOURCE_NAMES = ("google_home_web", "ha_webrtc_hold", "sdm_quick")
DEFAULT_ORDER = ("google_home_web", "ha_webrtc_hold", "sdm_quick")


class SnapshotSource(Protocol):
    name: str

    async def capture(self, camera: str) -> Snapshot: ...


@dataclass
class HaWebrtcSource:
    """The existing Home Assistant WebRTC client with a given hold policy."""

    name: str
    ha_url: str
    ha_token: str
    settings: SnapshotSettings

    async def capture(self, camera: str) -> Snapshot:
        snapshot = await capture_snapshot(self.ha_url, self.ha_token, camera, self.settings)
        return replace(snapshot, source=self.name)


@dataclass
class GoogleHomeWebSource:
    """Frames from the nest-web-snapshot service. Its camera ids are the entity slugs."""

    base_url: str
    token: str
    timeout_seconds: float = 30.0
    name: str = "google_home_web"

    async def capture(self, camera: str) -> Snapshot:
        camera = validate_camera(camera)
        slug = camera.removeprefix("camera.")
        started = time.monotonic()
        url = f"{self.base_url.rstrip('/')}/snapshot/{slug}"
        try:
            async with (
                ClientSession(timeout=ClientTimeout(total=self.timeout_seconds)) as http,
                http.get(url, headers={"Authorization": f"Bearer {self.token}"}) as resp,
            ):
                body = await resp.read()
                status, content_type, headers = resp.status, resp.content_type, resp.headers
        except (ClientError, OSError, TimeoutError) as exc:
            raise CameraError(
                "web_unreachable", "Could not reach the web snapshot service"
            ) from exc
        if status != 200 or content_type != "image/jpeg":
            raise CameraError(_error_code(body, status), f"web snapshot HTTP {status}")
        mean, spread, width, height = await asyncio.to_thread(_jpeg_stats, body)
        if not is_real_frame(mean, spread, SnapshotSettings()):
            raise CameraError("web_dark_frame", "The web snapshot is blank or dark")
        captured_at = _parse_time(headers.get("X-Snapshot-Captured-At", ""))
        return Snapshot(
            camera=camera,
            image_ref=new_image_ref(camera, captured_at),
            jpeg=body,
            width=width,
            height=height,
            mean_luma=mean,
            luma_stddev=spread,
            captured_at=captured_at,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            frames=1,
            source=self.name,
        )


def _error_code(body: bytes, status: int) -> str:
    import json

    try:
        code = json.loads(body)["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return f"web_http_{status}"
    return f"web_{code}" if isinstance(code, str) and code.isidentifier() else f"web_http_{status}"


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _jpeg_stats(jpeg: bytes) -> tuple[float, float, int, int]:
    import av
    from av.error import FFmpegError

    try:
        with av.open(io.BytesIO(jpeg), mode="r") as container:
            frame = next(container.decode(video=0))
    except (FFmpegError, StopIteration) as exc:
        raise CameraError("web_bad_image", "The web snapshot is not a readable JPEG") from exc
    gray = frame.reformat(format="gray")
    plane = gray.planes[0]
    mean, spread = luma_stats(bytes(plane), gray.width, gray.height, plane.line_size)
    return mean, spread, frame.width, frame.height


# The MCP and HTTP clients give up at 90 s. The whole chain stays under that, and
# every source that still has later sources behind it leaves them a slice.
CHAIN_BUDGET_SECONDS = 80.0
LATER_SOURCE_RESERVE_SECONDS = 10.0


async def capture_chain(
    sources: Sequence[SnapshotSource],
    camera: str,
    *,
    budget_seconds: float = CHAIN_BUDGET_SECONDS,
    reserve_seconds: float = LATER_SOURCE_RESERVE_SECONDS,
) -> Snapshot:
    """First snapshot from sources in order; Snapshot.fallback lists the ones that failed.

    The chain as a whole takes at most budget_seconds. A source that runs out of its
    share is cancelled and recorded as name:chain_budget, so a slow hold cannot starve
    the quick source behind it.
    """

    if not sources:
        raise CameraError("no_snapshot_source", "No snapshot source is configured", status=503)
    deadline = time.monotonic() + budget_seconds
    failures: list[str] = []
    last: CameraError | None = None
    for index, source in enumerate(sources):
        later = len(sources) - index - 1
        share = deadline - time.monotonic() - later * reserve_seconds
        if share <= 0:
            failures.append(f"{source.name}:chain_budget")
            last = CameraError("snapshot_timeout", "The snapshot chain ran out of time", status=504)
            continue
        try:
            async with asyncio.timeout(share) as limit:
                snapshot = await source.capture(camera)
        except CameraError as exc:
            LOGGER.warning("Snapshot source %s failed for %s: %s", source.name, camera, exc.code)
            failures.append(f"{source.name}:{exc.code}")
            last = exc
            continue
        except TimeoutError:
            if not limit.expired():
                raise
            LOGGER.warning(
                "Snapshot source %s ran out of its %.0f s share for %s", source.name, share, camera
            )
            failures.append(f"{source.name}:chain_budget")
            last = CameraError("snapshot_timeout", "The snapshot chain ran out of time", status=504)
            continue
        return replace(snapshot, fallback=",".join(failures))
    assert last is not None
    raise CameraError(
        last.code, f"Every snapshot source failed ({', '.join(failures)})", status=last.status
    )


def build_sources(
    order: str,
    *,
    ha_url: str,
    ha_token: str,
    web_url: str = "",
    web_token: str = "",
    hold_seconds: float = 75.0,
    min_width: int = 1920,
) -> list[SnapshotSource]:
    """Sources from a comma-separated order. google_home_web is skipped while its URL or token is unset."""

    names = [name.strip() for name in (order or ",".join(DEFAULT_ORDER)).split(",") if name.strip()]
    unknown = sorted(set(names) - set(SOURCE_NAMES))
    if unknown:
        raise ValueError(
            f"Unknown snapshot sources {unknown}; expected some of {list(SOURCE_NAMES)}"
        )
    sources: list[SnapshotSource] = []
    for name in names:
        if name == "google_home_web":
            if web_url and web_token:
                sources.append(GoogleHomeWebSource(web_url, web_token))
        elif name == "ha_webrtc_hold":
            hold = SnapshotSettings(
                min_width=min_width, hold_seconds=hold_seconds, timeout_seconds=hold_seconds + 25
            )
            sources.append(HaWebrtcSource(name, ha_url, ha_token, hold))
        else:
            sources.append(HaWebrtcSource(name, ha_url, ha_token, SnapshotSettings()))
    return sources
