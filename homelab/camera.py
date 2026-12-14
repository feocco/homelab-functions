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
import json
import logging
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
IMAGE_REF = re.compile(r"^(?P<slug>[a-z0-9_]+)-(?P<stamp>\d{8}T\d{6}Z)-[0-9a-f]{8}$")
_STAMP = "%Y%m%dT%H%M%SZ"
# aioice logs every ICE candidate pair at INFO, with addresses. Keep the service log to warnings.
logging.getLogger("aioice").setLevel(logging.WARNING)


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
        peer.addTransceiver("audio", direction="recvonly")
        peer.addTransceiver("video", direction="recvonly")
        peer.createDataChannel("dataSendChannel")

        @peer.on("track")
        def on_track(track: Any) -> None:
            if track.kind == "video":
                tasks.append(asyncio.ensure_future(_read_frames(track, settings, frame_ready)))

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
        done, _ = await asyncio.wait({frame_ready, signaller}, return_when=asyncio.FIRST_COMPLETED)
        if frame_ready not in done:
            signaller.result()
            raise CameraError("webrtc_failed", "Signaling ended before a frame arrived")
        frame, mean, spread, frames = frame_ready.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if peer is not None:
            await peer.close()
        await ha.close()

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


async def _read_frames(
    track: Any,
    settings: SnapshotSettings,
    ready: asyncio.Future[tuple[Any, float, float, int]],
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


class SnapshotStore:
    """JPEGs and their metadata under one private directory, one folder per UTC day."""

    def __init__(self, root: str, retention_days: int = 30) -> None:
        self.root = Path(root)
        self.retention_days = retention_days

    def save(self, snapshot: Snapshot) -> Path:
        folder = self.root / snapshot.captured_at.astimezone(UTC).strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        image = folder / f"{snapshot.image_ref}.jpg"
        image.write_bytes(snapshot.jpeg)
        (folder / f"{snapshot.image_ref}.json").write_text(
            json.dumps(snapshot.metadata(), sort_keys=True), encoding="utf-8"
        )
        return image

    def _paths(self, image_ref: str) -> tuple[Path, Path]:
        match = IMAGE_REF.fullmatch(image_ref)
        if match is None:
            raise CameraError(
                "invalid_image_ref", "image_ref is not a snapshot reference", status=400
            )
        day = datetime.strptime(match["stamp"], _STAMP).strftime("%Y-%m-%d")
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
                if item.suffix in {".jpg", ".json"}:
                    item.unlink()
            folder.rmdir()
            removed += 1
        return removed
