"""Grok vision checks over camera snapshots.

A check is one named question about one camera: a prompt, the labels the
answer must use, an optional notification policy and an optional schedule.
Checks live in a JSON registry (the bundled vision_checks.json, or the file at
VISION_CHECKS_PATH). Every run is written to the vision ledger, whether or not
it notifies anyone.
"""

from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from importlib import resources
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, ClientTimeout

from .camera import CameraError, CropRegion, validate_camera

DEFAULT_VISION_URL = "https://api.x.ai/v1/chat/completions"
DEFAULT_VISION_MODEL = "grok-4.7"
UNKNOWN = "unknown"
NOTIFY_RECIPIENTS = frozenset({"joe"})


class VisionError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class NotifyPolicy:
    """When a result pages Joe. Off unless enabled is true in the registry."""

    enabled: bool = False
    recipient: str = "joe"
    states: tuple[str, ...] = ()
    min_confidence: float = 0.8
    max_per_day: int = 1
    on_change_only: bool = True
    title: str = ""
    message: str = ""


@dataclass(frozen=True)
class Schedule:
    enabled: bool = False
    times: tuple[str, ...] = ()
    timezone: str = "America/New_York"


@dataclass(frozen=True)
class VisionCheck:
    name: str
    camera: str
    prompt: str
    labels: tuple[str, ...]
    notify: NotifyPolicy
    schedule: Schedule
    crop: CropRegion | None = None

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "camera": self.camera,
            "prompt": self.prompt,
            "labels": list(self.labels),
            "notify": {
                "enabled": self.notify.enabled,
                "recipient": self.notify.recipient,
                "states": list(self.notify.states),
                "min_confidence": self.notify.min_confidence,
                "max_per_day": self.notify.max_per_day,
                "on_change_only": self.notify.on_change_only,
            },
            "schedule": {
                "enabled": self.schedule.enabled,
                "times": list(self.schedule.times),
                "timezone": self.schedule.timezone,
            },
            "crop": self.crop.describe() if self.crop else None,
        }


def _parse_check(raw: Any) -> VisionCheck:
    if not isinstance(raw, dict):
        raise TypeError("each check must be an object")
    name = raw.get("name")
    if not isinstance(name, str) or not name.replace("_", "").isalnum():
        raise ValueError("check name must be letters, digits and underscores")
    try:
        camera = validate_camera(raw.get("camera"))
    except CameraError as exc:
        raise ValueError(f"{name}: {exc}") from exc
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError(f"{name}: prompt is required")
    labels = tuple(raw.get("labels") or ())
    if UNKNOWN not in labels or not all(isinstance(label, str) for label in labels):
        raise ValueError(f"{name}: labels must be strings and include {UNKNOWN!r}")
    notify_raw = dict(raw.get("notify") or {})
    notify = NotifyPolicy(
        enabled=bool(notify_raw.get("enabled", False)),
        recipient=str(notify_raw.get("recipient", "joe")),
        states=tuple(notify_raw.get("states") or ()),
        min_confidence=float(notify_raw.get("min_confidence", 0.8)),
        max_per_day=int(notify_raw.get("max_per_day", 1)),
        on_change_only=bool(notify_raw.get("on_change_only", True)),
        title=str(notify_raw.get("title", "")),
        message=str(notify_raw.get("message", "")),
    )
    if notify.recipient not in NOTIFY_RECIPIENTS:
        raise ValueError(f"{name}: vision checks may only notify {sorted(NOTIFY_RECIPIENTS)}")
    if not set(notify.states) <= set(labels):
        raise ValueError(f"{name}: notify states must be labels")
    if notify.enabled and not (notify.title and notify.message):
        raise ValueError(f"{name}: an enabled policy needs a title and message")
    schedule_raw = dict(raw.get("schedule") or {})
    schedule = Schedule(
        enabled=bool(schedule_raw.get("enabled", False)),
        times=tuple(schedule_raw.get("times") or ()),
        timezone=str(schedule_raw.get("timezone", "America/New_York")),
    )
    ZoneInfo(schedule.timezone)
    for slot in schedule.times:
        time.fromisoformat(slot)
    crop = None
    if raw.get("crop") is not None:
        crop_raw = raw["crop"]
        if not isinstance(crop_raw, dict):
            raise ValueError(f"{name}: crop must be an object")
        try:
            values = {key: float(crop_raw[key]) for key in ("x", "y", "w", "h")}
            padding = float(crop_raw.get("padding", 0.0))
            min_short_side = int(crop_raw.get("min_short_side", 512))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{name}: crop needs numeric x, y, w, h") from exc
        if values["w"] <= 0 or values["h"] <= 0 or padding < 0:
            raise ValueError(f"{name}: crop w and h must be positive and padding non-negative")
        if not (0 <= values["x"] < 1 and 0 <= values["y"] < 1):
            raise ValueError(f"{name}: crop x and y must be in [0, 1)")
        if values["x"] + values["w"] > 1.0001 or values["y"] + values["h"] > 1.0001:
            raise ValueError(f"{name}: crop must stay inside the frame")
        if min_short_side < 1 or min_short_side > 2048:
            raise ValueError(f"{name}: crop min_short_side must be between 1 and 2048")
        crop = CropRegion(**values, padding=padding, min_short_side=min_short_side)
    return VisionCheck(name, camera, prompt.strip(), labels, notify, schedule, crop)


