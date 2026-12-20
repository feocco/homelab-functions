"""On-demand camera snapshots over Home Assistant's WebRTC signaling.

Home Assistant cannot take a still image from a WebRTC-only camera such as a
current Google Nest camera: /api/camera_proxy returns a dark placeholder.
This module opens a short WebRTC session through the camera/webrtc/offer
WebSocket command, reads frames until they look like a real picture, encodes
one as JPEG and closes the session. Snapshots are stored under the service's
private data volume and are only served back through bearer-protected routes.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

from aiohttp import ClientError

from .home_assistant import HomeAssistantConfig, HomeAssistantError, HomeAssistantWebSocketClient

CAMERA_ENTITY = re.compile(r"^camera\.[a-z0-9_]+$")
IMAGE_REF = re.compile(
    r"^(?P<slug>[a-z0-9_]+)-(?P<stamp>\d{8}T\d{6}Z)-[0-9a-f]{8}(?P<crop>-crop)?$"
)
_STAMP = "%Y%m%dT%H%M%SZ"
# aioice logs every ICE candidate pair at INFO, with addresses. Keep the service log to warnings.
logging.getLogger("aioice").setLevel(logging.WARNING)
LOGGER = logging.getLogger(__name__)


class CameraError(RuntimeError):
    """A snapshot failed. code is stable; status is the HTTP status to answer."""

    def __init__(self, code: str, message: str, *, status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class SnapshotSettings:
    """When a decoded frame counts as a real picture, and how long to wait for one.

    A Nest stream starts with dark or flat frames. A frame is real once its
    mean luma and luma spread both pass the thresholds. The capture then keeps
    reading for settle_seconds so exposure and the encoder settle, and keeps
    the last real frame.
    """

    min_luma: float = 20.0
    min_luma_stddev: float = 8.0
    settle_seconds: float = 1.5
    timeout_seconds: float = 45.0
    jpeg_quality: int = 3
    # Hold mode: wait for a real frame at least min_width wide (the Nest stream
    # can switch from 640x360 to 1920x1080 after about 45 s). After hold_seconds
    # the widest real frame seen so far is used instead. 0 turns hold mode off.
    min_width: int = 0
    hold_seconds: float = 0.0


@dataclass(frozen=True)
class Snapshot:
    camera: str
    image_ref: str
    jpeg: bytes
    width: int
    height: int
    mean_luma: float
    luma_stddev: float
    captured_at: datetime
    elapsed_ms: int
    frames: int
    source: str = "sdm_quick"
    fallback: str = ""

    def metadata(self) -> dict[str, Any]:
        return {
            "camera": self.camera,
            "image_ref": self.image_ref,
            "width": self.width,
            "height": self.height,
            "bytes": len(self.jpeg),
            "mean_luma": round(self.mean_luma, 1),
            "luma_stddev": round(self.luma_stddev, 1),
            "captured_at": self.captured_at.isoformat(timespec="seconds"),
            "elapsed_ms": self.elapsed_ms,
            "frames": self.frames,
            "source": self.source,
            "fallback": self.fallback,
        }


def validate_camera(camera: Any) -> str:
    if not isinstance(camera, str) or not CAMERA_ENTITY.fullmatch(camera):
        raise CameraError(
            "invalid_camera", "camera must be a camera entity id like camera.front_door", status=400
        )
    return camera


def new_image_ref(camera: str, captured_at: datetime) -> str:
    slug = camera.removeprefix("camera.")
    return f"{slug}-{captured_at.astimezone(UTC).strftime(_STAMP)}-{secrets.token_hex(4)}"


def is_real_frame(mean_luma: float, luma_stddev: float, settings: SnapshotSettings) -> bool:
    return mean_luma >= settings.min_luma and luma_stddev >= settings.min_luma_stddev


def luma_stats(
    plane: bytes, width: int, height: int, line_size: int, step: int = 4
) -> tuple[float, float]:
    """Mean and standard deviation of a gray plane, sampled every step pixels."""

    total = 0
    squares = 0
    count = 0
    for row in range(0, height, step):
        line = plane[row * line_size : row * line_size + width : step]
        total += sum(line)
        squares += sum(value * value for value in line)
        count += len(line)
    if count == 0:
        return 0.0, 0.0
    mean = total / count
    variance = max(squares / count - mean * mean, 0.0)
    return mean, variance**0.5


def ice_servers(client_config: dict[str, Any]) -> list[dict[str, Any]]:
    """ICE servers from Home Assistant's client config, TURN over TCP first.

    aiortc uses only the first TURN URL it finds. TURN over TCP works on
    networks that drop outbound UDP, and ICE still prefers a direct UDP pair
    when one connects.
    """

    servers = []
    for server in (client_config.get("configuration") or {}).get("iceServers") or []:
        urls = server.get("urls") or []
        if isinstance(urls, str):
            urls = [urls]
        ordered = sorted(
            urls, key=lambda url: 0 if url.startswith("turn:") and "transport=tcp" in url else 1
        )
        servers.append(
            {
                "urls": ordered,
                "username": server.get("username"),
                "credential": server.get("credential"),
            }
        )
    return servers


def normalize_answer_sdp(sdp: str) -> str:
    """Make a Nest SDP answer parseable by aiortc.

    Nest sends candidates with an empty foundation ("a=candidate: 1 udp ..."),
    TCP and ssltcp candidates aiortc cannot use, and repeated payload types
    on the video m-line. Give each candidate a foundation, keep UDP candidates
    only, and drop the repeated payload types.
    """

    lines = []
    for line in sdp.splitlines():
        if line.startswith("a=candidate:"):
            parts = line.removeprefix("a=candidate:").split()
            if len(parts) > 1 and parts[1].lower() in {"udp", "tcp", "ssltcp"}:
                parts = ["0", *parts]
            if len(parts) < 3 or parts[2].lower() != "udp":
                continue
            line = "a=candidate:" + " ".join(parts)
        elif line.startswith("m="):
            head = line.split()
            line = " ".join([*head[:3], *dict.fromkeys(head[3:])])
        lines.append(line)
    return "\r\n".join(lines) + "\r\n"


def _home_assistant_error(exc: HomeAssistantError) -> CameraError:
    message = str(exc)
    if "auth failed" in message:
        return CameraError("ha_auth_failed", "Home Assistant rejected the token")
    if "not found" in message.lower():
        return CameraError("camera_not_found", message, status=404)
    return CameraError("webrtc_failed", message)


async def capture_snapshot(
    ha_url: str,
    token: str,
    camera: str,
    settings: SnapshotSettings | None = None,
) -> Snapshot:
    """Open a WebRTC session for camera, wait for a real frame, and return it as JPEG."""

    settings = settings or SnapshotSettings()
    camera = validate_camera(camera)
    started = time.monotonic()
    try:
        async with asyncio.timeout(settings.timeout_seconds):
            return await _capture(ha_url, token, camera, settings, started)
    except TimeoutError as exc:
        raise CameraError(
            "snapshot_timeout",
            f"No real frame from {camera} within {settings.timeout_seconds:.0f}s",
            status=504,
        ) from exc
    except HomeAssistantError as exc:
        raise _home_assistant_error(exc) from exc
    except (ClientError, OSError) as exc:
        raise CameraError("ha_unreachable", "Could not reach Home Assistant") from exc


async def _capture(
    ha_url: str, token: str, camera: str, settings: SnapshotSettings, started: float
) -> Snapshot:
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
    from aiortc.sdp import candidate_from_sdp

    # One socket per session: closing it ends the offer subscription, and Home
    # Assistant then closes the camera's WebRTC session.
    ha = HomeAssistantWebSocketClient(
        HomeAssistantConfig(
            ha_url, token, request_timeout_seconds=min(20, settings.timeout_seconds)
        )
    )
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def on_event(event: dict[str, Any]) -> None:
        await events.put(event)

    ha.add_event_handler(on_event)
    peer: Any = None
    tasks: list[asyncio.Future[Any]] = []
    await ha.connect()
    try:
        reply = await ha.request({"type": "camera/webrtc/get_client_config", "entity_id": camera})
        servers = [RTCIceServer(**server) for server in ice_servers(reply.get("result") or {})]
        peer = RTCPeerConnection(RTCConfiguration(iceServers=servers))
        loop = asyncio.get_running_loop()
        frame_ready: asyncio.Future[tuple[Any, float, float, int]] = loop.create_future()
        widest: list[tuple[Any, float, float, int]] = []
        peer.addTransceiver("audio", direction="recvonly")
        peer.addTransceiver("video", direction="recvonly")
        peer.createDataChannel("dataSendChannel")

        @peer.on("track")
        def on_track(track: Any) -> None:
            if track.kind == "video":
                tasks.append(
                    asyncio.ensure_future(_read_frames(track, settings, frame_ready, widest))
                )

        await peer.setLocalDescription(await peer.createOffer())
        await ha.request(
            {"type": "camera/webrtc/offer", "entity_id": camera, "offer": peer.localDescription.sdp}
        )

        async def signal() -> None:
            while True:
                event = await events.get()
                if event.get("type") == "answer":
                    answer = normalize_answer_sdp(event["answer"])
                    await peer.setRemoteDescription(
                        RTCSessionDescription(sdp=answer, type="answer")
                    )
                elif event.get("type") == "candidate":
                    remote = event.get("candidate") or {}
                    raw = str(remote.get("candidate") or "").removeprefix("candidate:")
                    fixed = normalize_answer_sdp("a=candidate:" + raw).strip()
                    if fixed:
                        candidate = candidate_from_sdp(fixed.removeprefix("a=candidate:"))
                        candidate.sdpMid = remote.get("sdpMid")
                        candidate.sdpMLineIndex = remote.get("sdpMLineIndex")
                        await peer.addIceCandidate(candidate)
                elif event.get("type") == "error":
                    detail = event.get("message", "")
                    raise CameraError("webrtc_failed", f"Camera stream error: {detail}")

        signaller = asyncio.ensure_future(signal())
        tasks.append(signaller)
        done, _ = await asyncio.wait(
            {frame_ready, signaller},
            timeout=settings.hold_seconds or None,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if frame_ready in done:
            frame, mean, spread, frames = frame_ready.result()
        elif signaller in done:
            signaller.result()
            raise CameraError("webrtc_failed", "Signaling ended before a frame arrived")
        elif widest:
            frame, mean, spread, frames = widest[0]
        else:
            raise CameraError(
                "snapshot_timeout",
                f"No real frame from {camera} within {settings.hold_seconds:.0f}s",
                status=504,
            )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if peer is not None:
            await _close_quietly(peer.close(), "peer connection")
        await _close_quietly(ha.close(), "Home Assistant socket")

    captured_at = datetime.now(UTC)
    return Snapshot(
        camera=camera,
        image_ref=new_image_ref(camera, captured_at),
        jpeg=encode_jpeg(frame, settings.jpeg_quality),
        width=frame.width,
        height=frame.height,
        mean_luma=mean,
        luma_stddev=spread,
        captured_at=captured_at,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        frames=frames,
    )


CLEANUP_TIMEOUT_SECONDS = 5.0


async def _close_quietly(closing: Any, what: str) -> None:
    """Close one session resource, giving up after CLEANUP_TIMEOUT_SECONDS."""

    try:
        async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
            await closing
    except Exception as exc:  # cleanup must never hide the capture's own result
        LOGGER.warning("Closing the %s failed: %s", what, type(exc).__name__)


def crop_and_upscale(jpeg: bytes, crop: CropRegion) -> bytes:
    """Crop a JPEG to a normalized region and upscale it with Lanczos for vision."""

    import av
    import av.filter

    with av.open(io.BytesIO(jpeg), mode="r") as container:
        frame = next(container.decode(video=0))
    width, height = frame.width, frame.height
    left, top, right, bottom = crop.pixel_box(width, height)
    crop_w, crop_h = right - left, bottom - top
    factor = max(1.0, crop.min_short_side / min(crop_w, crop_h))
    out_w = round(crop_w * factor / 2) * 2
    out_h = round(crop_h * factor / 2) * 2
    graph = av.filter.Graph()
    source = graph.add_buffer(template=frame)
    cut = graph.add("crop", f"{crop_w}:{crop_h}:{left}:{top}")
    scale = graph.add("scale", f"{out_w}:{out_h}:flags=lanczos")
    sink = graph.add("buffersink")
    source.link_to(cut)
    cut.link_to(scale)
    scale.link_to(sink)
    graph.configure()
    graph.push(frame)
    return encode_jpeg(graph.pull(), 2)


class CropRegion:
    """A normalized crop box (fractions of width and height) with padding."""

    def __init__(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        padding: float = 0.0,
        min_short_side: int = 512,
    ) -> None:
        self.x, self.y, self.w, self.h = x, y, w, h
        self.padding = padding
        self.min_short_side = min_short_side

    def pixel_box(self, width: int, height: int) -> tuple[int, int, int, int]:
        left = max(0, int((self.x - self.padding) * width))
        top = max(0, int((self.y - self.padding) * height))
        right = min(width, round((self.x + self.w + self.padding) * width))
        bottom = min(height, round((self.y + self.h + self.padding) * height))
        # 4:2:0 JPEG crops on even boundaries.
        left, top = left - left % 2, top - top % 2
        right, bottom = min(width, right + right % 2), min(height, bottom + bottom % 2)
        return left, top, right, bottom

    def describe(self) -> dict[str, float]:
        return {
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "padding": self.padding,
            "min_short_side": self.min_short_side,
        }


async def _read_frames(
    track: Any,
    settings: SnapshotSettings,
    ready: asyncio.Future[tuple[Any, float, float, int]],
    widest: list[tuple[Any, float, float, int]] | None = None,
) -> None:
    first_real: float | None = None
    frames = 0
    while not ready.done():
        frame = await track.recv()
        frames += 1
        gray = frame.reformat(format="gray")
        plane = gray.planes[0]
        mean, spread = luma_stats(bytes(plane), gray.width, gray.height, plane.line_size)
        if not is_real_frame(mean, spread, settings):
            continue
        if widest is not None and (not widest or frame.width >= widest[0][0].width):
            widest[:] = [(frame, mean, spread, frames)]
        if frame.width < settings.min_width:
            # Still the low-resolution start of the stream: settle only at full width.
            first_real = None
            continue
        now = time.monotonic()
        first_real = first_real or now
        if now - first_real >= settings.settle_seconds:
            ready.set_result((frame, mean, spread, frames))


def encode_jpeg(frame: Any, quality: int) -> bytes:
    """Encode one decoded video frame as a JPEG with PyAV's MJPEG encoder."""

    import av

    codec = av.CodecContext.create("mjpeg", "w")
    codec.width = frame.width
    codec.height = frame.height
    codec.pix_fmt = "yuvj420p"
    codec.time_base = Fraction(1, 90000)
    codec.options = {"qmin": str(quality), "qmax": str(quality)}
    image = frame.reformat(format="yuvj420p")
    image.pts = 0
    packets = [*codec.encode(image), *codec.encode(None)]
    return b"".join(bytes(packet) for packet in packets)


