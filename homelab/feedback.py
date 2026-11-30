"""Shared feedback intake, notification reply button, and webhook delivery.

Joe and Jess are notified through Home Assistant companion services, which
deliver on FCM and accept at most three actions. `behavior: textInput` is the
inline reply, so the phone does not need a separate form. ntfy is not a broker
path. Browser pages use the widget, which posts to the page origin because
this service is `route_auth: api_token` and does not share Reader's Authentik
session.
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout

from .notification_actions import ACTION_SEPARATOR

LOGGER = logging.getLogger("homelab-functions")
FEEDBACK_ACTION_PREFIX = "NOTIFICATION_FEEDBACK"
APPROVE_ACTION_PREFIX = "NOTIFICATION_APPROVE"
APPROVE_TEXT = "approve"
APPROVAL_TAG_PREFIX = "hf-approval"
FEEDBACK_KINDS = ("notification", "ui", "voice")
FEEDBACK_ACTION_TYPES = ("triaged", "pr_opened", "deployed", "declined")
LINK_ACTIONS = frozenset({"pr_opened", "deployed"})
WEBHOOK_MAX_ATTEMPTS = 3
WEBHOOK_BACKOFF_SECONDS = (0.25, 0.5)
WEBHOOK_ATTEMPT_TIMEOUT_SECONDS = 5
MAX_TEXT_CHARS = 8000
MAX_REF_CHARS = 512
UPLOAD_FIELDS = ("screenshot", "file", "attachment", "image")
_TAILNET_ORIGIN = re.compile(r"^https://(?:[a-z0-9-]+\.)*home\.feocco\.com(?::\d+)?$")
_LOCAL_ORIGIN = re.compile(r"^http://(?:127\.0\.0\.1|localhost)(?::\d+)?$")
_WIDGET_PATH = Path(__file__).with_name("feedback_widget.js")


def widget_javascript() -> str:
    return _WIDGET_PATH.read_text(encoding="utf-8")


def _id_from_prefixed_action(action: str, prefix: str) -> int | None:
    head = f"{prefix}{ACTION_SEPARATOR}"
    if not action.startswith(head):
        return None
    rest = action[len(head) :]
    if not rest.isdigit():
        return None
    return int(rest)


def feedback_action(notification_id: int) -> str:
    return f"{FEEDBACK_ACTION_PREFIX}{ACTION_SEPARATOR}{notification_id}"


def approve_action(notification_id: int) -> str:
    return f"{APPROVE_ACTION_PREFIX}{ACTION_SEPARATOR}{notification_id}"


def is_feedback_action(action: str) -> bool:
    return _id_from_prefixed_action(action, FEEDBACK_ACTION_PREFIX) is not None


def is_approve_action(action: str) -> bool:
    return _id_from_prefixed_action(action, APPROVE_ACTION_PREFIX) is not None


def notification_id_from_action(action: str) -> int | None:
    for prefix in (FEEDBACK_ACTION_PREFIX, APPROVE_ACTION_PREFIX):
        parsed = _id_from_prefixed_action(action, prefix)
        if parsed is not None:
            return parsed
    return None


def default_approval_tag(notification_id: int) -> str:
    return f"{APPROVAL_TAG_PREFIX}-{notification_id}"


def device_who(recipient: str | None) -> str:
    base = (recipient or "").strip() or "unknown"
    return f"{base}/device"


def feedback_button(notification_id: int) -> dict[str, str]:
    """Return the default Reply action for one notification id."""

    return {
        "title": "Reply",
        "action": feedback_action(notification_id),
        "behavior": "textInput",
        "textInputButtonTitle": "Send",
        "textInputPlaceholder": "Feedback",
    }


def approve_button(notification_id: int) -> dict[str, str]:
    """Return the one-tap Approve action for one notification id."""

    return {
        "title": "Approve",
        "action": approve_action(notification_id),
    }


def open_button(url: str) -> dict[str, str]:
    """Return the URI action that opens the notification's linked page."""

    return {
        "title": "Open",
        "action": "URI",
        "uri": url,
    }


def apply_feedback_button(notification: dict[str, Any], notification_id: int) -> dict[str, Any]:
    if notification.get("feedback") is False:
        return notification
    buttons = list(notification.get("buttons") or [])
    if any(is_feedback_action(str(button.get("action", ""))) for button in buttons):
        return notification
    buttons.append(feedback_button(notification_id))
    updated = dict(notification)
    updated["buttons"] = buttons
    return updated


def apply_notification_actions(
    notification: dict[str, Any], notification_id: int
) -> dict[str, Any]:
    """Attach Reply, or the approval triple, once the ledger has reserved an id."""

    if not notification.get("approval"):
        return apply_feedback_button(notification, notification_id)
    updated = dict(notification)
    if not updated.get("tag"):
        updated["tag"] = default_approval_tag(notification_id)
    updated["feedback"] = True
    updated["buttons"] = [
        approve_button(notification_id),
        open_button(str(updated["url"])),
        feedback_button(notification_id),
    ]
    return updated