def load_registry(path: str = "") -> dict[str, VisionCheck]:
    """Load checks from path, or from the bundled registry when path is empty."""

    if path:
        text = Path(path).read_text(encoding="utf-8")
    else:
        text = resources.files("homelab").joinpath("vision_checks.json").read_text(encoding="utf-8")
    document = json.loads(text)
    checks = [_parse_check(raw) for raw in document.get("checks", [])]
    registry = {check.name: check for check in checks}
    if len(registry) != len(checks):
        raise ValueError("check names must be unique")
    return registry


def decide_notification(
    policy: NotifyPolicy,
    *,
    previous_state: str | None,
    state: str,
    confidence: float,
    sent_last_day: int,
) -> tuple[bool, str]:
    """Whether one result should notify, and the reason either way."""

    if not policy.enabled:
        return False, "policy_disabled"
    if state not in policy.states:
        return False, "state_not_alerting"
    if confidence < policy.min_confidence:
        return False, "low_confidence"
    if policy.on_change_only and previous_state == state:
        return False, "unchanged"
    if sent_last_day >= policy.max_per_day:
        return False, "daily_cap"
    return True, "notify"


def due_slot(schedule: Schedule, now: datetime, last_run: datetime | None) -> datetime | None:
    """The latest scheduled slot at or before now that has not run yet.

    Slots older than one hour are skipped, so a restart does not replay a
    missed morning check in the evening.
    """

    if not schedule.enabled or not schedule.times:
        return None
    zone = ZoneInfo(schedule.timezone)
    local = now.astimezone(zone)
    slots = []
    for day in (local.date() - timedelta(days=1), local.date()):
        for slot in schedule.times:
            slots.append(datetime.combine(day, time.fromisoformat(slot), tzinfo=zone))
    past = [slot for slot in slots if slot <= local and local - slot <= timedelta(hours=1)]
    if not past:
        return None
    latest = max(past)
    if last_run is not None and last_run >= latest:
        return None
    return latest


class XaiVision:
    """Grok vision classification. The key stays in the header."""

    def __init__(
        self,
        api_key: str,
        timeout_seconds: float,
        *,
        model: str = DEFAULT_VISION_MODEL,
        url: str = DEFAULT_VISION_URL,
    ) -> None:
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.model = model
        self.url = url

    async def classify(self, jpeg: bytes, check: VisionCheck) -> dict[str, Any]:
        if not self.api_key:
            raise VisionError("vision_not_configured", "XAI_API_KEY is not configured", status=503)
        image = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        schema = {
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": list(check.labels)},
                "confidence": {"type": "number"},
                "target_visible": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["state", "confidence", "target_visible", "reason"],
            "additionalProperties": False,
        }
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You inspect one still frame from a home camera. Answer only from what is "
                        "visible in the frame. If the thing asked about is not clearly visible, "
                        f"answer {UNKNOWN} with target_visible false. confidence is 0 to 1. "
                        "reason is one short sentence."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image, "detail": "high"}},
                        {
                            "type": "text",
                            "text": f"{check.prompt}\nAnswer with one of: {', '.join(check.labels)}.",
                        },
                    ],
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "vision_check", "strict": True, "schema": schema},
            },
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            async with (
                ClientSession(timeout=ClientTimeout(total=self.timeout_seconds)) as session,
                session.post(
                    self.url, json=body, headers=headers, allow_redirects=False
                ) as response,
            ):
                payload = await response.json(content_type=None)
                if response.status != 200:
                    raise VisionError(
                        "vision_failed", f"Grok vision failed with status {response.status}"
                    )
        except (TimeoutError, ClientError, ValueError) as exc:
            raise VisionError("vision_failed", "Grok vision request failed") from exc
        return parse_answer(payload, check)


