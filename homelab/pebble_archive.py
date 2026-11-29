"""Permanent, per-ring archive of Pebble Index recordings.

Each clip is two files under the archive root:

    <ring_id>/<YYYY>/<MM>/<DD>/<stamp>_<eventhash>.m4a
    <ring_id>/<YYYY>/<MM>/<DD>/<stamp>_<eventhash>.json

The audio file holds the uploaded bytes exactly as received. The JSON
sidecar holds the event metadata, the transcript, and a sha256 of the audio.
Paths derive only from the ring id, the recording time, and the event id, so
a retried delivery lands on the same files. Nothing here leaves the host.

Export a training manifest:

    python -m homelab.pebble_archive manifest --root /app/data/pebble-audio --out clips.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

SIDECAR_SCHEMA = "pebble-clip/1"
RING_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
ARCHIVED_HEADERS = (
    "X-Audio-Size",
    "X-Index-Delivery",
    "X-Index-Test",
    "X-Index-Timestamp",
    "X-Index-Trigger",
    "X-Index-Webhook-Version",
)
_SECRET_FIELD_RE = re.compile(r"(?i)(token|secret|key|auth|signature|password)")
_AAC_OBJECT_TYPES = {
    1: "aac-main",
    2: "aac-lc",
    3: "aac-ssr",
    4: "aac-ltp",
    5: "he-aac",
    29: "he-aac-v2",
}
_AAC_SAMPLE_RATES = (
    96000,
    88200,
    64000,
    48000,
    44100,
    32000,
    24000,
    22050,
    16000,
    12000,
    11025,
    8000,
    7350,
)
_MP4_CONTAINERS = frozenset({b"moov", b"trak", b"mdia", b"minf", b"stbl"})


def validate_ring_id(ring_id: str) -> str:
    """Return ``ring_id`` if it is a safe path segment, else raise ValueError."""

    if not RING_ID_RE.fullmatch(ring_id):
        raise ValueError(
            "ring id must be 1-32 chars of a-z, 0-9 and '-', starting with a letter or digit"
        )
    return ring_id


@dataclass(frozen=True)
class AudioInfo:
    """What the container says about the audio. Any field may be unknown."""

    codec: str | None = None
    sample_rate_hz: int | None = None
    channels: int | None = None
    duration_seconds: float | None = None


def probe_m4a(data: bytes) -> AudioInfo:
    """Read codec, sample rate, channels and duration from an M4A's boxes.

    Returns ``AudioInfo()`` with unknown fields when the bytes are not a
    parseable MP4. It never decodes audio.
    """

    try:
        return _probe_m4a(data)
    except (IndexError, ValueError, struct.error):
        return AudioInfo()


def _probe_m4a(data: bytes) -> AudioInfo:
    mdhd = _find_box(data, (b"moov", b"trak", b"mdia", b"mdhd"))
    stsd = _find_box(data, (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"))
    duration = None
    if mdhd is not None:
        version = mdhd[0]
        if version == 1:
            timescale, length = struct.unpack(">IQ", mdhd[20:32])
        else:
            timescale, length = struct.unpack(">II", mdhd[12:20])
        if timescale:
            duration = round(length / timescale, 3)
    if stsd is None or len(stsd) < 16:
        return AudioInfo(duration_seconds=duration)
    entry = stsd[8:]
    entry_size, entry_type = struct.unpack(">I4s", entry[:8])
    if entry_type != b"mp4a":
        return AudioInfo(codec=entry_type.decode("latin-1"), duration_seconds=duration)
    channels = struct.unpack(">H", entry[24:26])[0]
    sample_rate = struct.unpack(">I", entry[32:36])[0] >> 16
    codec = "mp4a"
    esds = dict(_boxes(entry[36:entry_size])).get(b"esds")
    asc = _audio_specific_config(esds[4:]) if esds else None
    if asc is not None:
        codec, asc_rate, asc_channels = _parse_asc(asc)
        sample_rate = asc_rate or sample_rate
        channels = asc_channels or channels
    return AudioInfo(
        codec=codec, sample_rate_hz=sample_rate, channels=channels, duration_seconds=duration
    )


def _boxes(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    offset = 0
    while offset + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[offset : offset + 8])
        header = 8
        if size == 1:
            size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
            header = 16
        elif size == 0:
            size = len(data) - offset
        if size < header:
            raise ValueError("bad box size")
        yield kind, data[offset + header : offset + size]
        offset += size


def _find_box(data: bytes, path: tuple[bytes, ...]) -> bytes | None:
    head, rest = path[0], path[1:]
    for kind, body in _boxes(data):
        if kind != head:
            continue
        if not rest:
            return body
        if kind in _MP4_CONTAINERS:
            found = _find_box(body, rest)
            if found is not None:
                return found
    return None


def _descriptor(data: bytes, offset: int) -> tuple[int, int, int]:
    tag = data[offset]
    offset += 1
    length = 0
    for _ in range(4):
        byte = data[offset]
        offset += 1
        length = (length << 7) | (byte & 0x7F)
        if not byte & 0x80:
            break
    return tag, offset, length


def _audio_specific_config(esds: bytes) -> bytes | None:
    tag, offset, _ = _descriptor(esds, 0)
    if tag != 0x03:
        return None
    flags = esds[offset + 2]
    offset += 3
    if flags & 0x80:
        offset += 2
    if flags & 0x40:
        offset += 1 + esds[offset]
    if flags & 0x20:
        offset += 2
    tag, offset, _ = _descriptor(esds, offset)
    if tag != 0x04:
        return None
    tag, offset, length = _descriptor(esds, offset + 13)
    if tag != 0x05:
        return None
    return esds[offset : offset + length]


def _parse_asc(asc: bytes) -> tuple[str, int | None, int | None]:
    bits = int.from_bytes(asc[:5].ljust(5, b"\0"), "big")
    width = 40
    position = 0

    def take(count: int) -> int:
        nonlocal position
        position += count
        return (bits >> (width - position)) & ((1 << count) - 1)

    object_type = take(5)
    if object_type == 31:
        object_type = 32 + take(6)
    rate_index = take(4)
    rate = (
        take(24)
        if rate_index == 15
        else (_AAC_SAMPLE_RATES[rate_index] if rate_index < len(_AAC_SAMPLE_RATES) else None)
    )
    channels = take(4) or None
    return _AAC_OBJECT_TYPES.get(object_type, f"mp4a-aot{object_type}"), rate, channels


@dataclass(frozen=True)
class ClipLocation:
    audio: Path
    sidecar: Path


class PebbleAudioArchive:
    """Write-once clip store rooted at the service's private data volume."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def location(self, ring_id: str, event_id: str, recorded_at: str) -> ClipLocation:
        moment = _parse_utc(recorded_at)
        stamp = moment.strftime("%Y%m%dT%H%M%S") + f"{moment.microsecond // 1000:03d}Z"
        event_hash = hashlib.sha256(event_id.encode()).hexdigest()[:16]
        folder = (
            self.root / validate_ring_id(ring_id) / f"{moment:%Y}" / f"{moment:%m}" / f"{moment:%d}"
        )
        base = f"{stamp}_{event_hash}"
        return ClipLocation(audio=folder / f"{base}.m4a", sidecar=folder / f"{base}.json")

    def store(
        self,
        *,
        ring_id: str,
        event_id: str,
        gesture: str,
        ring_id_source: str = "token",
        recorded_at: str,
        received_at: str,
        audio: bytes,
        content_type: str,
        original_filename: str,
        transcript: str | None,
        transcript_source: str | None,
        fields: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> ClipLocation:
        """Archive one clip. Rerunning with the same event converges on the same files.

        The first audio and sidecar stored for an event are kept; a retry never
        replaces them. ``set_transcript`` is the only later edit.
        """

        location = self.location(ring_id, event_id, recorded_at)
        location.audio.parent.mkdir(parents=True, exist_ok=True)
        if not location.audio.exists():
            _write_atomic(location.audio, audio)
        stored = location.audio.read_bytes()
        info = probe_m4a(stored)
        sidecar = {
            "schema": SIDECAR_SCHEMA,
            "event_id": event_id,
            "ring_id": ring_id,
            "ring_id_source": ring_id_source,
            "gesture": gesture,
            "recorded_at": recorded_at,
            "received_at": received_at,
            "transcript": transcript,
            "transcript_source": transcript_source,
            "audio": {
                "file": location.audio.name,
                "bytes": len(stored),
                "sha256": hashlib.sha256(stored).hexdigest(),
                "content_type": content_type,
                "original_filename": original_filename,
                **asdict(info),
            },
            "source": {
                "fields": {
                    key: value for key, value in fields.items() if not _SECRET_FIELD_RE.search(key)
                },
                "headers": {name: headers[name] for name in ARCHIVED_HEADERS if name in headers},
            },
        }
        if not location.sidecar.exists():
            _write_atomic(location.sidecar, _sidecar_bytes(sidecar))
        return location

    def set_transcript(self, location: ClipLocation, transcript: str, source: str) -> None:
        sidecar = _read_json(location.sidecar)
        if sidecar is None:
            raise FileNotFoundError(location.sidecar)
        sidecar["transcript"] = transcript
        sidecar["transcript_source"] = source
        _write_atomic(location.sidecar, _sidecar_bytes(sidecar))

    def sidecars(self) -> Iterator[Path]:
        if not self.root.is_dir():
            return
        for ring in sorted(
            path
            for path in self.root.iterdir()
            if path.is_dir() and RING_ID_RE.fullmatch(path.name)
        ):
            yield from sorted(ring.glob("*/*/*/*.json"))

    def manifest(self, *, verify: bool = False) -> Iterator[dict[str, Any]]:
        """Yield one training row per archived clip, oldest first within each ring."""

        for sidecar_path in self.sidecars():
            sidecar = _read_json(sidecar_path)
            if sidecar is None or sidecar.get("schema") != SIDECAR_SCHEMA:
                continue
            audio = sidecar["audio"]
            audio_path = sidecar_path.with_name(audio["file"])
            row = {
                "audio_path": audio_path.relative_to(self.root).as_posix(),
                "transcript": sidecar.get("transcript"),
                "ring_id": sidecar["ring_id"],
                "gesture": sidecar["gesture"],
                "recorded_at": sidecar["recorded_at"],
                "duration_seconds": audio.get("duration_seconds"),
                "sample_rate_hz": audio.get("sample_rate_hz"),
                "codec": audio.get("codec"),
                "sha256": audio["sha256"],
                "event_id": sidecar["event_id"],
            }
            if verify:
                row["sha256_ok"] = (
                    audio_path.is_file()
                    and hashlib.sha256(audio_path.read_bytes()).hexdigest() == audio["sha256"]
                )
            yield row


def write_manifest(archive: PebbleAudioArchive, out: TextIO, *, verify: bool = False) -> int:
    count = 0
    for row in archive.manifest(verify=verify):
        out.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        count += 1
    return count


def _sidecar_bytes(sidecar: Mapping[str, Any]) -> bytes:
    return (json.dumps(sidecar, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def _parse_utc(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp).astimezone(UTC)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_atomic(path: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m homelab.pebble_archive")
    commands = parser.add_subparsers(dest="command", required=True)
    manifest = commands.add_parser(
        "manifest", help="write a JSONL training manifest of archived clips"
    )
    manifest.add_argument(
        "--root", default=os.environ.get("PEBBLE_AUDIO_DIR", "/app/data/pebble-audio")
    )
    manifest.add_argument("--out", default="-", help="output path, or - for stdout")
    manifest.add_argument("--verify", action="store_true", help="recompute each clip's sha256")
    args = parser.parse_args(argv)
    archive = PebbleAudioArchive(args.root)
    if args.out == "-":
        count = write_manifest(archive, sys.stdout, verify=args.verify)
    else:
        with open(args.out, "w", encoding="utf-8") as handle:
            count = write_manifest(archive, handle, verify=args.verify)
    print(f"wrote {count} clips", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