def caller_button_limit(feedback_enabled: bool, buttons: list[dict[str, Any]]) -> int:
    if not feedback_enabled:
        return 3
    if any(is_feedback_action(str(button.get("action", ""))) for button in buttons):
        return 3
    return 2


def origin_allowed(origin: str | None) -> bool:
    if not origin:
        return False
    return bool(_TAILNET_ORIGIN.fullmatch(origin) or _LOCAL_ORIGIN.fullmatch(origin))


def webhook_payload(record: dict[str, Any]) -> dict[str, Any]:
    kind = record["kind"]
    payload: dict[str, Any] = {
        "type": "homelab.notification_feedback.v1"
        if kind == "notification"
        else "homelab.feedback.v1",
        "kind": kind,
        "feedback_id": record["id"],
        "notification_id": record.get("notification_id"),
        "title": record.get("notification_title"),
        "body": record.get("notification_body"),
        "service": record["service"],
        "tags": list(record.get("tags") or []),
        "text": record["text"],
        "who": record.get("who"),
        "timestamp": record["created_at"],
        "source": record["source"],
        "attachment_ref": record.get("attachment_ref"),
    }
    return payload


async def post_feedback_webhook(url: str, key: str, payload: dict[str, Any], timeout: float) -> int:
    timeout_cfg = ClientTimeout(total=timeout)
    async with (
        ClientSession(timeout=timeout_cfg) as session,
        session.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        ) as response,
    ):
        await response.read()
        return response.status


async def deliver_feedback(
    *,
    url: str,
    key: str,
    record: dict[str, Any],
    poster: Any,
    sleep: Any,
    timeout: float,
) -> dict[str, Any]:
    if not url or not key:
        delivery = {
            "status": "not_configured",
            "attempts": 0,
            "backoff_seconds": 0.0,
            "last_error": "",
        }
        _log_delivery(record["id"], delivery)
        return delivery

    payload = webhook_payload(record)
    last_error = ""
    backoff_used = 0.0
    for attempt in range(1, WEBHOOK_MAX_ATTEMPTS + 1):
        status: int | None
        try:
            status = await poster(url, key, payload, timeout)
        except TimeoutError:
            status = None
            last_error = "timeout"
        except Exception:
            status = None
            last_error = "network"
        if status is not None and 200 <= status < 300:
            delivery = {
                "status": "delivered",
                "attempts": attempt,
                "backoff_seconds": backoff_used,
                "last_error": "",
            }
            _log_delivery(record["id"], delivery)
            return delivery
        if status is not None:
            last_error = f"http_{status}"
        if attempt < WEBHOOK_MAX_ATTEMPTS:
            backoff_used = WEBHOOK_BACKOFF_SECONDS[attempt - 1]
            await sleep(backoff_used)
    delivery = {
        "status": "failed",
        "attempts": WEBHOOK_MAX_ATTEMPTS,
        "backoff_seconds": backoff_used,
        "last_error": last_error,
    }
    _log_delivery(record["id"], delivery)
    return delivery


def _log_delivery(feedback_id: int, delivery: dict[str, Any]) -> None:
    status = delivery["status"]
    attempts = delivery["attempts"]
    last_error = delivery.get("last_error") or ""
    if status == "delivered" and not last_error:
        # An empty error= field is matched as an application error. A delivered
        # webhook has no failure reason, so the success line omits that token.
        LOGGER.debug(
            "feedback webhook feedback_id=%s status=%s attempts=%s",
            feedback_id,
            status,
            attempts,
        )
        return
    LOGGER.warning(
        "feedback webhook feedback_id=%s status=%s attempts=%s error=%s",
        feedback_id,
        status,
        attempts,
        last_error,
    )