def parse_answer(payload: dict[str, Any], check: VisionCheck) -> dict[str, Any]:
    """Read a chat completion into a result. Anything off-label becomes unknown."""

    try:
        answer = json.loads(payload["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError):
        answer = {}
    state = answer.get("state") if answer.get("state") in check.labels else UNKNOWN
    try:
        confidence = min(max(float(answer.get("confidence", 0)), 0.0), 1.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return {
        "state": state,
        "confidence": round(confidence, 3),
        "target_visible": bool(answer.get("target_visible", False)),
        "reason": str(answer.get("reason", ""))[:500],
    }


_SCHEMA = """
CREATE TABLE IF NOT EXISTS vision_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_name TEXT NOT NULL,
    camera TEXT NOT NULL,
    trigger TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    state TEXT NOT NULL,
    confidence REAL NOT NULL,
    target_visible INTEGER NOT NULL,
    reason TEXT NOT NULL,
    image_ref TEXT,
    model TEXT NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0,
    notify_reason TEXT NOT NULL DEFAULT '',
    notification_id INTEGER,
    error TEXT NOT NULL DEFAULT '',
    crop_ref TEXT,
    source TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    fallback TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS vision_results_by_check ON vision_results (check_name, checked_at);
"""
_COLUMNS = (
    "id",
    "check_name",
    "camera",
    "trigger",
    "checked_at",
    "state",
    "confidence",
    "target_visible",
    "reason",
    "image_ref",
    "model",
    "notified",
    "notify_reason",
    "notification_id",
    "error",
    "crop_ref",
    "source",
    "width",
    "height",
    "fallback",
)
# Columns added after the table first shipped, in order. Each is additive and
# nullable or defaulted; _connect adds the missing ones after a backup copy.
_ADDED_COLUMNS = (
    ("crop_ref", "TEXT"),
    ("source", "TEXT NOT NULL DEFAULT ''"),
    ("width", "INTEGER"),
    ("height", "INTEGER"),
    ("fallback", "TEXT NOT NULL DEFAULT ''"),
)


class VisionLedger:
    """Append-only log of vision check results in its own SQLite file."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
                connection.executescript(_SCHEMA)
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(vision_results)")
                }
                missing = [(name, kind) for name, kind in _ADDED_COLUMNS if name not in columns]
                if missing:
                    # Pre-migration backup beside the ledger, kept until removed by hand.
                    backup = f"{self.path}.pre-{missing[0][0]}"
                    if not Path(backup).exists():
                        with closing(sqlite3.connect(backup)) as copy:
                            connection.backup(copy)
                        Path(backup).chmod(0o600)
                for name, kind in missing:
                    connection.execute(f"ALTER TABLE vision_results ADD COLUMN {name} {kind}")
            self._ready = True
        return sqlite3.connect(self.path, timeout=10)

    def record(self, row: dict[str, Any]) -> int:
        fields = [column for column in _COLUMNS if column != "id" and column in row]
        values = [row[column] for column in fields]
        placeholders = ", ".join("?" for _ in fields)
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                f"INSERT INTO vision_results ({', '.join(fields)}) VALUES ({placeholders})",
                values,
            )
            return int(cursor.lastrowid or 0)

    def mark_notified(self, result_id: int, notification_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE vision_results SET notified = 1, notification_id = ? WHERE id = ?",
                (notification_id, result_id),
            )

    def previous_state(self, check_name: str) -> str | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT state FROM vision_results WHERE check_name = ? AND error = '' "
                "AND state != ? ORDER BY id DESC LIMIT 1",
                (check_name, UNKNOWN),
            ).fetchone()
        return row[0] if row else None

    def notified_since(self, check_name: str, since: datetime) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM vision_results WHERE check_name = ? AND notified = 1 "
                "AND checked_at >= ?",
                (check_name, since.astimezone(UTC).isoformat(timespec="seconds")),
            ).fetchone()
        return int(row[0])

    def last_run(self, check_name: str, trigger: str) -> datetime | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT checked_at FROM vision_results WHERE check_name = ? AND trigger = ? "
                "ORDER BY id DESC LIMIT 1",
                (check_name, trigger),
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def recent(self, limit: int, check_name: str | None = None) -> list[dict[str, Any]]:
        query = f"SELECT {', '.join(_COLUMNS)} FROM vision_results"
        params: list[Any] = []
        if check_name:
            query += " WHERE check_name = ?"
            params.append(check_name)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with closing(self._connect()) as connection:
            rows = connection.execute(query, params).fetchall()
        results = []
        for row in rows:
            item = dict(zip(_COLUMNS, row, strict=True))
            item["target_visible"] = bool(item["target_visible"])
            item["notified"] = bool(item["notified"])
            results.append(item)
        return results
