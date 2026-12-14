"""Phone tags for Grafana alerts.

An alert labelled investigate=availability gets an episode tag. Keep it
identical to homelab-sre-agent availability_tag. The investigated notification
and the delayed raw alert share the tag, so the ledger sends one of them.

Every other firing Grafana alert gets a tag built from its fingerprints and
start times. The ledger stops repeating it once Joe has answered it, and a new
start time after the alert clears gives a new tag.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

ANSWERED_PREFIX = "alert-"
EPISODE_PREFIX = "avail-"


def availability_tag(fingerprint: str, starts_at: str, status: str) -> str:
    fp = re.sub(r"[^A-Za-z0-9]", "", fingerprint)[:32] or "unknown"
    starts = re.sub(r"[^0-9TZ]", "", re.sub(r"\.\d+", "", starts_at.upper()))[:20] or "unknown"
    kind = status if status in {"firing", "resolved"} else "firing"
    return f"{EPISODE_PREFIX}{fp}-{starts}-{kind}"


def grafana_alert_tag(pairs: list[tuple[str, str]]) -> str:
    digest = hashlib.sha256(
        "\n".join(f"{fp}@{starts}" for fp, starts in sorted(pairs)).encode()
    ).hexdigest()
    return f"{ANSWERED_PREFIX}{digest[:20]}-firing"


def stamp_alert_tag(payload: dict[str, Any]) -> None:
    """Set tag from a Grafana webhook payload.

    A caller that already set tag, including the investigated notification,
    keeps its own tag. A payload without a Grafana alerts list is left alone.
    """
    existing = payload.get("tag")
    if isinstance(existing, str) and existing.strip():
        return
    alerts = payload.get("alerts")
    if not isinstance(alerts, list):
        return
    status = str(payload.get("status") or "firing")
    firing: list[tuple[str, str]] = []
    for alert in alerts:
        if not isinstance(alert, dict):
            continue
        raw_labels = alert.get("labels")
        labels = raw_labels if isinstance(raw_labels, dict) else {}
        fingerprint = str(alert.get("fingerprint") or "").strip()
        starts_at = str(alert.get("startsAt") or "").strip()
        if not fingerprint or not starts_at:
            continue
        if str(labels.get("investigate") or "") == "availability":
            payload["tag"] = availability_tag(fingerprint, starts_at, status)
            return
        if str(alert.get("status") or "firing") == "firing":
            firing.append((fingerprint, starts_at))
    if status == "firing" and firing:
        payload["tag"] = grafana_alert_tag(firing)