def reply_idempotency_key(notification_id: int, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
    return f"notification:{notification_id}:reply:{digest}"


def notification_feedback_fields(notification: dict[str, Any], text: str) -> dict[str, Any]:
    payload = notification.get("payload") or {}
    tags: list[str] = []
    if notification.get("tag"):
        tags.append(notification["tag"])
    group = notification.get("group")
    if group and group not in tags:
        tags.append(group)
    notification_id = int(notification["id"])
    service = payload.get("notify_service") or "notification"
    return {
        "kind": "notification",
        "service": service,
        "surface": "notification",
        "page": None,
        "route": None,
        "item_id": str(notification_id),
        "notification_id": notification_id,
        "who": payload.get("recipient") or None,
        "app_version": None,
        "app_commit": None,
        "user_agent": None,
        "text": text,
        "attachment_ref": None,
        "idempotency_key": reply_idempotency_key(notification_id, text),
        "tags": tags,
        "notification_title": notification.get("title"),
        "notification_body": notification.get("message"),
    }


def validate_http_url(value: str, field: str) -> str:
    cleaned = value.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise FeedbackRejected(f"{field} must be an http(s) URL", field=field)
    if len(cleaned) > MAX_REF_CHARS:
        raise FeedbackRejected(f"{field} is too long", field=field)
    return cleaned


# Process environment. homelab-config stores the GitHub Actions secrets as
# HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_URL and
# HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_KEY. render-service-env strips the
# HOMELAB_FUNCTIONS__ service prefix before the container starts. This process
# reads the unprefixed names, the same way it reads GROK_PEBBLE_WORK_WEBHOOK_*.
FEEDBACK_WEBHOOK_URL_ENV = "GROK_FEEDBACK_WEBHOOK_URL"
FEEDBACK_WEBHOOK_KEY_ENV = "GROK_FEEDBACK_WEBHOOK_KEY"
FEEDBACK_WEBHOOK_URL_SECRET = "HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_URL"
FEEDBACK_WEBHOOK_KEY_SECRET = "HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_KEY"


class FeedbackRejected(ValueError):
    def __init__(self, message: str, *, field: str | None = None, status: int = 400) -> None:
        super().__init__(message)
        self.field = field
        self.status = status


def _optional_text(payload: dict[str, Any], field: str, *, limit: int = 300) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise FeedbackRejected(f"{field} must be a non-empty string", field=field)
    cleaned = value.strip()
    if len(cleaned) > limit:
        raise FeedbackRejected(f"{field} is too long", field=field)
    return cleaned


def _attachment_ref(payload: dict[str, Any]) -> str | None:
    for field in UPLOAD_FIELDS:
        if field in payload:
            raise FeedbackRejected(f"{field} uploads are not accepted", field=field)
    value = payload.get("attachment_ref")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise FeedbackRejected("attachment_ref must be a non-empty string", field="attachment_ref")
    cleaned = value.strip()
    if cleaned.lower().startswith("data:"):
        raise FeedbackRejected(
            "attachment_ref must be a reference, not file bytes", field="attachment_ref"
        )
    if len(cleaned) > MAX_REF_CHARS:
        raise FeedbackRejected("attachment_ref is too long", field="attachment_ref")
    return cleaned


def feedback_fields_from_payload(payload: Any, *, user_agent: str | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise FeedbackRejected("Request body must be a JSON object")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise FeedbackRejected("text is required", field="text")
    text = text.strip()
    if len(text) > MAX_TEXT_CHARS:
        raise FeedbackRejected("text is too long", field="text")
    kind = payload.get("kind")
    if kind not in FEEDBACK_KINDS:
        raise FeedbackRejected("kind must be notification, ui, or voice", field="kind")
    service = _optional_text(payload, "service", limit=120)
    if service is None:
        raise FeedbackRejected("service is required", field="service")
    notification_id = payload.get("notification_id")
    if notification_id is not None and not isinstance(notification_id, int):
        raise FeedbackRejected("notification_id must be an integer", field="notification_id")
    if kind == "notification" and notification_id is None:
        raise FeedbackRejected(
            "notification_id is required when kind is notification", field="notification_id"
        )
    if kind != "notification" and notification_id is not None:
        raise FeedbackRejected(
            "notification_id is only valid when kind is notification", field="notification_id"
        )
    item_id = _optional_text(payload, "item_id", limit=200)
    if kind == "notification" and item_id is None:
        item_id = str(notification_id)
    header_agent = (
        user_agent.strip()[:300] if isinstance(user_agent, str) and user_agent.strip() else None
    )
    return {
        "kind": kind,
        "service": service,
        "surface": _optional_text(payload, "surface"),
        "page": _optional_text(payload, "page", limit=2000),
        "route": _optional_text(payload, "route", limit=2000),
        "item_id": item_id,
        "notification_id": notification_id,
        "who": None,
        "app_version": _optional_text(payload, "app_version", limit=80),
        "app_commit": _optional_text(payload, "app_commit", limit=80),
        "user_agent": _optional_text(payload, "user_agent", limit=300) or header_agent,
        "text": text,
        "attachment_ref": _attachment_ref(payload),
        "idempotency_key": _optional_text(payload, "idempotency_key", limit=200),
        "tags": [],
        "notification_title": None,
        "notification_body": None,
    }


def feedback_action_from_payload(payload: Any) -> dict[str, str | None]:
    if not isinstance(payload, dict):
        raise FeedbackRejected("Request body must be a JSON object")
    action = payload.get("action")
    if action not in FEEDBACK_ACTION_TYPES:
        raise FeedbackRejected(
            "action must be triaged, pr_opened, deployed, or declined",
            field="action",
        )
    url = payload.get("url")
    note = _optional_text(payload, "note", limit=1000)
    if action in LINK_ACTIONS:
        if not isinstance(url, str) or not url.strip():
            raise FeedbackRejected(f"{action} requires url", field="url")
        url = validate_http_url(url, "url")
    elif url is not None:
        if not isinstance(url, str) or not url.strip():
            raise FeedbackRejected("url must be a non-empty string", field="url")
        url = validate_http_url(url, "url")
    return {"action": action, "url": url, "note": note}


def attempt_timeout(request_timeout_seconds: float) -> float:
    return min(request_timeout_seconds, WEBHOOK_ATTEMPT_TIMEOUT_SECONDS)
