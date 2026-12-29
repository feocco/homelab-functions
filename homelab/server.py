from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import pathlib
import re
from functools import wraps
from dataclasses import dataclass, field as dataclass_field
from http import HTTPStatus
from datetime import UTC, datetime
from typing import Any
from aiohttp import web

from .availability_tag import stamp_alert_tag
from .camera import CameraError, SnapshotStore, validate_camera
from .access import (
    ACCESS_VECTOR,
    ERROR_RESPONSE_SCHEMA,
    HTTP_ONLY_OPERATIONS,
    IDP_GATED_ENDPOINTS,
    PUBLIC_ENDPOINTS,
    AccessOperation,
    AccessParameter,
    to_jsonable,
)
from .action_recorder import NotificationActionRecorder
from .catchup import (
    LISTEN_PATH_PREFIX,
    CatchupError,
    CatchupStore,
    XaiSpeech,
    assert_no_secrets,
    spoken_script,
)
from .credits import (
    CreditInputError,
    CreditPush,
    credit_status_document,
    format_timestamp,
    merge_affected_apps,
    parse_credit_report,
    reduce_credit_state,
    reduction_payload,
)
from .docs_page import DOCS_HEADERS, render_llms_txt, service_docs_html
from .feedback import (
    APPROVE_TEXT,
    FEEDBACK_WEBHOOK_KEY_ENV,
    FEEDBACK_WEBHOOK_URL_ENV,
    FeedbackRejected,
    apply_notification_actions,
    attempt_timeout,
    caller_button_limit,
    deliver_feedback,
    device_who,
    feedback_action_from_payload,
    feedback_fields_from_payload,
    is_approve_action,
    is_feedback_action,
    notification_feedback_fields,
    notification_id_from_action,
    open_button,
    origin_allowed,
    post_feedback_webhook,
    widget_javascript,
)
from .feedback_ledger import FeedbackLedger
from .feedback_routes import (
    DEFAULT_FEEDBACK_ROUTES_PATH,
    FEEDBACK_ROUTES_PATH_ENV,
    FEEDBACK_SOURCE_BOT_REQUIRED_ENV,
    FeedbackRouteRegistry,
)
from .github_pr_review import (
    ALLOWLIST_ENV,
    APP_ID_ENV,
    PRIVATE_KEY_ENV,
    GitHubAPIError,
    GitHubAppReviewer,
    PullRequestReviewPoster,
    ReviewRejected,
    normalize_private_key,
    validate_pr_review_payload,
)
from .hue_signal import (
    APP_KEY_ENV,
    BRIDGE_HOST_ENV,
    GROUP_DEFAULT_ENV,
    GROUP_NO_OFFICE_ENV,
    HouseSignalRejected,
    HouseSignaler,
    HueBridgeError,
    HueHttp,
    parse_house_signal_payload,
)
from .home_assistant import (
    HomeAssistantConfig,
    HomeAssistantError,
    HomeAssistantWebSocketClient,
    failure_log_detail,
    failure_reason,
)
from .notification_ledger import NotificationLedger
from .pebble_archive import PebbleAudioArchive
from .vision import DEFAULT_VISION_MODEL, VisionCheck, VisionError, VisionLedger, XaiVision, load_registry
from .vision_service import VisionService
from .pebble import (
    DEFAULT_RING_ID,
    DEFAULT_STT_MODEL,
    MAX_PEBBLE_BODY_BYTES,
    PebbleLedger,
    PebbleRequestError,
    PebbleSettings,
    install_secret_redaction,
    prepare_pebble_storage,
    relay_event,
)


LOGGER = logging.getLogger("homelab-functions")
MAX_BUTTONS = 3
ACTION_RE = re.compile(r"[^A-Za-z0-9_]+")
ACTION_FIELDS = (
    "action",
    "title",
    "uri",
    "behavior",
    "textInputButtonTitle",
    "textInputPlaceholder",
)


class ConfigError(RuntimeError):
    pass


class ValidationError(ValueError):
    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class CatalogError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    ha_url: str
    ha_long_lived_token: str
    ha_notify_joe_service: str
    ha_notify_jess_service: str
    homelab_functions_token: str
    service_host: str = "0.0.0.0"
    service_port: int = 8091
    request_timeout_seconds: float = 10
    log_level: str = "INFO"
    notification_ledger_path: str = "/app/data/notifications.sqlite3"
    notification_action_recorder_enabled: bool = True
    homelab_catalog_path: str = "/app/config/service-catalog.json"
    homelab_smoke_signal_targets_path: str = "/app/config/smoke-signal-targets.json"
    pebble_ring_token: str = ""
    pebble_ring_id: str = DEFAULT_RING_ID
    pebble_ring_tokens: str = ""
    grok_pebble_webhook_url: str = ""
    grok_pebble_webhook_key: str = ""
    grok_pebble_work_webhook_url: str = ""
    grok_pebble_work_webhook_key: str = ""
    grok_feedback_webhook_url: str = ""
    grok_feedback_webhook_key: str = ""
    xai_api_key: str = ""
    xai_stt_model: str = DEFAULT_STT_MODEL
    pebble_ledger_path: str = "/app/data/pebble-events.sqlite3"
    pebble_audio_dir: str = "/app/data/pebble-audio"
    second_eye_app_id: str = ""
    second_eye_app_private_key: str = ""
    second_eye_repo_allowlist: str = ""
    catchup_public_base_url: str = "https://homelab-functions.home.feocco.com"
    catchup_voice_id: str = "eve"
    proxy_secret: str = ""
    vision_checks_path: str = ""
    vision_ledger_path: str = "/app/data/vision.sqlite3"
    camera_snapshot_dir: str = "/app/data/camera"
    camera_retention_days: int = 30
    vision_api_calls_per_hour: int = 30
    vision_model: str = DEFAULT_VISION_MODEL
    credit_affected_apps: dict[str, tuple[str, ...]] = dataclass_field(
        default_factory=lambda: merge_affected_apps(None)
    )
    feedback_routes_path: str = DEFAULT_FEEDBACK_ROUTES_PATH
    feedback_source_bot_required: bool = False
    hue_bridge_host: str = ""
    hue_app_key: str = ""
    hue_signal_group_default: str = ""
    hue_signal_group_no_office: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        required = {
            "HA_URL": os.environ.get("HA_URL"),
            "HA_LONG_LIVED_TOKEN": os.environ.get("HA_LONG_LIVED_TOKEN"),
            "HA_NOTIFY_JOE_SERVICE": os.environ.get("HA_NOTIFY_JOE_SERVICE"),
            "HA_NOTIFY_JESS_SERVICE": os.environ.get("HA_NOTIFY_JESS_SERVICE"),
            "HOMELAB_FUNCTIONS_TOKEN": os.environ.get("HOMELAB_FUNCTIONS_TOKEN"),
        }
        missing = [key for key, value in required.items() if not value]
        if missing:
            raise ConfigError(f"Missing required environment variables: {', '.join(missing)}")

        return cls(
            ha_url=required["HA_URL"] or "",
            ha_long_lived_token=required["HA_LONG_LIVED_TOKEN"] or "",
            ha_notify_joe_service=required["HA_NOTIFY_JOE_SERVICE"] or "",
            ha_notify_jess_service=required["HA_NOTIFY_JESS_SERVICE"] or "",
            homelab_functions_token=required["HOMELAB_FUNCTIONS_TOKEN"] or "",
            service_host=os.environ.get("SERVICE_HOST", "0.0.0.0"),
            service_port=int(os.environ.get("SERVICE_PORT", "8091")),
            request_timeout_seconds=float(os.environ.get("REQUEST_TIMEOUT_SECONDS", "10")),
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
            notification_ledger_path=os.environ.get(
                "NOTIFICATION_LEDGER_PATH",
                "/app/data/notifications.sqlite3",
            ),
            notification_action_recorder_enabled=env_bool(
                "NOTIFICATION_ACTION_RECORDER_ENABLED",
                default=True,
            ),
            homelab_catalog_path=os.environ.get(
                "HOMELAB_CATALOG_PATH",
                "/app/config/service-catalog.json",
            ),
            homelab_smoke_signal_targets_path=os.environ.get(
                "HOMELAB_SMOKE_SIGNAL_TARGETS_PATH",
                "/app/config/smoke-signal-targets.json",
            ),
            pebble_ring_token=os.environ.get("PEBBLE_RING_TOKEN", ""),
            pebble_ring_id=os.environ.get("PEBBLE_RING_ID", "").strip() or DEFAULT_RING_ID,
            pebble_ring_tokens=os.environ.get("PEBBLE_RING_TOKENS", ""),
            grok_pebble_webhook_url=os.environ.get("GROK_PEBBLE_WEBHOOK_URL", "").strip(),
            grok_pebble_webhook_key=os.environ.get("GROK_PEBBLE_WEBHOOK_KEY", ""),
            grok_pebble_work_webhook_url=os.environ.get("GROK_PEBBLE_WORK_WEBHOOK_URL", "").strip(),
            grok_pebble_work_webhook_key=os.environ.get("GROK_PEBBLE_WORK_WEBHOOK_KEY", "").strip(),
            grok_feedback_webhook_url=os.environ.get(FEEDBACK_WEBHOOK_URL_ENV, "").strip(),
            grok_feedback_webhook_key=os.environ.get(FEEDBACK_WEBHOOK_KEY_ENV, "").strip(),
            xai_api_key=os.environ.get("XAI_API_KEY", ""),
            xai_stt_model=os.environ.get("XAI_STT_MODEL") or DEFAULT_STT_MODEL,
            pebble_ledger_path=os.environ.get(
                "PEBBLE_LEDGER_PATH",
                "/app/data/pebble-events.sqlite3",
            ),
            pebble_audio_dir=os.environ.get("PEBBLE_AUDIO_DIR", "/app/data/pebble-audio"),
            second_eye_app_id=os.environ.get(APP_ID_ENV, "").strip(),
            second_eye_app_private_key=normalize_private_key(os.environ.get(PRIVATE_KEY_ENV, "")),
            second_eye_repo_allowlist=os.environ.get(ALLOWLIST_ENV, "").strip(),
            catchup_public_base_url=os.environ.get(
                "CATCHUP_PUBLIC_BASE_URL", "https://homelab-functions.home.feocco.com"
            ).rstrip("/"),
            catchup_voice_id=os.environ.get("CATCHUP_VOICE_ID", "eve").strip() or "eve",
            proxy_secret=os.environ.get("HOMELAB_FUNCTIONS_PROXY_SECRET", "").strip(),
            credit_affected_apps=_credit_affected_apps(os.environ.get("CREDIT_AFFECTED_APPS")),
            vision_checks_path=os.environ.get("VISION_CHECKS_PATH", "").strip(),
            vision_ledger_path=os.environ.get("VISION_LEDGER_PATH", "/app/data/vision.sqlite3"),
            camera_snapshot_dir=os.environ.get("CAMERA_SNAPSHOT_DIR", "/app/data/camera"),
            camera_retention_days=int(os.environ.get("CAMERA_RETENTION_DAYS", "30")),
            vision_api_calls_per_hour=int(os.environ.get("VISION_API_CALLS_PER_HOUR", "30")),
            vision_model=os.environ.get("VISION_MODEL", "").strip() or DEFAULT_VISION_MODEL,
            feedback_routes_path=os.environ.get(
                FEEDBACK_ROUTES_PATH_ENV, DEFAULT_FEEDBACK_ROUTES_PATH
            ).strip()
            or DEFAULT_FEEDBACK_ROUTES_PATH,
            feedback_source_bot_required=env_bool(
                FEEDBACK_SOURCE_BOT_REQUIRED_ENV, default=False
            ),
            hue_bridge_host=os.environ.get(BRIDGE_HOST_ENV, "").strip(),
            hue_app_key=os.environ.get(APP_KEY_ENV, "").strip(),
            hue_signal_group_default=os.environ.get(GROUP_DEFAULT_ENV, "").strip(),
            hue_signal_group_no_office=os.environ.get(GROUP_NO_OFFICE_ENV, "").strip(),
        )


