"""Private per-bot feedback webhook registry.

The file is mounted read-only. Keys stay in memory and are never logged.
A bad reload keeps the last good copy.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

LOGGER = logging.getLogger("homelab-functions")
DEFAULT_FEEDBACK_ROUTES_PATH = "/app/config/feedback-routes.json"
FEEDBACK_ROUTES_PATH_ENV = "FEEDBACK_ROUTES_PATH"
FEEDBACK_SOURCE_BOT_REQUIRED_ENV = "FEEDBACK_SOURCE_BOT_REQUIRED"


@dataclass(frozen=True)
class FeedbackRoute:
    owner: str
    url: str = ""
    key: str = ""
    previous_key: str = ""


class FeedbackRouteRegistry:
    def __init__(self, path: str) -> None:
        self.path = path
        self._good: dict[str, FeedbackRoute] = {}

    def load(self) -> dict[str, FeedbackRoute]:
        try:
            parsed = _parse_routes(Path(self.path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            if self._good:
                LOGGER.warning("feedback routes reload failed reason=missing")
                return dict(self._good)
            return {}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            LOGGER.warning("feedback routes reload failed reason=invalid")
            return dict(self._good)
        self._good = parsed
        return dict(parsed)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("duplicate id")
        seen[key] = value
    return seen


def _parse_routes(raw: str) -> dict[str, FeedbackRoute]:
    payload = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(payload, dict):
        raise TypeError("registry must be an object")
    routes: dict[str, FeedbackRoute] = {}
    for route_id, entry in payload.items():
        if not isinstance(route_id, str) or not route_id.strip():
            raise ValueError("id must be a non-empty string")
        if not isinstance(entry, dict):
            raise TypeError("route must be an object")
        owner = entry.get("owner")
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner is required")
        url = _optional_text(entry.get("url"))
        key = _optional_text(entry.get("key"))
        previous_key = _optional_text(entry.get("previous_key"))
        if url:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError("url must be https")
            if not key:
                raise ValueError("key is required when url is set")
        routes[route_id.strip()] = FeedbackRoute(
            owner=owner.strip(), url=url, key=key, previous_key=previous_key
        )
    return routes


def _optional_text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError("field must be a string")
    return value.strip()