def _write_private(path: Path, data: bytes) -> None:
    """Write a snapshot file readable only by the service user (mode 0600)."""

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o600)


class SnapshotStore:
    """JPEGs and their metadata under one private directory, one folder per UTC day."""

    def __init__(self, root: str, retention_days: int = 30) -> None:
        self.root = Path(root)
        self.retention_days = retention_days

    def save(self, snapshot: Snapshot) -> Path:
        folder = self.root / snapshot.captured_at.astimezone(UTC).strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        image = folder / f"{snapshot.image_ref}.jpg"
        _write_private(image, snapshot.jpeg)
        _write_private(
            folder / f"{snapshot.image_ref}.json",
            json.dumps(snapshot.metadata(), sort_keys=True).encode("utf-8"),
        )
        return image

    def save_crop(self, image_ref: str, jpeg: bytes) -> str:
        """Store the crop a vision check sent to the model, beside its full frame."""

        image, _ = self._paths(image_ref)
        if image_ref.endswith("-crop"):
            raise CameraError("invalid_image_ref", "image_ref must name a full frame", status=400)
        crop_ref = f"{image_ref}-crop"
        image.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_private(image.parent / f"{crop_ref}.jpg", jpeg)
        return crop_ref

    def _paths(self, image_ref: str) -> tuple[Path, Path]:
        match = IMAGE_REF.fullmatch(image_ref)
        if match is None:
            raise CameraError(
                "invalid_image_ref", "image_ref is not a snapshot reference", status=400
            )
        try:
            day = datetime.strptime(match["stamp"], _STAMP).strftime("%Y-%m-%d")
        except ValueError as exc:
            raise CameraError(
                "invalid_image_ref", "image_ref has an invalid timestamp", status=400
            ) from exc
        folder = self.root / day
        return folder / f"{image_ref}.jpg", folder / f"{image_ref}.json"

    def load(self, image_ref: str) -> tuple[bytes, dict[str, Any]]:
        image, meta = self._paths(image_ref)
        if not image.is_file():
            raise CameraError(
                "image_not_found", "No stored snapshot has that image_ref", status=404
            )
        metadata = json.loads(meta.read_text(encoding="utf-8")) if meta.is_file() else {}
        return image.read_bytes(), metadata

    def sweep(self, now: datetime | None = None) -> int:
        """Delete day folders older than the retention window. Returns folders removed."""

        if not self.root.is_dir():
            return 0
        cutoff = (now or datetime.now(UTC)) - timedelta(days=self.retention_days)
        removed = 0
        for folder in sorted(self.root.iterdir()):
            if not (folder.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", folder.name)):
                continue
            if folder.name >= cutoff.strftime("%Y-%m-%d"):
                continue
            for item in folder.iterdir():
                if item.is_file() and item.suffix in {".jpg", ".json"}:
                    item.unlink()
            try:
                folder.rmdir()
            except OSError:
                # A stray file or subdirectory stays; it must not stop the sweep.
                LOGGER.warning("Snapshot folder %s not empty after sweep", folder.name)
                continue
            removed += 1
        return removed