def home_assistant_config(config: Config) -> HomeAssistantConfig:
    """Map broker config onto the one Home Assistant WebSocket client."""

    return HomeAssistantConfig(
        ha_url=config.ha_url,
        ha_long_lived_token=config.ha_long_lived_token,
        request_timeout_seconds=config.request_timeout_seconds,
    )


class HomeAssistantClient:
    """Send one Home Assistant notify call through HomeAssistantWebSocketClient."""

    def __init__(self, config: Config) -> None:
        self.config = config

    async def send_notification(self, service_data: dict[str, Any], *, notify_service: str) -> str | None:
        domain, service = split_ha_notify_service(notify_service)
        result = await self.call_service(domain, service, service_data)
        context = result.get("context") if isinstance(result, dict) else None
        context_id = context.get("id") if isinstance(context, dict) else None
        return context_id if isinstance(context_id, str) else None

    async def call_service(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any],
    ) -> dict[str, Any]:
        async with HomeAssistantWebSocketClient(home_assistant_config(self.config)) as client:
            return await client.call_service(domain, service, service_data)


def load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return

    with open(path, encoding="utf-8") as env_file:
        for raw_line in env_file:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def env_bool(name: str, *, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def split_ha_notify_service(value: str) -> tuple[str, str]:
    parts = value.split(".", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValidationError("HA notify service must look like notify.mobile_app_phone")
    return parts[0], parts[1]


def validate_notification_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object")

    title = required_string(payload, "title")
    message = required_string(payload, "message")
    validated: dict[str, Any] = {
        "title": title,
        "message": message,
    }

    for field in ("tag", "group", "url"):
        value = payload.get(field)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValidationError(f"{field} must be a non-empty string", field=field)
            validated[field] = value.strip()

    source_bot = payload.get("source_bot")
    if source_bot is not None:
        if not isinstance(source_bot, str):
            raise ValidationError("source_bot must be a string", field="source_bot")
        cleaned = source_bot.strip()
        if cleaned:
            validated["source_bot"] = cleaned

    approval = payload.get("approval", False)
    if not isinstance(approval, bool):
        raise ValidationError("approval must be a boolean", field="approval")
    validated["approval"] = approval

    record_only = payload.get("record_only", False)
    if not isinstance(record_only, bool):
        raise ValidationError("record_only must be a boolean", field="record_only")
    validated["record_only"] = record_only

    explicit_feedback = "feedback" in payload
    feedback = payload.get("feedback", True)
    if not isinstance(feedback, bool):
        raise ValidationError("feedback must be a boolean", field="feedback")

    buttons = payload.get("buttons")
    normalized_buttons: list[dict[str, str]] = []
    if buttons is not None:
        normalized_buttons = validate_buttons(buttons)
        validated["buttons"] = normalized_buttons
    if approval:
        if "url" not in validated:
            raise ValidationError("approval requires url", field="url")
        if normalized_buttons:
            raise ValidationError(
                "approval uses all 3 Home Assistant action slots "
                "(Approve, Open, Feedback); do not pass buttons",
                field="buttons",
            )
        if explicit_feedback and not feedback:
            raise ValidationError(
                "approval keeps the Feedback action; do not set feedback to false",
                field="feedback",
            )
        feedback = True
    elif not explicit_feedback and len(normalized_buttons) > caller_button_limit(True, normalized_buttons):
        feedback = False
    validated["feedback"] = feedback
    limit = caller_button_limit(feedback, normalized_buttons)
    if len(normalized_buttons) > limit:
        if feedback:
            raise ValidationError(
                "feedback uses one of the 3 Home Assistant action slots; "
                "pass at most 2 buttons or set feedback to false",
                field="buttons",
            )
        raise ValidationError(f"buttons must contain at most {MAX_BUTTONS} items", field="buttons")

    return validated


def required_string(payload: dict[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} is required", field=field)
    return value.strip()


def validate_buttons(buttons: Any) -> list[dict[str, str]]:
    if not isinstance(buttons, list):
        raise ValidationError("buttons must be an array", field="buttons")
    if len(buttons) > MAX_BUTTONS:
        raise ValidationError(f"buttons must contain at most {MAX_BUTTONS} items", field="buttons")

    validated: list[dict[str, str]] = []
    for index, button in enumerate(buttons):
        if not isinstance(button, dict):
            raise ValidationError(f"buttons[{index}] must be an object", field="buttons")

        title = button.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValidationError(f"buttons[{index}].title is required", field="buttons")

        normalized = {"title": title.strip()}
        action = button.get("action")
        if action is not None:
            if not isinstance(action, str) or not action.strip():
                raise ValidationError(f"buttons[{index}].action must be a non-empty string", field="buttons")
            normalized["action"] = action.strip()
        else:
            normalized["action"] = default_action(title)

        uri = button.get("uri")
        if uri is not None:
            if not isinstance(uri, str) or not uri.strip():
                raise ValidationError(f"buttons[{index}].uri must be a non-empty string", field="buttons")
            normalized["uri"] = uri.strip()

        for field in ("behavior", "textInputButtonTitle", "textInputPlaceholder"):
            value = button.get(field)
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise ValidationError(f"buttons[{index}].{field} must be a non-empty string", field="buttons")
                normalized[field] = value.strip()

        validated.append(normalized)

    return validated


def default_action(title: str) -> str:
    slug = ACTION_RE.sub("_", title.strip().upper()).strip("_")
    return f"NOTIFY_JOE_{slug or 'ACTION'}"


IMMEDIATE_DELIVERY_TTL = 0
IMMEDIATE_DELIVERY_PRIORITY = "high"


def build_service_data(notification: dict[str, Any]) -> dict[str, Any]:
    service_data: dict[str, Any] = {
        "title": notification["title"],
        "message": notification["message"],
    }
    # Android Companion delivers via FCM. Default (normal) priority can be
    # deferred under Doze — e.g. no buzz until the screen turns on / unlock.
    # ttl=0 + priority=high forces immediate wake/delivery for every notify.
    # Docs: https://companion.home-assistant.io/docs/notifications/critical-notifications/
    data: dict[str, Any] = {
        "ttl": IMMEDIATE_DELIVERY_TTL,
        "priority": IMMEDIATE_DELIVERY_PRIORITY,
    }

    for field in ("tag", "group"):
        value = notification.get(field)
        if value:
            data[field] = value

    url = notification.get("url")
    if url:
        data["url"] = url
        data["clickAction"] = url

    if notification.get("approval"):
        # sticky keeps Approve available after a body or Open tap.
        data["sticky"] = True

    buttons = notification.get("buttons")
    if buttons:
        data["actions"] = [
            {key: value for key, value in button.items() if key in ACTION_FIELDS}
            for button in buttons
        ]

    service_data["data"] = data
    return service_data


def _error_content(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {
            "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}
        },
    }


def _openapi_parameter(parameter: AccessParameter) -> dict[str, Any]:
    documented: dict[str, Any] = {
        "name": parameter.name,
        "in": parameter.location,
    }
    if parameter.required:
        documented["required"] = True
    documented["schema"] = parameter.schema_with_default()
    return documented


def _component_schemas() -> dict[str, Any]:
    schemas: dict[str, Any] = {"ErrorResponse": to_jsonable(ERROR_RESPONSE_SCHEMA)}
    schemas.update(ACCESS_VECTOR.component_schemas())
    return schemas


def _openapi_responses(operation: AccessOperation) -> dict[str, Any]:
    responses: dict[str, Any] = {"200": {"description": operation.summary}}
    for error in operation.errors:
        responses[error.status] = _error_content(error.description)
    return responses


def _openapi_operation(operation: AccessOperation) -> dict[str, Any]:
    located = [parameter for parameter in operation.parameters if parameter.location != "body"]
    documented: dict[str, Any] = {
        "operationId": operation.operation_id,
        "summary": operation.summary,
        "description": operation.description,
        "tags": [operation.domain],
        "security": [{"bearerAuth": []}],
    }
    if located:
        documented["parameters"] = [_openapi_parameter(parameter) for parameter in located]
    if operation.body_parameters():
        if operation.body_component:
            schema: dict[str, Any] = {"$ref": f"#/components/schemas/{operation.body_component}"}
        else:
            schema = operation.body_object_schema()
        documented["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": schema}},
        }
    documented["responses"] = _openapi_responses(operation)
    return documented


def service_openapi() -> dict[str, Any]:
    document: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {
            "title": "homelab-functions",
            "version": "0.1.0",
            "description": "Notification and homelab API service for stable reusable actions.",
        },
        "tags": [
            {"name": domain}
            for domain in (*ACCESS_VECTOR.domains(), *(op.domain for op in HTTP_ONLY_OPERATIONS))
        ],
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Use HOMELAB_FUNCTIONS_TOKEN. Browser docs intentionally do not store tokens.",
                },
                "pebbleRingAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": (
                        "Use PEBBLE_RING_TOKEN. This token is not HOMELAB_FUNCTIONS_TOKEN "
                        "and does not authorize any other route."
                    ),
                },
            },
            "schemas": _component_schemas(),
        },
        "paths": {
            "/health": {
                "get": {
                    "summary": "Report service health",
                    "responses": {
                        "200": {
                            "description": "Service health payload",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        }
                    },
                }
            },
            "/v1/feedback/widget.js": {
                "get": {
                    "summary": "Feedback widget script",
                    "description": (
                        "Public script. It contains no broker token. "
                        "Load it with a data-service attribute, and optional "
                        "data-surface, data-item-id, and data-app-commit attributes. "
                        "The widget posts to the page origin, so the embedding app "
                        "must proxy POST /v1/feedback and add "
                        "Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN on the server."
                    ),
                    "responses": {"200": {"description": "JavaScript feedback widget"}},
                }
            },
        },
    }
    for operation in ACCESS_VECTOR:
        path_item = document["paths"].setdefault(operation.path, {})
        path_item[operation.method.lower()] = _openapi_operation(operation)
    for operation in HTTP_ONLY_OPERATIONS:
        path_item = document["paths"].setdefault(operation.path, {})
        path_item[operation.method.lower()] = operation.openapi_operation()
    return document


