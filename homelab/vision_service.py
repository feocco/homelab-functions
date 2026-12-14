"""Camera snapshots and vision checks as one service the HTTP routes call."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from .camera import (
    CameraError,
    Snapshot,
    SnapshotSettings,
    SnapshotStore,
    capture_snapshot,
    crop_and_upscale,
)
from .snapshot_sources import CHAIN_BUDGET_SECONDS, SnapshotSource, capture_chain
from .vision import (
    UNKNOWN,
    VisionCheck,
    VisionError,
    VisionLedger,
    decide_notification,
    due_slot,
)

LOGGER = logging.getLogger(__name__)
Capture = Callable[[str, str, str, SnapshotSettings], Awaitable[Snapshot]]
Notify = Callable[[VisionCheck, dict[str, Any]], Awaitable[int]]


class Classifier(Protocol):
    model: str

    async def classify(self, jpeg: bytes, check: VisionCheck) -> dict[str, Any]: ...


class RateCap:
    """Sliding-window cap on API-triggered vision calls, so a caller cannot run up xAI usage."""

    def __init__(self, limit: int, window_seconds: float = 3600) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.calls: list[float] = []

    def take(self, now: float) -> bool:
        self.calls = [t for t in self.calls if now - t < self.window_seconds]
        if len(self.calls) >= self.limit:
            return False
        self.calls.append(now)
        return True


class VisionService:
    def __init__(
        self,
        *,
        ha_url: str,
        ha_token: str,
        store: SnapshotStore,
        ledger: VisionLedger,
        registry: dict[str, VisionCheck],
        vision: Classifier,
        notify: Notify,
        capture: Capture = capture_snapshot,
        settings: SnapshotSettings | None = None,
        max_sessions: int = 2,
        api_calls_per_hour: int = 30,
        sources: Sequence[SnapshotSource] | None = None,
        chain_seconds: float = CHAIN_BUDGET_SECONDS,
    ) -> None:
        self.ha_url = ha_url
        self.ha_token = ha_token
        self.store = store
        self.ledger = ledger
        self.registry = registry
        self.vision = vision
        self.notify = notify
        self.capture = capture
        self.settings = settings or SnapshotSettings()
        self.sessions = asyncio.Semaphore(max_sessions)
        self.api_cap = RateCap(api_calls_per_hour)
        # Ordered snapshot sources (snapshot_sources.py). None keeps the single
        # quick Home Assistant capture.
        self.sources = list(sources) if sources is not None else None
        self.chain_seconds = chain_seconds

    async def snapshot(self, camera: str) -> Snapshot:
        async with self.sessions:
            if self.sources is not None:
                snapshot = await capture_chain(
                    self.sources, camera, budget_seconds=self.chain_seconds
                )
            else:
                snapshot = await self.capture(self.ha_url, self.ha_token, camera, self.settings)
        self.store.save(snapshot)
        return snapshot

    def check(self, name: str) -> VisionCheck:
        check = self.registry.get(name)
        if check is None:
            raise VisionError("unknown_check", f"No vision check named {name!r}", status=404)
        return check

    async def run_check(
        self, name: str, *, image_ref: str | None = None, trigger: str = "api"
    ) -> dict[str, Any]:
        check = self.check(name)
        if trigger == "api" and not self.api_cap.take(time.monotonic()):
            raise VisionError(
                "vision_rate_limited",
                f"At most {self.api_cap.limit} API vision checks per hour",
                status=429,
            )
        base: dict[str, Any] = {
            "check_name": check.name,
            "camera": check.camera,
            "trigger": trigger,
            "model": self.vision.model,
        }
        try:
            if image_ref:
                jpeg, metadata = self.store.load(image_ref)
                base["camera"] = metadata.get("camera", check.camera)
            else:
                snapshot = await self.snapshot(check.camera)
                jpeg, image_ref = snapshot.jpeg, snapshot.image_ref
                metadata = snapshot.metadata()
            base["source"] = metadata.get("source", "")
            base["width"] = metadata.get("width")
            base["height"] = metadata.get("height")
            base["fallback"] = metadata.get("fallback", "")
            crop_ref = None
            model_jpeg = jpeg
            if check.crop is not None:
                model_jpeg = await asyncio.to_thread(crop_and_upscale, jpeg, check.crop)
                crop_ref = self.store.save_crop(image_ref, model_jpeg)
            answer = await self.vision.classify(model_jpeg, check)
        except (CameraError, VisionError) as exc:
            self.ledger.record(
                {
                    **base,
                    "checked_at": _now(),
                    "state": UNKNOWN,
                    "confidence": 0.0,
                    "target_visible": 0,
                    "reason": "",
                    "image_ref": image_ref,
                    "error": exc.code,
                }
            )
            raise
        checked_at = datetime.now(UTC)
        notify, notify_reason = decide_notification(
            check.notify,
            previous_state=self.ledger.previous_state(check.name),
            state=answer["state"],
            confidence=answer["confidence"],
            sent_last_day=self.ledger.notified_since(check.name, checked_at - timedelta(days=1)),
        )
        result = {
            "check": check.name,
            "camera": base["camera"],
            **answer,
            "image_ref": image_ref,
            "crop_ref": crop_ref,
            "source": base.get("source", ""),
            "width": base.get("width"),
            "height": base.get("height"),
            "fallback": base.get("fallback", ""),
            "checked_at": checked_at.isoformat(timespec="seconds"),
            "model": self.vision.model,
            "trigger": trigger,
            "notified": False,
            "notify_reason": notify_reason,
        }
        result_id = self.ledger.record(
            {
                **base,
                "checked_at": result["checked_at"],
                "state": answer["state"],
                "confidence": answer["confidence"],
                "target_visible": int(answer["target_visible"]),
                "reason": answer["reason"],
                "image_ref": image_ref,
                "crop_ref": crop_ref,
                "notify_reason": notify_reason,
            }
        )
        result["result_id"] = result_id
        if notify:
            notification_id = await self.notify(check, result)
            self.ledger.mark_notified(result_id, notification_id)
            result["notified"] = True
            result["notification_id"] = notification_id
        return result

    async def run_due(self, now: datetime) -> list[dict[str, Any]]:
        """Run every scheduled check whose slot is due. Disabled schedules never run."""

        results = []
        for check in self.registry.values():
            if not check.schedule.enabled:
                continue
            if due_slot(check.schedule, now, self.ledger.last_run(check.name, "schedule")) is None:
                continue
            try:
                results.append(await self.run_check(check.name, trigger="schedule"))
            except (CameraError, VisionError) as exc:
                LOGGER.warning("Scheduled vision check %s failed code=%s", check.name, exc.code)
        return results

    def describe(self, limit: int) -> dict[str, Any]:
        return {
            "checks": [check.describe() for check in self.registry.values()],
            "results": self.ledger.recent(limit),
        }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