CONFIG_KEY = web.AppKey("config", Config)
HA_CLIENT_KEY = web.AppKey("ha_client", HomeAssistantClient)
LEDGER_KEY = web.AppKey("notification_ledger", NotificationLedger)
FEEDBACK_LEDGER_KEY = web.AppKey("feedback_ledger", FeedbackLedger)
FEEDBACK_ROUTES_KEY = web.AppKey("feedback_routes", FeedbackRouteRegistry)
FEEDBACK_POSTER_KEY = web.AppKey("feedback_poster", object)
FEEDBACK_SLEEP_KEY = web.AppKey("feedback_sleep", object)
ACTION_RECORDER_KEY = web.AppKey("notification_action_recorder", NotificationActionRecorder)
ACTION_RECORDER_TASK_KEY = web.AppKey("notification_action_recorder_task", asyncio.Task[None])
PEBBLE_STATE_KEY = web.AppKey("pebble_state", dict)
CREDIT_LOCKS_KEY = web.AppKey("credit_locks", dict)
PEBBLE_FORWARDER_KEY = web.AppKey("pebble_forwarder", object)
PEBBLE_TRANSCRIBER_KEY = web.AppKey("pebble_transcriber", object)
GITHUB_REVIEWER_KEY = web.AppKey("github_reviewer", PullRequestReviewPoster)
HOUSE_SIGNALER_KEY = web.AppKey("house_signaler", HouseSignaler)


def _bearer_protected(handler):
    @wraps(handler)
    async def protected(request: web.Request) -> web.Response:
        config = request.app[CONFIG_KEY]
        if not authorized(request, config.homelab_functions_token):
            return error_response(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                "Invalid or missing bearer token",
            )
        return await handler(request)

    return protected


def _is_feedback_api(path: str) -> bool:
    if path == "/v1/feedback/widget.js":
        return False
    return path == "/v1/feedback" or path.startswith("/v1/feedback/")


def _apply_feedback_cors(request: web.Request, response: web.StreamResponse) -> web.StreamResponse:
    origin = request.headers.get("Origin")
    if origin_allowed(origin):
        response.headers["Access-Control-Allow-Origin"] = origin or ""
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, Idempotency-Key"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@web.middleware
async def feedback_cors_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    if request.method == "OPTIONS" and _is_feedback_api(request.path):
        if not origin_allowed(request.headers.get("Origin")):
            return web.Response(status=403, text="origin not allowed")
        return _apply_feedback_cors(request, web.Response(status=204))
    response = await handler(request)
    if _is_feedback_api(request.path):
        return _apply_feedback_cors(request, response)
    return response


def _register_public_routes(app: web.Application) -> None:
    handlers = {
        "/health": health,
        "/docs": docs,
        "/openapi.json": openapi,
        "/llms.txt": llms_txt,
        "/v1/feedback/widget.js": feedback_widget,
    }
    declared = {endpoint.path for endpoint in PUBLIC_ENDPOINTS}
    if set(handlers) != declared:
        raise RuntimeError("Public handlers do not match PUBLIC_ENDPOINTS")
    for endpoint in PUBLIC_ENDPOINTS:
        app.router.add_route(endpoint.method, endpoint.path, handlers[endpoint.path])


def _register_protected_routes(app: web.Application) -> None:
    handlers = {
        "notify_joe": notify_joe,
        "notify_jess": notify_jess,
        "list_notifications": list_notifications,
        "record_notification_action": record_notification_action,
        "submit_feedback": submit_feedback,
        "list_feedback": list_feedback,
        "get_feedback": get_feedback,
        "record_feedback_action": record_feedback_action,
        "get_service_catalog": catalog_services,
        "get_smoke_signal_targets": smoke_signal_targets,
        "record_workflow_report": record_workflow_report,
        "list_workflow_reports": list_workflow_reports,
        "get_workflow_report": get_workflow_report,
        "post_pr_review": post_pr_review,
        "post_status_update": post_status_update,
        "send_catchup": send_catchup,
        "report_credit": report_credit,
        "get_credit_status": get_credit_status,
        "get_camera_snapshot": get_camera_snapshot,
        "get_camera_image": get_camera_image,
        "run_vision_check": run_vision_check,
        "list_vision_checks": list_vision_checks,
        "house_signal": house_signal,
    }
    declared = {operation.operation_id for operation in ACCESS_VECTOR}
    registered = set(handlers)
    if registered != declared:
        missing = ", ".join(sorted(declared - registered))
        extra = ", ".join(sorted(registered - declared))
        raise RuntimeError(
            f"Protected handlers do not match AccessVector. missing=[{missing}] extra=[{extra}]"
        )
    for operation in ACCESS_VECTOR:
        handler = _bearer_protected(handlers[operation.operation_id])
        if operation.method == "GET":
            app.router.add_get(operation.path, handler)
        elif operation.method == "POST":
            app.router.add_post(operation.path, handler)
        else:
            app.router.add_route(operation.method, operation.path, handler)


def create_app(
    config: Config,
    ha_client: HomeAssistantClient | None = None,
    ledger: NotificationLedger | None = None,
    *,
    pebble_forwarder: Any | None = None,
    pebble_transcriber: Any | None = None,
    feedback_poster: Any | None = None,
    feedback_sleep: Any | None = None,
    github_reviewer: Any | None = None,
    catchup_speech: Any | None = None,
    vision_service: VisionService | None = None,
    hue_http: HueHttp | None = None,
) -> web.Application:
    pebble_settings = PebbleSettings.from_config(config)
    install_secret_redaction(
        config.homelab_functions_token,
        *(ring.token for ring in pebble_settings.rings),
        config.grok_pebble_webhook_key,
        config.grok_pebble_work_webhook_key,
        config.grok_feedback_webhook_key,
        config.xai_api_key,
        config.ha_long_lived_token,
        config.second_eye_app_private_key,
        normalize_private_key(config.second_eye_app_private_key),
        config.hue_app_key,
    )
    prepare_pebble_storage(config.pebble_ledger_path)
    app = web.Application(middlewares=[feedback_cors_middleware])
    app[CONFIG_KEY] = config
    app[HA_CLIENT_KEY] = ha_client or HomeAssistantClient(config)
    app[LEDGER_KEY] = ledger or NotificationLedger(config.notification_ledger_path)
    app[FEEDBACK_LEDGER_KEY] = FeedbackLedger(config.notification_ledger_path)
    app[FEEDBACK_ROUTES_KEY] = FeedbackRouteRegistry(config.feedback_routes_path)
    app[FEEDBACK_POSTER_KEY] = feedback_poster or post_feedback_webhook
    app[FEEDBACK_SLEEP_KEY] = feedback_sleep or asyncio.sleep

    async def on_recorded(event: dict[str, Any], result: dict[str, Any]) -> None:
        await _capture_recorded_reply(app, event, result)

    if config.notification_action_recorder_enabled:
        app[ACTION_RECORDER_KEY] = NotificationActionRecorder(
            app[LEDGER_KEY],
            home_assistant_config(config),
            on_recorded=on_recorded,
        )
        app.on_startup.append(start_action_recorder)
        app.on_cleanup.append(stop_action_recorder)
    app[PEBBLE_STATE_KEY] = {
        "ledger": None,
        "settings": pebble_settings,
        "archive": PebbleAudioArchive(config.pebble_audio_dir),
    }
    known_secrets = (
        config.homelab_functions_token,
        *(ring.token for ring in pebble_settings.rings),
        config.grok_pebble_webhook_key,
        config.grok_pebble_work_webhook_key,
        config.grok_feedback_webhook_key,
        config.xai_api_key,
        config.ha_long_lived_token,
        config.proxy_secret,
    )
    app[CATCHUP_KEY] = Catchup(
        app,
        # Same SQLite file as the Pebble ledger, so the nightly backup already covers it.
        CatchupStore(
            config.pebble_ledger_path,
            str(pathlib.Path(config.pebble_ledger_path).parent / "catchup-audio"),
            known_secrets=tuple(value for value in known_secrets if value),
        ),
        catchup_speech
        or XaiSpeech(
            config.xai_api_key,
            max(config.request_timeout_seconds, 30),
            voice_id=config.catchup_voice_id,
        ),
    )
    app.on_startup.append(start_catchup_sweeper)
    app.on_cleanup.append(stop_catchup_sweeper)
    app[CREDIT_LOCKS_KEY] = {}

    async def notify_vision(check: VisionCheck, result: dict[str, Any]) -> int:
        return await _send_vision_push(app, check, result)

    app[VISION_KEY] = vision_service or VisionService(
        ha_url=config.ha_url,
        ha_token=config.ha_long_lived_token,
        store=SnapshotStore(config.camera_snapshot_dir, config.camera_retention_days),
        ledger=VisionLedger(config.vision_ledger_path),
        registry=load_registry(config.vision_checks_path),
        vision=XaiVision(config.xai_api_key, 60, model=config.vision_model),
        notify=notify_vision,
        api_calls_per_hour=config.vision_api_calls_per_hour,
    )
    app.on_startup.append(start_vision_scheduler)
    app.on_cleanup.append(stop_vision_scheduler)
    if pebble_forwarder is not None:
        app[PEBBLE_FORWARDER_KEY] = pebble_forwarder
    if pebble_transcriber is not None:
        app[PEBBLE_TRANSCRIBER_KEY] = pebble_transcriber
    if github_reviewer is not None:
        app[GITHUB_REVIEWER_KEY] = github_reviewer
    app[HOUSE_SIGNALER_KEY] = HouseSignaler.from_config(config, http=hue_http)
    _register_public_routes(app)
    _register_protected_routes(app)
    _register_http_only_routes(app)
    _register_idp_gated_routes(app)
    return app


def _register_idp_gated_routes(app: web.Application) -> None:
    handlers = {"/listen/{token}": catchup_audio}
    if set(handlers) != {endpoint.path for endpoint in IDP_GATED_ENDPOINTS}:
        raise RuntimeError("IdP-gated handlers do not match IDP_GATED_ENDPOINTS")
    for endpoint in IDP_GATED_ENDPOINTS:
        app.router.add_route(endpoint.method, endpoint.path, handlers[endpoint.path])


VISION_KEY = web.AppKey("vision_service", VisionService)
VISION_TICK_SECONDS = 60
VISION_SCHEDULER_TASK_KEY = web.AppKey("vision_scheduler_task", asyncio.Task[None])


async def start_vision_scheduler(app: web.Application) -> None:
    service = app[VISION_KEY]

    async def tick_forever() -> None:
        last_sweep = ""
        while True:
            await asyncio.sleep(VISION_TICK_SECONDS)
            now = datetime.now(UTC)
            try:
                await service.run_due(now)
                if now.strftime("%Y-%m-%d") != last_sweep:
                    await asyncio.to_thread(service.store.sweep, now)
                    last_sweep = now.strftime("%Y-%m-%d")
            except Exception as exc:
                LOGGER.warning("Vision scheduler tick failed: %s", type(exc).__name__)

    app[VISION_SCHEDULER_TASK_KEY] = asyncio.create_task(tick_forever())


async def stop_vision_scheduler(app: web.Application) -> None:
    task = app.get(VISION_SCHEDULER_TASK_KEY)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


CATCHUP_SWEEP_INTERVAL_SECONDS = 3600
CATCHUP_SWEEPER_TASK_KEY = web.AppKey("catchup_sweeper_task", asyncio.Task[None])


async def start_catchup_sweeper(app: web.Application) -> None:
    catchup = app[CATCHUP_KEY]

    async def sweep_forever() -> None:
        while True:
            try:
                sweep = asyncio.ensure_future(asyncio.to_thread(catchup.store.sweep_expired))
                catchup.sweeps.add(sweep)
                sweep.add_done_callback(catchup.sweeps.discard)
                removed = await asyncio.shield(sweep)
                if removed:
                    LOGGER.info("catch-up sweeper removed=%s", removed)
            except Exception as exc:
                LOGGER.warning("catch-up sweeper failed %s", failure_log_detail(exc))
            await asyncio.sleep(CATCHUP_SWEEP_INTERVAL_SECONDS)

    app[CATCHUP_SWEEPER_TASK_KEY] = asyncio.create_task(sweep_forever(), name="catchup-sweeper")


async def stop_catchup_sweeper(app: web.Application) -> None:
    task = app.get(CATCHUP_SWEEPER_TASK_KEY)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.gather(*app[CATCHUP_KEY].sweeps, return_exceptions=True)


def _register_http_only_routes(app: web.Application) -> None:
    handlers = {"relay_pebble": relay_pebble}
    declared = {operation.operation_id for operation in HTTP_ONLY_OPERATIONS}
    if set(handlers) != declared:
        missing = ", ".join(sorted(declared - set(handlers)))
        extra = ", ".join(sorted(set(handlers) - declared))
        raise RuntimeError(
            f"HTTP-only handlers do not match HTTP_ONLY_OPERATIONS. missing=[{missing}] extra=[{extra}]"
        )
    for operation in HTTP_ONLY_OPERATIONS:
        app.router.add_route(operation.method, operation.path, handlers[operation.operation_id])


async def start_action_recorder(app: web.Application) -> None:
    recorder = app[ACTION_RECORDER_KEY]
    app[ACTION_RECORDER_TASK_KEY] = asyncio.create_task(
        recorder.run_forever(),
        name="homelab-notification-action-recorder",
    )


async def stop_action_recorder(app: web.Application) -> None:
    task = app.get(ACTION_RECORDER_TASK_KEY)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.gather(*app[CATCHUP_KEY].sweeps, return_exceptions=True)


async def relay_pebble(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    try:
        limited_request = request.clone(client_max_size=MAX_PEBBLE_BODY_BYTES)
        async def on_transcript() -> None:
            await _report_pebble_stt_success(request)

        result = await relay_event(
            limited_request,
            settings=request.app[PEBBLE_STATE_KEY]["settings"],
            ledger=_pebble_ledger(request),
            archive=request.app[PEBBLE_STATE_KEY]["archive"],
            forwarder=request.app.get(PEBBLE_FORWARDER_KEY) or _default_pebble_forwarder(config),
            transcriber=request.app.get(PEBBLE_TRANSCRIBER_KEY),
            catchup=request.app[CATCHUP_KEY],
            on_transcript=on_transcript,
        )
    except web.HTTPRequestEntityTooLarge:
        return error_response(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            "request_too_large",
            "Pebble request body is too large",
        )
    except PebbleRequestError as exc:
        if exc.upstream_status is not None or exc.upstream_body is not None:
            try:
                await _report_pebble_stt_failure(request, exc)
            except Exception:
                LOGGER.warning(
                    "pebble credit report failed status=%s",
                    exc.upstream_status,
                )
        LOGGER.warning("pebble relay rejected code=%s", exc.code)
        return error_response(exc.status, exc.code, str(exc), detail=exc.detail)
    except CatchupError as exc:
        LOGGER.warning("pebble catch-up failed code=%s", exc.code)
        return error_response(HTTPStatus.BAD_GATEWAY, exc.code, str(exc))
    except (asyncio.TimeoutError, HomeAssistantError):
        LOGGER.warning("pebble catch-up notification failed")
        return error_response(HTTPStatus.BAD_GATEWAY, "ha_error", "Catch-up notification failed")
    return web.json_response(result)


class Catchup:
    """Speak the latest status to Joe and link his next ring reply to its question."""

    def __init__(self, app: web.Application, store: CatchupStore, speech: Any) -> None:
        self.app = app
        self.store = store
        self.speech = speech
        self.not_found = NotFoundLimiter()
        # Cancelling a task does not stop its to_thread work, so shutdown waits
        # for a sweep that is already running before the data dir goes away.
        self.sweeps: set[asyncio.Future[int]] = set()

    async def deliver(self, *, test: bool = False, trigger: str = "api") -> dict[str, Any]:
        config = self.app[CONFIG_KEY]
        status = self.store.latest_status()
        script = spoken_script(status)
        preview = (status.text if status else "No status update yet.")[:240]
        assert_no_secrets(f"{script}\n{preview}", self.store.known_secrets)
        audio = await self.speech.speak(script)
        token = self.store.save_audio(audio, status)
        url = f"{config.catchup_public_base_url}{LISTEN_PATH_PREFIX}{token}"
        notification: dict[str, Any] = {
            "title": "Test: bot catch-up" if test else "Bot catch-up",
            "message": f"Tap to listen. {preview}",
            "tag": "bot-catchup",
            "group": "bot-catchup",
            "url": url,
            "feedback": False,
            "recipient": "joe",
            "notify_service": config.ha_notify_joe_service,
        }
        service_data = build_service_data(notification)
        # The ledger is readable by every broker caller, so it never stores the link token.
        stored_notification = {**notification, "url": _redact_listen_link(url)}
        stored_service_data = json.loads(_redact_listen_link(json.dumps(service_data)))
        ledger = self.app[LEDGER_KEY]
        notification_id = ledger.begin_notification(stored_notification)
        try:
            context_id = await self.app[HA_CLIENT_KEY].send_notification(
                service_data, notify_service=config.ha_notify_joe_service
            )
        except BaseException:
            ledger.fail_notification(notification_id)
            raise
        record = ledger.finish_notification(
            notification_id, stored_notification, stored_service_data, ha_context_id=context_id
        )
        if status is not None:
            self.store.mark_asked(status)
        LOGGER.info(
            "catch-up sent trigger=%s has_question=%s", trigger, bool(status and status.question)
        )
        return {
            "status": "sent",
            "notification_id": record["id"],
            "status_update_id": None if status is None else status.id,
            "question_id": None if status is None else status.question_id,
        }

    async def on_ring_request(self, *, ring_id: str, event_id: str) -> dict[str, Any]:
        result = await self.deliver(trigger="ring")
        return {**result, "ring_id": ring_id, "event_id": event_id}

    def link_reply(self, event_id: str) -> dict[str, Any] | None:
        link = self.store.link_reply(event_id)
        return None if link is None else link.as_json()


CATCHUP_KEY = web.AppKey("catchup", Catchup)


async def post_status_update(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", "Request body must be a JSON object")
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", "text is required", detail="text")
    optional = {}
    for field in ("question", "question_id", "source"):
        value = payload.get(field)
        if value is not None and not isinstance(value, str):
            return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", f"{field} must be a string", detail=field)
        optional[field] = value
    try:
        status = request.app[CATCHUP_KEY].store.post_status(payload["text"], **optional)
    except CatchupError as exc:
        return error_response(HTTPStatus.BAD_REQUEST, exc.code, str(exc))
    return web.json_response({"status": "stored", "status_update": status.__dict__})


async def send_catchup(request: web.Request) -> web.Response:
    payload: Any = {}
    if request.can_read_body:
        try:
            payload = await request.json()
        except json.JSONDecodeError:
            return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", "Request body must be a JSON object")
    test = payload.get("test", False) if isinstance(payload, dict) else None
    if not isinstance(test, bool):
        return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", "test must be a boolean", detail="test")
    try:
        result = await request.app[CATCHUP_KEY].deliver(test=test)
    except CatchupError as exc:
        status = HTTPStatus.SERVICE_UNAVAILABLE if exc.code == "tts_not_configured" else HTTPStatus.BAD_GATEWAY
        return error_response(status, exc.code, str(exc))
    except asyncio.TimeoutError:
        return error_response(HTTPStatus.GATEWAY_TIMEOUT, "ha_timeout", "Timed out calling Home Assistant")
    except HomeAssistantError:
        return error_response(HTTPStatus.BAD_GATEWAY, "ha_error", "Home Assistant rejected the notification request")
    return web.json_response(result)


_LISTEN_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _redact_listen_link(text: str) -> str:
    return _LISTEN_LINK_RE.sub(r"\1[redacted]", text)


_LISTEN_LINK_RE = re.compile(r"(/listen/)[A-Za-z0-9_-]+")


class NotFoundLimiter:
    """Per-client cap on failed link lookups, plus a global cap as a backstop.

    The client key is the last X-Forwarded-For hop (the address Caddy saw) or
    the socket peer. A caller that skips Caddy can vary that header, which the
    global cap still bounds.
    """

    def __init__(self, *, per_client: int = 10, total: int = 100, window_seconds: float = 600) -> None:
        self.per_client = per_client
        self.total = total
        self.window_seconds = window_seconds
        self._misses: dict[str, list[float]] = {}

    def blocked(self, client: str, now: float) -> bool:
        self._expire(now)
        total = sum(len(stamps) for stamps in self._misses.values())
        return len(self._misses.get(client, ())) >= self.per_client or total >= self.total

    def record_miss(self, client: str, now: float) -> None:
        self._misses.setdefault(client, []).append(now)

    def _expire(self, now: float) -> None:
        cutoff = now - self.window_seconds
        for client in list(self._misses):
            kept = [stamp for stamp in self._misses[client] if stamp > cutoff]
            if kept:
                self._misses[client] = kept
            else:
                del self._misses[client]


def _listen_client(request: web.Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    return hops[-1] if hops else (request.remote or "unknown")


def _listen_not_found() -> web.Response:
    return web.json_response(
        {"error": {"code": "not_found", "message": "Not found"}},
        status=HTTPStatus.NOT_FOUND.value,
        headers=_LISTEN_HEADERS,
    )


# A shorter value is a placeholder or a mistake, never a real proxy secret.
MIN_PROXY_SECRET_LENGTH = 32


def _came_through_caddy(request: web.Request) -> bool:
    secret = request.app[CONFIG_KEY].proxy_secret
    if len(secret) < MIN_PROXY_SECRET_LENGTH:
        return False
    sent = request.headers.get(IDP_GATED_ENDPOINTS[0].proxy_auth_header, "")
    return hmac.compare_digest(sent.encode(), secret.encode())


async def catchup_audio(request: web.Request) -> web.StreamResponse:
    catchup = request.app[CATCHUP_KEY]
    client = _listen_client(request)
    now = asyncio.get_running_loop().time()
    if catchup.not_found.blocked(client, now):
        return web.json_response(
            {"error": {"code": "rate_limited", "message": "Too many failed lookups"}},
            status=HTTPStatus.TOO_MANY_REQUESTS.value,
            headers={**_LISTEN_HEADERS, "Retry-After": str(int(catchup.not_found.window_seconds))},
        )
    # Fail closed (ADR 0002, HL-SEC-011): without Caddy's proxy secret the
    # identity header may be forged, and without an identity nobody signed in.
    # Both answer 401 before any token lookup, so the answer says nothing about
    # the token.
    if not _came_through_caddy(request) or not request.headers.get(
        IDP_GATED_ENDPOINTS[0].identity_header, ""
    ).strip():
        catchup.not_found.record_miss(client, now)
        return web.json_response(
            {"error": {"code": "unauthorized", "message": "Sign in required"}},
            status=HTTPStatus.UNAUTHORIZED.value,
            headers=_LISTEN_HEADERS,
        )
    path = catchup.store.audio_path(request.match_info["token"])
    if path is None:
        catchup.not_found.record_miss(client, now)
        return _listen_not_found()
    return web.FileResponse(path, headers={**_LISTEN_HEADERS, "Content-Type": "audio/mpeg"})


def _pebble_ledger(request: web.Request) -> PebbleLedger:
    state = request.app[PEBBLE_STATE_KEY]
    ledger = state.get("ledger")
    if isinstance(ledger, PebbleLedger):
        return ledger
    config = request.app[CONFIG_KEY]
    ledger = PebbleLedger(config.pebble_ledger_path)
    state["ledger"] = ledger
    return ledger


def _default_pebble_forwarder(config: Config):
    from .pebble import AiohttpJsonForwarder

    return AiohttpJsonForwarder(config.request_timeout_seconds)


async def docs(_request: web.Request) -> web.Response:
    return web.Response(
        text=service_docs_html(),
        content_type="text/html",
        headers=DOCS_HEADERS,
    )


async def openapi(_request: web.Request) -> web.Response:
    return web.json_response(service_openapi())


async def llms_txt(_request: web.Request) -> web.Response:
    return web.Response(
        text=render_llms_txt(),
        content_type="text/markdown",
        charset="utf-8",
        headers={"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"},
    )


async def health(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    recorder = request.app.get(ACTION_RECORDER_KEY)
    return web.json_response(
        {
            "status": "ok",
            "service": "homelab-functions",
            "ha_url_configured": bool(config.ha_url),
            "ha_notify_joe_service_configured": bool(config.ha_notify_joe_service),
            "ha_notify_jess_service_configured": bool(config.ha_notify_jess_service),
            "token_configured": bool(config.homelab_functions_token),
            "notification_ledger_configured": bool(config.notification_ledger_path),
            "notification_action_recorder_enabled": config.notification_action_recorder_enabled,
            "notification_action_recorder_connected": bool(recorder and recorder.connected),
            "notification_action_recorder_last_action_id": (
                recorder.last_action_id if recorder is not None else None
            ),
            "notification_action_recorder_last_error": (
                recorder.last_error if recorder is not None else ""
            ),
        }
    )


async def notify_joe(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    return await notify_recipient(request, config.ha_notify_joe_service, recipient="joe")


async def notify_jess(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    return await notify_recipient(request, config.ha_notify_jess_service, recipient="jess")


async def notify_recipient(request: web.Request, notify_service: str, *, recipient: str) -> web.Response:
    ledger = request.app[LEDGER_KEY]
    notification_id: int | None = None
    try:
        payload = await request.json()
        if isinstance(payload, dict):
            stamp_alert_tag(payload)
            query_bot = request.query.get("source_bot")
            if query_bot and not payload.get("source_bot"):
                payload["source_bot"] = query_bot
        notification = validate_notification_payload(payload)
        source_bot = notification.get("source_bot")
        routes = request.app[FEEDBACK_ROUTES_KEY].load()
        if request.app[CONFIG_KEY].feedback_source_bot_required and (
            not source_bot or source_bot not in routes
        ):
            raise ValidationError("source_bot is required", field="source_bot")
        notification["recipient"] = recipient
        notification["notify_service"] = notify_service
        notification_id = ledger.begin_or_dedupe(notification)
        if notification_id is None:
            return web.json_response({"status": "deduped", "tag": notification.get("tag")})
        if notification.get("record_only"):
            # Ledger-only: the row claims the alert tag so a later raw alert or
            # fallback is deduped, but nothing is pushed to the phone.
            notification_record = ledger.finish_notification(
                notification_id,
                notification,
                {},
                ha_context_id=None,
            )
            notification_id = None
            return web.json_response(
                {
                    "status": "recorded",
                    "notification_id": notification_record["id"],
                    "tag": notification_record.get("tag"),
                }
            )
        notification = apply_notification_actions(notification, notification_id)
        service_data = build_service_data(notification)
        context_id = await request.app[HA_CLIENT_KEY].send_notification(
            service_data,
            notify_service=notify_service,
        )
        notification_record = ledger.finish_notification(
            notification_id,
            notification,
            service_data,
            ha_context_id=context_id,
        )
        notification_id = None
    except ValidationError as exc:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            str(exc),
            detail=exc.field,
        )
    except asyncio.TimeoutError:
        if notification_id is not None:
            ledger.fail_notification(notification_id)
        return error_response(
            HTTPStatus.GATEWAY_TIMEOUT,
            "ha_timeout",
            "Timed out calling Home Assistant",
        )
    except HomeAssistantError as exc:
        if notification_id is not None:
            ledger.fail_notification(notification_id)
        LOGGER.warning("Home Assistant notification failed code=%s", failure_reason(exc))
        return error_response(
            HTTPStatus.BAD_GATEWAY,
            "ha_error",
            "Home Assistant rejected the notification request",
            detail=str(exc),
        )
    except Exception:
        if notification_id is not None:
            ledger.fail_notification(notification_id)
        raise

    return web.json_response(
        {
            "status": "sent",
            "ha_context_id": context_id,
            "notification_id": notification_record["id"],
        }
    )


async def list_notifications(request: web.Request) -> web.Response:
    limit = parse_limit(
        request.query.get("limit"),
        default=ACCESS_VECTOR.get("list_notifications").parameter("limit").default,
    )
    notifications = request.app[LEDGER_KEY].list_notifications(
        limit=limit,
        group=optional_query_string(request.query.get("group")),
        tag=optional_query_string(request.query.get("tag")),
    )
    feedback_ledger = request.app[FEEDBACK_LEDGER_KEY]
    for notification in notifications:
        notification["feedback"] = feedback_ledger.for_notification(notification["id"])
    return web.json_response({"notifications": notifications})


async def record_notification_action(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        action_event = validate_notification_action_payload(payload)
    except ValidationError as exc:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            str(exc),
            detail=exc.field,
        )

    parsed_id = notification_id_from_action(action_event["action"])
    if parsed_id is not None:
        action_event["notification_id"] = parsed_id
    result = request.app[LEDGER_KEY].record_action(action_event)
    feedback = await _capture_reply_fields(request.app, action_event, result.get("notification_id"))
    if feedback is not None:
        result["feedback_id"] = feedback["id"]
        result["delivery"] = feedback["delivery"]
    return web.json_response(result)


async def feedback_widget(_request: web.Request) -> web.Response:
    return web.Response(
        text=widget_javascript(),
        content_type="application/javascript",
        charset="utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def submit_feedback(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        idempotency_key = _idempotency_header(request) or None
        fields = feedback_fields_from_payload(payload, user_agent=request.headers.get("User-Agent"))
        if idempotency_key is not None:
            fields["idempotency_key"] = idempotency_key
        if fields["kind"] == "notification":
            notification = request.app[LEDGER_KEY].get_notification(fields["notification_id"])
            if notification is None:
                raise FeedbackRejected("notification_id was not found", field="notification_id")
            fields["notification_title"] = notification["title"]
            fields["notification_body"] = notification["message"]
            fields["who"] = (notification.get("payload") or {}).get("recipient")
            tags = []
            if notification.get("tag"):
                tags.append(notification["tag"])
            if notification.get("group") and notification["group"] not in tags:
                tags.append(notification["group"])
            fields["tags"] = tags
    except FeedbackRejected as exc:
        return _feedback_error(exc)
    except ValidationError as exc:
        return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc), detail=exc.field)

    try:
        record, created = request.app[FEEDBACK_LEDGER_KEY].create(fields)
    except FeedbackRejected as exc:
        return _feedback_error(exc)
    if not created and record["text"] != fields["text"]:
        return error_response(
            HTTPStatus.CONFLICT,
            "idempotency_conflict",
            "Idempotency key was already used",
            detail="idempotency_key",
        )
    record = await _deliver_record(request.app, record)
    return web.json_response(
        {"status": "recorded", "created": created, "feedback_id": record["id"], "feedback": record}
    )


async def list_feedback(request: web.Request) -> web.Response:
    limit = parse_limit(
        request.query.get("limit"),
        default=ACCESS_VECTOR.get("list_feedback").parameter("limit").default,
    )
    kind = optional_query_string(request.query.get("kind"))
    if kind is not None and kind not in {"notification", "ui", "voice"}:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "kind must be notification, ui, or voice",
            detail="kind",
        )
    notification_id = request.query.get("notification_id")
    parsed_id = None
    if notification_id is not None and notification_id.strip():
        try:
            parsed_id = int(notification_id)
        except ValueError:
            return error_response(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "notification_id must be an integer",
                detail="notification_id",
            )
    records = request.app[FEEDBACK_LEDGER_KEY].list_feedback(
        limit=limit,
        kind=kind,
        service=optional_query_string(request.query.get("service")),
        notification_id=parsed_id,
    )
    return web.json_response({"feedback": records})


async def get_feedback(request: web.Request) -> web.Response:
    try:
        feedback_id = int(request.match_info["feedback_id"])
    except ValueError:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "feedback_id must be an integer",
            detail="feedback_id",
        )
    record = request.app[FEEDBACK_LEDGER_KEY].get(feedback_id)
    if record is None:
        return error_response(HTTPStatus.NOT_FOUND, "not_found", "Feedback not found", detail="feedback_id")
    return web.json_response({"feedback": record})


async def record_feedback_action(request: web.Request) -> web.Response:
    try:
        feedback_id = int(request.match_info["feedback_id"])
    except ValueError:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "feedback_id must be an integer",
            detail="feedback_id",
        )
    if request.app[FEEDBACK_LEDGER_KEY].get(feedback_id) is None:
        return error_response(HTTPStatus.NOT_FOUND, "not_found", "Feedback not found", detail="feedback_id")
    try:
        payload = await request.json()
        action = feedback_action_from_payload(payload)
    except FeedbackRejected as exc:
        return _feedback_error(exc)
    stored, duplicate = request.app[FEEDBACK_LEDGER_KEY].add_action(
        feedback_id,
        action=str(action["action"]),
        url=action["url"],
        note=action["note"],
    )
    return web.json_response(
        {
            "status": "recorded",
            "duplicate": duplicate,
            "feedback_id": feedback_id,
            "action_id": stored["id"],
            "action": stored,
        }
    )


def _feedback_error(exc: FeedbackRejected) -> web.Response:
    status = HTTPStatus.CONFLICT if exc.status == 409 else HTTPStatus.BAD_REQUEST
    code = "idempotency_conflict" if exc.status == 409 else "invalid_request"
    return error_response(status, code, str(exc), detail=exc.field)


def _idempotency_header(request: web.Request) -> str | None:
    value = request.headers.get("Idempotency-Key")
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 200:
        raise FeedbackRejected("Idempotency-Key must be a short non-empty string", field="idempotency_key")
    return cleaned


async def _deliver_record(app: web.Application, record: dict[str, Any]) -> dict[str, Any]:
    delivery = record.get("delivery") or {}
    if delivery.get("status") == "delivered":
        return record
    config = app[CONFIG_KEY]
    timeout = attempt_timeout(config.request_timeout_seconds)
    poster = app[FEEDBACK_POSTER_KEY]
    sleep = app[FEEDBACK_SLEEP_KEY]
    url, key, target, fallback_reason = _feedback_destination(app, record)
    updated = await deliver_feedback(
        url=url, key=key, record=record, poster=poster, sleep=sleep, timeout=timeout
    )
    if fallback_reason == "" and updated.get("status") != "delivered" and target != "engineer":
        fallback_reason = "delivery_failed"
        target = "engineer"
        updated = await deliver_feedback(
            url=config.grok_feedback_webhook_url,
            key=config.grok_feedback_webhook_key,
            record=record,
            poster=poster,
            sleep=sleep,
            timeout=timeout,
        )
    updated["target"] = target
    updated["fallback_reason"] = fallback_reason
    return app[FEEDBACK_LEDGER_KEY].set_delivery(record["id"], updated) or record


def _feedback_destination(
    app: web.Application, record: dict[str, Any]
) -> tuple[str, str, str, str]:
    config = app[CONFIG_KEY]
    engineer = (config.grok_feedback_webhook_url, config.grok_feedback_webhook_key, "engineer")
    kind = record.get("kind")
    if kind in {"ui", "voice"}:
        return (*engineer, kind)
    notification_id = record.get("notification_id")
    notification = (
        app[LEDGER_KEY].get_notification(notification_id)
        if isinstance(notification_id, int)
        else None
    )
    source_bot = (notification or {}).get("source_bot")
    if not source_bot:
        return (*engineer, "null_source_bot")
    route = app[FEEDBACK_ROUTES_KEY].load().get(source_bot)
    if route is None or not route.url or not route.key:
        return (*engineer, "no_webhook")
    return route.url, route.key, source_bot, ""


async def _capture_reply_fields(
    app: web.Application,
    action_event: dict[str, Any],
    notification_id: int | None,
) -> dict[str, Any] | None:
    action = action_event.get("action")
    if not isinstance(action, str):
        return None
    approved = is_approve_action(action)
    if approved:
        text = APPROVE_TEXT
    elif is_feedback_action(action):
        text = action_event.get("reply_text")
        if not isinstance(text, str) or not text.strip():
            return None
        text = text.strip()
    else:
        return None
    resolved_id = notification_id if isinstance(notification_id, int) else notification_id_from_action(action)
    if resolved_id is None:
        return None
    notification = app[LEDGER_KEY].get_notification(resolved_id)
    if notification is None:
        return None
    fields = notification_feedback_fields(notification, text)
    if approved:
        recipient = (notification.get("payload") or {}).get("recipient")
        fields["who"] = device_who(recipient)
    record, created = app[FEEDBACK_LEDGER_KEY].create(fields)
    if approved:
        await _acknowledge_approval(app, notification)
    if not created and record.get("delivery", {}).get("status") == "delivered":
        return record
    return await _deliver_record(app, record)


async def _acknowledge_approval(app: web.Application, notification: dict[str, Any]) -> None:
    """Replace the sticky approval notification so Approve is no longer shown."""

    tag = notification.get("tag")
    notify_service = (notification.get("payload") or {}).get("notify_service")
    if not tag or not notify_service:
        return
    data: dict[str, Any] = {
        "tag": tag,
        "ttl": IMMEDIATE_DELIVERY_TTL,
        "priority": IMMEDIATE_DELIVERY_PRIORITY,
        "sticky": False,
    }
    url = notification.get("url")
    if url:
        data["url"] = url
        data["clickAction"] = url
        data["actions"] = [open_button(url)]
    service_data = {
        "title": "Approved ✓",
        "message": notification.get("title") or "Approval recorded.",
        "data": data,
    }
    try:
        await app[HA_CLIENT_KEY].send_notification(service_data, notify_service=notify_service)
    except Exception as exc:
        LOGGER.warning(
            "Failed to replace approved notification tag=%s %s",
            tag,
            failure_log_detail(exc),
        )


async def _capture_recorded_reply(
    app: web.Application,
    event: dict[str, Any],
    result: dict[str, Any],
) -> None:
    data = event.get("data")
    if not isinstance(data, dict):
        return
    action = data.get("action")
    if not isinstance(action, str):
        return
    action_event: dict[str, Any] = {"action": action.strip(), "notification_id": result.get("notification_id")}
    reply = data.get("reply_text")
    if isinstance(reply, str):
        action_event["reply_text"] = reply.strip()
    await _capture_reply_fields(app, action_event, result.get("notification_id"))


async def catalog_services(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    return catalog_response(config.homelab_catalog_path, "service catalog")


async def smoke_signal_targets(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    return catalog_response(config.homelab_smoke_signal_targets_path, "Smoke Signal targets")


def catalog_response(path: str, label: str) -> web.Response:
    try:
        return web.json_response(load_json_file(path))
    except CatalogError as exc:
        LOGGER.warning("%s unavailable at %s: %s", label, path, failure_log_detail(exc))
        return error_response(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "catalog_unavailable",
            f"{label} is unavailable",
            detail=str(exc),
        )


def load_json_file(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as catalog_file:
            return json.load(catalog_file)
    except FileNotFoundError as exc:
        raise CatalogError("file not found") from exc
    except json.JSONDecodeError as exc:
        raise CatalogError("file is not valid JSON") from exc
    except OSError as exc:
        raise CatalogError(str(exc)) from exc


async def record_workflow_report(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        report = validate_workflow_report_payload(payload)
    except ValidationError as exc:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            str(exc),
            detail=exc.field,
        )

    recorded = request.app[LEDGER_KEY].record_workflow_report(report)
    return web.json_response(
        {
            "status": "reported",
            "report_id": recorded["id"],
            "report": recorded,
        }
    )


async def list_workflow_reports(request: web.Request) -> web.Response:
    limit = parse_limit(
        request.query.get("limit"),
        default=ACCESS_VECTOR.get("list_workflow_reports").parameter("limit").default,
    )
    reports = request.app[LEDGER_KEY].list_workflow_reports(
        limit=limit,
        workflow=optional_query_string(request.query.get("workflow")),
    )
    return web.json_response({"reports": reports})


async def get_workflow_report(request: web.Request) -> web.Response:
    try:
        report_id = int(request.match_info["report_id"])
    except ValueError:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "report_id must be an integer",
            detail="report_id",
        )

    report = request.app[LEDGER_KEY].get_workflow_report(report_id)
    if report is None:
        return error_response(
            HTTPStatus.NOT_FOUND,
            "not_found",
            "Workflow report not found",
            detail="report_id",
        )
    return web.json_response({"report": report})


async def post_pr_review(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        review = validate_pr_review_payload(payload)
    except ReviewRejected as exc:
        return error_response(exc.status, exc.code, str(exc), detail=exc.field)
    except ValueError:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Request body must be a JSON object",
        )

    reviewer = request.app.get(GITHUB_REVIEWER_KEY)
    if reviewer is None:
        reviewer = GitHubAppReviewer.from_config(request.app[CONFIG_KEY])
    try:
        result = await reviewer.post_review(review)
    except ReviewRejected as exc:
        return error_response(exc.status, exc.code, str(exc), detail=exc.field)
    except GitHubAPIError as exc:
        return error_response(exc.status, exc.code, str(exc))
    return web.json_response(result)


async def house_signal(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        color, exclude = parse_house_signal_payload(payload)
    except HouseSignalRejected as exc:
        return error_response(exc.status, exc.code, str(exc), detail=exc.field)
    except ValueError:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Request body must be a JSON object",
        )

    signaler = request.app[HOUSE_SIGNALER_KEY]
    try:
        result = await signaler.signal(color, exclude)
    except HouseSignalRejected as exc:
        return error_response(exc.status, exc.code, str(exc), detail=exc.field)
    except HueBridgeError as exc:
        return error_response(exc.status, exc.code, str(exc))
    return web.json_response(result)


async def report_credit(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Request body must be a JSON object",
        )
    try:
        report = parse_credit_report(payload)
    except CreditInputError as exc:
        return error_response(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            str(exc),
            detail=exc.field,
        )
    try:
        result = await deliver_credit_report(request.app, report)
    except asyncio.TimeoutError:
        return error_response(
            HTTPStatus.GATEWAY_TIMEOUT,
            "ha_timeout",
            "Timed out calling Home Assistant",
        )
    except HomeAssistantError as exc:
        detail = _detail_without_token(request, exc)
        LOGGER.warning("credit alert notification failed code=%s", failure_reason(exc))
        return error_response(
            HTTPStatus.BAD_GATEWAY,
            "ha_error",
            "Home Assistant rejected the notification request",
            detail=detail,
        )
    return web.json_response(result)


async def get_credit_status(request: web.Request) -> web.Response:
    snapshots = request.app[LEDGER_KEY].list_credit_snapshots()
    return web.json_response(credit_status_document(snapshots))


async def deliver_credit_report(app: web.Application, report) -> dict[str, Any]:
    # The notify call writes the same ledger, so it cannot sit inside the
    # state transaction. This lock stops a second report from alerting
    # before the first report records that it pushed.
    locks = app[CREDIT_LOCKS_KEY]
    lock = locks.get(report.provider)
    if lock is None:
        lock = asyncio.Lock()
        locks[report.provider] = lock
    async with lock:
        return await _deliver_credit_report(app, report)


async def _deliver_credit_report(app: web.Application, report) -> dict[str, Any]:
    if report.dry_run:
        return _preview_credit_report(app, report)
    ledger = app[LEDGER_KEY]
    with ledger.immediate() as connection:
        previous = ledger.load_credit_snapshot(connection, report.provider)
        reduction = _credit_reduction(app, previous, report)
        if reduction.persist:
            ledger.save_credit_snapshot(connection, reduction.snapshot)
    notification_id = None
    pushed = False
    if reduction.push is not None and reduction.push_kind is not None:
        notification_id = await _send_credit_push(app, reduction.push)
        ledger.mark_credit_push(
            report.provider,
            reduction.push_kind,
            format_timestamp(report.observed_at),
        )
        pushed = True
    return reduction_payload(
        report,
        reduction,
        pushed=pushed,
        notification_id=notification_id,
    )


def _credit_notification(push: CreditPush) -> dict[str, Any]:
    return {
        "title": push.title,
        "message": push.message,
        "tag": push.tag,
        "group": push.group,
        "buttons": [dict(button) for button in push.buttons],
    }


def _credit_reduction(app: web.Application, previous, report):
    return reduce_credit_state(
        previous,
        report,
        affected_apps=app[CONFIG_KEY].credit_affected_apps,
    )


def _credit_affected_apps(raw: str | None) -> dict[str, tuple[str, ...]]:
    if raw is None or not raw.strip():
        return merge_affected_apps(None)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError("CREDIT_AFFECTED_APPS must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise ConfigError("CREDIT_AFFECTED_APPS must be a JSON object")
    try:
        return merge_affected_apps(parsed)
    except (TypeError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc


def _preview_credit_report(app: web.Application, report) -> dict[str, Any]:
    previous = app[LEDGER_KEY].read_credit_snapshot(report.provider)
    reduction = _credit_reduction(app, previous, report)
    payload = reduction_payload(
        report,
        reduction,
        pushed=False,
        notification_id=None,
    )
    payload["dry_run"] = True
    if reduction.push is None:
        payload["push"] = None
        payload["service_data"] = None
        payload["notify_service"] = None
        return payload
    notification = _credit_notification(reduction.push)
    service_data = build_service_data(validate_notification_payload(notification))
    payload["push"] = notification
    payload["service_data"] = service_data
    payload["notify_service"] = app[CONFIG_KEY].ha_notify_joe_service
    return payload


async def _send_credit_push(app: web.Application, push: CreditPush) -> int:
    config = app[CONFIG_KEY]
    notification = _credit_notification(push)
    validated = validate_notification_payload(notification)
    service_data = build_service_data(validated)
    context_id = await app[HA_CLIENT_KEY].send_notification(
        service_data,
        notify_service=config.ha_notify_joe_service,
    )
    record = app[LEDGER_KEY].record_sent(
        validated,
        service_data,
        ha_context_id=context_id,
    )
    return int(record["id"])


async def _json_object(request: web.Request) -> dict[str, Any] | web.Response:
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", "Request body must be a JSON object")
    return payload


def _vision_error(exc: CameraError | VisionError) -> web.Response:
    return error_response(HTTPStatus(exc.status), exc.code, str(exc))


async def get_camera_snapshot(request: web.Request) -> web.Response:
    payload = await _json_object(request)
    if isinstance(payload, web.Response):
        return payload
    include_image = payload.get("include_image", False)
    if not isinstance(include_image, bool):
        return error_response(
            HTTPStatus.BAD_REQUEST, "invalid_request", "include_image must be a boolean", detail="include_image"
        )
    try:
        camera = validate_camera(payload.get("camera"))
        snapshot = await request.app[VISION_KEY].snapshot(camera)
    except CameraError as exc:
        return _vision_error(exc)
    body = snapshot.metadata()
    if include_image:
        body["jpeg_base64"] = base64.b64encode(snapshot.jpeg).decode("ascii")
    return web.json_response(body)


async def get_camera_image(request: web.Request) -> web.Response:
    image_ref = request.match_info["image_ref"]
    try:
        jpeg, metadata = request.app[VISION_KEY].store.load(image_ref)
    except CameraError as exc:
        return _vision_error(exc)
    return web.json_response(
        {**metadata, "image_ref": image_ref, "jpeg_base64": base64.b64encode(jpeg).decode("ascii")}
    )


async def run_vision_check(request: web.Request) -> web.Response:
    payload = await _json_object(request)
    if isinstance(payload, web.Response):
        return payload
    name = payload.get("name")
    image_ref = payload.get("image_ref")
    if not isinstance(name, str) or not name:
        return error_response(HTTPStatus.BAD_REQUEST, "invalid_request", "name is required", detail="name")
    if image_ref is not None and not isinstance(image_ref, str):
        return error_response(
            HTTPStatus.BAD_REQUEST, "invalid_request", "image_ref must be a string", detail="image_ref"
        )
    try:
        result = await request.app[VISION_KEY].run_check(name, image_ref=image_ref or None)
    except (CameraError, VisionError) as exc:
        return _vision_error(exc)
    except asyncio.TimeoutError:
        return error_response(HTTPStatus.GATEWAY_TIMEOUT, "ha_timeout", "Timed out calling Home Assistant")
    except HomeAssistantError:
        return error_response(HTTPStatus.BAD_GATEWAY, "ha_error", "Home Assistant rejected the notification request")
    return web.json_response(result)


async def list_vision_checks(request: web.Request) -> web.Response:
    limit = parse_limit(
        request.query.get("limit"),
        default=ACCESS_VECTOR.get("list_vision_checks").parameter("limit").default,
    )
    return web.json_response(request.app[VISION_KEY].describe(min(max(limit, 1), 200)))


async def _send_vision_push(app: web.Application, check: VisionCheck, result: dict[str, Any]) -> int:
    config = app[CONFIG_KEY]
    notification = {
        "title": check.notify.title,
        "message": f"{check.notify.message} ({round(result['confidence'] * 100)}% confidence)",
        "tag": f"vision-{check.name}",
        "group": "vision-checks",
    }
    validated = validate_notification_payload(notification)
    service_data = build_service_data(validated)
    context_id = await app[HA_CLIENT_KEY].send_notification(
        service_data,
        notify_service=config.ha_notify_joe_service,
    )
    record = app[LEDGER_KEY].record_sent(validated, service_data, ha_context_id=context_id)
    return int(record["id"])


async def _report_pebble_stt_success(request: web.Request) -> None:
    try:
        report = parse_credit_report(
            {
                "provider": "xai",
                "service": "pebble",
                "kind": "success",
            }
        )
        await deliver_credit_report(request.app, report)
    except Exception:
        LOGGER.warning("pebble credit success report failed")


async def _report_pebble_stt_failure(request: web.Request, exc: PebbleRequestError) -> None:
    payload: dict[str, Any] = {
        "provider": "xai",
        "service": "pebble",
        "kind": "error",
    }
    if exc.upstream_status is not None:
        payload["status"] = exc.upstream_status
    if exc.upstream_body is not None:
        payload["body"] = exc.upstream_body
    report = parse_credit_report(payload)
    await deliver_credit_report(request.app, report)


def parse_limit(raw_limit: str | None, *, default: int) -> int:
    if raw_limit is None or not raw_limit.strip():
        return default
    try:
        return int(raw_limit)
    except ValueError:
        raise web.HTTPBadRequest(
            text='{"error":{"code":"invalid_request","message":"limit must be an integer","detail":"limit"}}',
            content_type="application/json",
        )


def optional_query_string(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def validate_notification_action_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object")

    action = required_string(payload, "action")
    validated: dict[str, Any] = {"action": action}
    for field in ("tag", "group", "reply_text"):
        value = payload.get(field)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValidationError(f"{field} must be a non-empty string", field=field)
            validated[field] = value.strip()

    event = payload.get("event")
    if event is not None:
        if not isinstance(event, dict):
            raise ValidationError("event must be an object", field="event")
        validated["event"] = event

    return validated


def validate_workflow_report_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object")

    validated: dict[str, Any] = {
        "workflow_slug": required_string(payload, "workflow_slug"),
        "summary": required_string(payload, "summary"),
    }

    source = payload.get("source")
    if source is not None:
        if not isinstance(source, str) or not source.strip():
            raise ValidationError("source must be a non-empty string", field="source")
        validated["source"] = source.strip()

    notification_id = payload.get("notification_id")
    if notification_id is not None:
        if not isinstance(notification_id, int):
            raise ValidationError("notification_id must be an integer", field="notification_id")
        validated["notification_id"] = notification_id

    event = payload.get("event")
    if event is not None:
        if not isinstance(event, dict):
            raise ValidationError("event must be an object", field="event")
        validated["event"] = event

    return validated


def authorized(request: web.Request, expected_token: str) -> bool:
    header = request.headers.get("Authorization", "")
    prefix = "Bearer "
    if not header.startswith(prefix):
        return False
    return hmac.compare_digest(header[len(prefix) :], expected_token)


def _detail_without_token(request: web.Request, exc: BaseException) -> str:
    detail = str(exc)
    token = request.app[CONFIG_KEY].homelab_functions_token
    if token:
        detail = detail.replace(token, "[redacted]")
    return detail


def error_response(
    status: HTTPStatus,
    code: str,
    message: str,
    *,
    detail: str | None = None,
) -> web.Response:
    error: dict[str, str] = {
        "code": code,
        "message": message,
    }
    if detail:
        error["detail"] = detail
    return web.json_response({"error": error}, status=status.value)


def main() -> None:
    load_dotenv()
    config = Config.from_env()
    logging.basicConfig(level=getattr(logging, config.log_level.upper(), logging.INFO))
    # The nightly backup lists the Pebble archive root as a store, so it must exist before the first clip.
    pathlib.Path(config.pebble_audio_dir).mkdir(parents=True, exist_ok=True)
    web.run_app(create_app(config), host=config.service_host, port=config.service_port)


if __name__ == "__main__":
    main()
