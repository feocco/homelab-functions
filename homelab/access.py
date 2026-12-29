from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


_MISSING = _Missing()
_STRING: dict[str, Any] = {"type": "string"}
_INTEGER: dict[str, Any] = {"type": "integer"}
_NUMBER: dict[str, Any] = {"type": "number"}
_OBJECT: dict[str, Any] = {"type": "object"}
_BOOLEAN: dict[str, Any] = {"type": "boolean"}
_FEEDBACK_KIND: dict[str, Any] = {"type": "string", "enum": ["notification", "ui", "voice"]}
_FEEDBACK_ACTION: dict[str, Any] = {
    "type": "string",
    "enum": ["triaged", "pr_opened", "deployed", "declined"],
}
_REVIEW_COMMENTS: dict[str, Any] = {
    "type": "array",
    "items": {
        "type": "object",
        "required": ["path", "line", "body"],
        "properties": {
            "path": {"type": "string"},
            "line": {"type": "integer"},
            "side": {"type": "string", "enum": ["LEFT", "RIGHT"]},
            "body": {"type": "string"},
        },
    },
}
_CREDIT_PROVIDER: dict[str, Any] = {
    "type": "string",
    "enum": ["xai", "x", "openai", "cursor"],
}
_CREDIT_KIND: dict[str, Any] = {
    "type": "string",
    "enum": ["error", "success", "balance"],
}
_HOUSE_SIGNAL_COLOR: dict[str, Any] = {
    "type": "string",
    "enum": ["blue", "rose", "amber", "green", "lavender"],
}
_BUTTONS: dict[str, Any] = {
    "type": "array",
    "maxItems": 3,
    "items": {
        "type": "object",
        "required": ["title"],
        "properties": {
            "title": {"type": "string"},
            "action": {"type": "string"},
            "uri": {"type": "string"},
            "behavior": {"type": "string"},
            "textInputButtonTitle": {"type": "string"},
            "textInputPlaceholder": {"type": "string"},
        },
    },
}


def freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(freeze(item) for item in value)
    return value


def to_jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [to_jsonable(item) for item in value]
    return value


@dataclass(frozen=True)
class AccessParameter:
    name: str
    location: str
    json_schema: Mapping[str, Any]
    required: bool = False
    default: Any = _MISSING

    def __post_init__(self) -> None:
        if self.location not in {"body", "query", "path"}:
            raise ValueError(f"Unsupported location for {self.name}: {self.location}")
        object.__setattr__(self, "json_schema", freeze(dict(self.json_schema)))
        if self.default is not _MISSING:
            object.__setattr__(self, "default", freeze(self.default))

    def has_default(self) -> bool:
        return self.default is not _MISSING

    def schema_with_default(self) -> dict[str, Any]:
        schema = to_jsonable(self.json_schema)
        if self.has_default():
            schema["default"] = to_jsonable(self.default)
        return schema


@dataclass(frozen=True)
class AccessError:
    status: str
    description: str

    def __post_init__(self) -> None:
        if len(self.status) != 3 or not self.status.isdigit():
            raise ValueError(f"HTTP status must be three digits, got {self.status}")
        if not self.description:
            raise ValueError("error description is required")


@dataclass(frozen=True)
class AccessOperation:
    operation_id: str
    method: str
    path: str
    summary: str
    description: str
    domain: str
    parameters: tuple[AccessParameter, ...] = ()
    errors: tuple[AccessError, ...] = ()
    body_component: str | None = None

    def __post_init__(self) -> None:
        if not self.operation_id:
            raise ValueError("operation_id is required")
        if not self.domain:
            raise ValueError(f"{self.operation_id} must name a domain")
        object.__setattr__(self, "method", self.method.upper())
        object.__setattr__(self, "parameters", tuple(self.parameters))
        names = [parameter.name for parameter in self.parameters]
        if len(names) != len(set(names)):
            raise ValueError(f"Duplicate parameters on {self.operation_id}")
        object.__setattr__(self, "errors", tuple(self.errors))
        statuses = [error.status for error in self.errors]
        if len(statuses) != len(set(statuses)):
            raise ValueError(f"Duplicate error status on {self.operation_id}")
        if "401" not in statuses:
            raise ValueError(f"{self.operation_id} must document 401")
        if self.body_component is not None and not self.body_parameters():
            raise ValueError(f"{self.operation_id} body component requires body parameters")

    def parameter(self, name: str) -> AccessParameter:
        for parameter in self.parameters:
            if parameter.name == name:
                return parameter
        raise KeyError(name)

    def input_schema(self) -> dict[str, Any]:
        return self._object_schema(self.parameters)

    def body_parameters(self) -> tuple[AccessParameter, ...]:
        return tuple(parameter for parameter in self.parameters if parameter.location == "body")

    def body_object_schema(self) -> dict[str, Any]:
        return self._object_schema(self.body_parameters())

    def _object_schema(self, parameters: tuple[AccessParameter, ...]) -> dict[str, Any]:
        properties = {parameter.name: parameter.schema_with_default() for parameter in parameters}
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        required = [parameter.name for parameter in parameters if parameter.required]
        if required:
            schema["required"] = required
        return schema


@dataclass(frozen=True)
class AccessVector:
    operations: tuple[AccessOperation, ...]

    def __post_init__(self) -> None:
        operations = tuple(self.operations)
        object.__setattr__(self, "operations", operations)
        ids = [operation.operation_id for operation in operations]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate operation_id in AccessVector")
        seen_routes: set[tuple[str, str]] = set()
        for operation in operations:
            if not operation.path.startswith("/v1/"):
                raise ValueError(
                    f"{operation.operation_id} must be a protected /v1 path, got {operation.path}"
                )
            route = (operation.method, operation.path)
            if route in seen_routes:
                raise ValueError(f"Duplicate route {operation.method} {operation.path}")
            seen_routes.add(route)
        self.component_schemas()
        object.__setattr__(
            self,
            "_by_id",
            MappingProxyType({operation.operation_id: operation for operation in operations}),
        )

    def component_schemas(self) -> dict[str, dict[str, Any]]:
        schemas: dict[str, dict[str, Any]] = {}
        for operation in self.operations:
            if operation.body_component is None:
                continue
            schema = operation.body_object_schema()
            previous = schemas.get(operation.body_component)
            if previous is None:
                schemas[operation.body_component] = schema
            elif previous != schema:
                raise ValueError(
                    f"{operation.body_component} must match on every operation that uses it"
                )
        return schemas

    def domains(self) -> tuple[str, ...]:
        """Return operation domains in first-declared order."""

        return tuple(dict.fromkeys(operation.domain for operation in self.operations))

    def __iter__(self):
        return iter(self.operations)

    def __len__(self) -> int:
        return len(self.operations)

    def __contains__(self, operation_id: object) -> bool:
        return isinstance(operation_id, str) and operation_id in self._by_id

    def get(self, operation_id: str) -> AccessOperation:
        try:
            return self._by_id[operation_id]
        except KeyError:
            raise KeyError(operation_id) from None


def _param(
    name: str,
    location: str,
    json_schema: dict[str, Any],
    *,
    required: bool = False,
    default: Any = _MISSING,
) -> AccessParameter:
    return AccessParameter(name, location, json_schema, required, default)


@dataclass(frozen=True)
class PublicEndpoint:
    """An unauthenticated route. These stay outside `ACCESS_VECTOR`."""

    method: str
    path: str
    summary: str


PUBLIC_ENDPOINTS: tuple[PublicEndpoint, ...] = (
    PublicEndpoint("GET", "/health", "Report service health and notification recorder status."),
    PublicEndpoint("GET", "/docs", "This reference page."),
    PublicEndpoint("GET", "/openapi.json", "OpenAPI 3.1 document for every protected action."),
    PublicEndpoint("GET", "/llms.txt", "Markdown index of every protected action, for agents."),
    PublicEndpoint(
        "GET",
        "/v1/feedback/widget.js",
        "Dependency-free feedback button. The script contains no broker token.",
    ),
)


@dataclass(frozen=True)
class IdpGatedEndpoint:
    """A browser route that Caddy puts behind Authentik forward auth.

    It lives outside `/v1`, because homelab-config bypasses forward auth for
    `/v1/*` (bearer APIs). The app port is also reachable without Caddy
    (tailscale-serve :8091 and host.docker.internal:8091), where a caller can
    send any `X-Authentik-*` header it likes. So the handler first compares
    `proxy_auth_header` in constant time with HOMELAB_FUNCTIONS_PROXY_SECRET,
    which only Caddy's authenticated handle sets after forward auth, and only
    then trusts `identity_header`. Either check failing, or the secret being
    unset, answers 401 (HL-SEC-011).
    """

    method: str
    path: str
    summary: str
    identity_header: str = "X-Authentik-Username"
    proxy_auth_header: str = "X-Homelab-Proxy-Auth"


IDP_GATED_ENDPOINTS: tuple[IdpGatedEndpoint, ...] = (
    IdpGatedEndpoint(
        "GET",
        "/listen/{token}",
        "One catch-up MP3. Needs an Authentik sign-in through Caddy and a random 192-bit link that expires after 7 days.",
    ),
)

ERROR_RESPONSE_SCHEMA: Mapping[str, Any] = freeze(
    {
        "type": "object",
        "required": ["error"],
        "properties": {
            "error": {
                "type": "object",
                "required": ["code", "message"],
                "properties": {
                    "code": {"type": "string"},
                    "message": {"type": "string"},
                    "detail": {"type": "string"},
                },
            }
        },
    }
)

_UNAUTHORIZED = AccessError("401", "Missing or invalid token")


def _documented_errors(*errors: AccessError) -> tuple[AccessError, ...]:
    return tuple(sorted((*errors, _UNAUTHORIZED), key=lambda error: int(error.status)))


ACCESS_VECTOR = AccessVector(
    (
        AccessOperation(
            operation_id="notify_joe",
            method="POST",
            path="/v1/notify/joe",
            summary="Send a mobile notification to Joe",
            description=(
                "Send a mobile notification through the configured Home Assistant service for Joe. "
                "A Feedback text input is included when feedback is omitted, "
                "unless the caller already sent three actions. "
                "Set feedback to false to skip Feedback. "
                "Set approval to true and pass url for a sticky Approve, Open, and Feedback notification. "
                "Pass source_bot in the JSON body or as ?source_bot= so a reply can return to that sender."
            ),
            domain="Notifications",
            parameters=(
                _param("title", "body", _STRING, required=True),
                _param("message", "body", _STRING, required=True),
                _param("tag", "body", _STRING),
                _param("group", "body", _STRING),
                _param("url", "body", _STRING),
                _param("buttons", "body", _BUTTONS),
                _param("feedback", "body", _BOOLEAN),
                _param("approval", "body", _BOOLEAN),
                _param("source_bot", "body", _STRING),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("502", "Home Assistant rejected the notification request"),
                AccessError("504", "Timed out calling Home Assistant"),
            ),
            body_component="NotificationRequest",
        ),
        AccessOperation(
            operation_id="notify_jess",
            method="POST",
            path="/v1/notify/jess",
            summary="Send a mobile notification to Jess",
            description=(
                "Send a mobile notification through the configured Home Assistant service for Jess. "
                "A Feedback text input is included when feedback is omitted, "
                "unless the caller already sent three actions. "
                "Set feedback to false to skip Feedback. "
                "Set approval to true and pass url for a sticky Approve, Open, and Feedback notification. "
                "Pass source_bot in the JSON body or as ?source_bot= so a reply can return to that sender."
            ),
            domain="Notifications",
            parameters=(
                _param("title", "body", _STRING, required=True),
                _param("message", "body", _STRING, required=True),
                _param("tag", "body", _STRING),
                _param("group", "body", _STRING),
                _param("url", "body", _STRING),
                _param("buttons", "body", _BUTTONS),
                _param("feedback", "body", _BOOLEAN),
                _param("approval", "body", _BOOLEAN),
                _param("source_bot", "body", _STRING),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("502", "Home Assistant rejected the notification request"),
                AccessError("504", "Timed out calling Home Assistant"),
            ),
            body_component="NotificationRequest",
        ),
        AccessOperation(
            operation_id="list_notifications",
            method="GET",
            path="/v1/notifications",
            summary="List notification records",
            description="List notification records from the shared ledger.",
            domain="Notifications",
            parameters=(
                _param("limit", "query", _INTEGER, default=50),
                _param("group", "query", _STRING),
                _param("tag", "query", _STRING),
            ),
            errors=_documented_errors(AccessError("400", "Invalid limit")),
        ),
        AccessOperation(
            operation_id="record_notification_action",
            method="POST",
            path="/v1/notifications/actions",
            summary="Record a mobile notification action",
            description=(
                "Record a mobile notification action against the latest matching notification."
            ),
            domain="Notifications",
            parameters=(
                _param("action", "body", _STRING, required=True),
                _param("tag", "body", _STRING),
                _param("group", "body", _STRING),
                _param("reply_text", "body", _STRING),
                _param("event", "body", _OBJECT),
            ),
            errors=_documented_errors(AccessError("400", "Invalid request")),
        ),
        AccessOperation(
            operation_id="submit_feedback",
            method="POST",
            path="/v1/feedback",
            summary="Record feedback",
            description="Record free-text feedback from a notification, a tailnet UI, or a voice client.",
            domain="Feedback",
            parameters=(
                _param("text", "body", _STRING, required=True),
                _param("kind", "body", _FEEDBACK_KIND, required=True),
                _param("service", "body", _STRING, required=True),
                _param("surface", "body", _STRING),
                _param("page", "body", _STRING),
                _param("route", "body", _STRING),
                _param("item_id", "body", _STRING),
                _param("notification_id", "body", _INTEGER),
                _param("app_version", "body", _STRING),
                _param("app_commit", "body", _STRING),
                _param("user_agent", "body", _STRING),
                _param("attachment_ref", "body", _STRING),
                _param("idempotency_key", "body", _STRING),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("409", "Idempotency key was already used"),
            ),
        ),
        AccessOperation(
            operation_id="list_feedback",
            method="GET",
            path="/v1/feedback",
            summary="List feedback records",
            description="List feedback records with delivery status and actions.",
            domain="Feedback",
            parameters=(
                _param("limit", "query", _INTEGER, default=50),
                _param("kind", "query", _FEEDBACK_KIND),
                _param("service", "query", _STRING),
                _param("notification_id", "query", _INTEGER),
            ),
            errors=_documented_errors(AccessError("400", "Invalid limit")),
        ),
        AccessOperation(
            operation_id="get_feedback",
            method="GET",
            path="/v1/feedback/{feedback_id}",
            summary="Get one feedback record",
            description="Get one feedback record with delivery status and actions.",
            domain="Feedback",
            parameters=(_param("feedback_id", "path", _INTEGER, required=True),),
            errors=_documented_errors(
                AccessError("400", "Invalid feedback id"),
                AccessError("404", "Feedback not found"),
            ),
        ),
        AccessOperation(
            operation_id="record_feedback_action",
            method="POST",
            path="/v1/feedback/{feedback_id}/actions",
            summary="Record a feedback action",
            description="Record a triage action for one feedback record.",
            domain="Feedback",
            parameters=(
                _param("feedback_id", "path", _INTEGER, required=True),
                _param("action", "body", _FEEDBACK_ACTION, required=True),
                _param("url", "body", _STRING),
                _param("note", "body", _STRING),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("404", "Feedback not found"),
            ),
        ),
        AccessOperation(
            operation_id="get_service_catalog",
            method="GET",
            path="/v1/catalog/services",
            summary="Return the generated homelab service catalog",
            description="Return the service catalog JSON generated by homelab-config.",
            domain="Catalog",
            parameters=(),
            errors=_documented_errors(AccessError("503", "Catalog file unavailable")),
        ),
        AccessOperation(
            operation_id="get_smoke_signal_targets",
            method="GET",
            path="/v1/catalog/smoke-signal-targets",
            summary="Return the generated Smoke Signal target list",
            description="Return the Smoke Signal target list generated by homelab-config.",
            domain="Catalog",
            parameters=(),
            errors=_documented_errors(AccessError("503", "Catalog file unavailable")),
        ),
        AccessOperation(
            operation_id="record_workflow_report",
            method="POST",
            path="/v1/workflow-reports",
            summary="Record a workflow report",
            description="Record a workflow report for later investigation.",
            domain="Workflow reports",
            parameters=(
                _param("workflow_slug", "body", _STRING, required=True),
                _param("summary", "body", _STRING, required=True),
                _param("source", "body", _STRING),
                _param("notification_id", "body", _INTEGER),
                _param("event", "body", _OBJECT),
            ),
            errors=_documented_errors(AccessError("400", "Invalid request")),
            body_component="WorkflowReportRequest",
        ),
        AccessOperation(
            operation_id="list_workflow_reports",
            method="GET",
            path="/v1/workflow-reports",
            summary="List workflow reports",
            description="List workflow reports from the shared ledger.",
            domain="Workflow reports",
            parameters=(
                _param("limit", "query", _INTEGER, default=50),
                _param("workflow", "query", _STRING),
            ),
            errors=_documented_errors(AccessError("400", "Invalid limit")),
        ),
        AccessOperation(
            operation_id="get_workflow_report",
            method="GET",
            path="/v1/workflow-reports/{report_id}",
            summary="Get one workflow report",
            description="Get one workflow report by id.",
            domain="Workflow reports",
            parameters=(_param("report_id", "path", _INTEGER, required=True),),
            errors=_documented_errors(
                AccessError("400", "Invalid report id"),
                AccessError("404", "Report not found"),
            ),
        ),
        AccessOperation(
            operation_id="post_pr_review",
            method="POST",
            path="/v1/github/pr-review",
            summary="Post a COMMENT pull request review as the GitHub App",
            description=(
                "Mint a GitHub App installation token on the server and post one pull request "
                "review. The review event is always COMMENT. The request cannot approve or "
                "request changes. Repositories must be on the configured allowlist. Pull "
                "requests authored by a login ending in [bot] are rejected. Returns 503 when "
                "the GitHub App is not configured."
            ),
            domain="Pull request reviews",
            parameters=(
                _param("repo", "body", _STRING, required=True),
                _param("pr", "body", _INTEGER, required=True),
                _param("commit_sha", "body", _STRING, required=True),
                _param("body", "body", _STRING, required=True),
                _param("comments", "body", _REVIEW_COMMENTS),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("403", "Repository is not on the allowlist"),
                AccessError("409", "Pull request is authored by a bot"),
                AccessError("502", "GitHub rejected the review request"),
                AccessError("503", "GitHub App is not configured"),
                AccessError("504", "Timed out calling GitHub"),
            ),
            body_component="PullRequestReviewRequest",
        ),
        AccessOperation(
            operation_id="post_status_update",
            method="POST",
            path="/v1/status/joe",
            summary="Post bot's latest status update for Joe",
            description=(
                "Store bot's latest status update for Joe, for the ring catch-up. Write it to be heard: "
                "plain sentences, no markdown or links. A question is taken from the question field, or "
                "from the last sentence when it ends in a question mark. The next personal ring reply "
                "after the catch-up is forwarded with reply_to naming that question."
            ),
            domain="Catch-up",
            parameters=(
                _param("text", "body", _STRING, required=True),
                _param("question", "body", _STRING),
                _param("question_id", "body", _STRING),
                _param("source", "body", _STRING),
            ),
            errors=_documented_errors(AccessError("400", "Invalid request")),
            body_component="StatusUpdateRequest",
        ),
        AccessOperation(
            operation_id="send_catchup",
            method="POST",
            path="/v1/catchup/joe",
            summary="Speak bot's latest status to Joe's phone",
            description=(
                "Turn the latest status update into Grok speech and notify Joe. Tapping the notification "
                "plays the MP3. The ring triggers the same path when Joe says catch me up on the personal "
                "gesture. Set test to mark the notification as a test."
            ),
            domain="Catch-up",
            parameters=(_param("test", "body", _BOOLEAN, default=False),),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("502", "Grok speech or Home Assistant failed"),
                AccessError("503", "Grok speech is not configured"),
                AccessError("504", "Timed out calling Home Assistant"),
            ),
            body_component="CatchupRequest",
        ),
        AccessOperation(
            operation_id="report_credit",
            method="POST",
            path="/v1/credits/report",
            summary="Report a provider credit observation",
            description=(
                "Record an error, success, or balance observation and alert Joe "
                "when the provider credit state changes. Set dry_run to classify "
                "and render the push without calling Home Assistant or writing the ledger."
            ),
            domain="Credits",
            parameters=(
                _param("provider", "body", _CREDIT_PROVIDER, required=True),
                _param("service", "body", _STRING, required=True),
                _param("kind", "body", _CREDIT_KIND, required=True),
                _param("status", "body", _INTEGER),
                _param("body", "body", _STRING),
                _param("balance_usd", "body", _NUMBER),
                _param("daily_burn_usd", "body", _NUMBER),
                _param("observed_at", "body", _STRING),
                _param("dry_run", "body", _BOOLEAN, default=False),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("502", "Home Assistant rejected the notification request"),
                AccessError("504", "Timed out calling Home Assistant"),
            ),
            body_component="CreditReportRequest",
        ),
        AccessOperation(
            operation_id="get_credit_status",
            method="GET",
            path="/v1/credits/status",
            summary="Return credit state for each provider",
            description="Return the stored credit state of xAI, X, OpenAI, and Cursor.",
            domain="Credits",
            parameters=(),
            errors=_documented_errors(),
        ),
        AccessOperation(
            operation_id="get_camera_snapshot",
            method="POST",
            path="/v1/cameras/snapshot",
            summary="Capture a still image from a Home Assistant camera",
            description=(
                "Open a short WebRTC session to the camera through Home Assistant, wait until the "
                "frames show a real picture, and store one JPEG on the private data volume. Works "
                "for WebRTC-only cameras such as Nest, where the Home Assistant snapshot is a dark "
                "placeholder. Returns image_ref and capture metadata. Set include_image to also "
                "return the JPEG as base64."
            ),
            domain="Cameras",
            parameters=(
                _param("camera", "body", _STRING, required=True),
                _param("include_image", "body", _BOOLEAN, default=False),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("404", "Camera not found"),
                AccessError("502", "Home Assistant or the camera stream failed"),
                AccessError("504", "No real frame before the timeout"),
            ),
            body_component="CameraSnapshotRequest",
        ),
        AccessOperation(
            operation_id="get_camera_image",
            method="GET",
            path="/v1/cameras/images/{image_ref}",
            summary="Return a stored camera snapshot",
            description="Return one stored snapshot as base64 JPEG with its capture metadata.",
            domain="Cameras",
            parameters=(_param("image_ref", "path", _STRING, required=True),),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("404", "Snapshot not found"),
            ),
        ),
        AccessOperation(
            operation_id="run_vision_check",
            method="POST",
            path="/v1/vision/checks/run",
            summary="Run a named Grok vision check on a camera",
            description=(
                "Capture a snapshot from the check's camera, or reuse image_ref, and ask Grok "
                "vision the check's question. Returns state, confidence, target_visible, reason, "
                "image_ref, and checked_at. Every run is logged. The check's notification policy "
                "decides whether Joe is notified, and it stays off until the registry enables it."
            ),
            domain="Cameras",
            parameters=(
                _param("name", "body", _STRING, required=True),
                _param("image_ref", "body", _STRING),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("404", "Unknown check or snapshot"),
                AccessError("429", "Too many API vision checks this hour"),
                AccessError("502", "Camera, Grok vision, or Home Assistant failed"),
                AccessError("503", "Grok vision is not configured"),
                AccessError("504", "No real frame before the timeout"),
            ),
            body_component="VisionCheckRequest",
        ),
        AccessOperation(
            operation_id="list_vision_checks",
            method="GET",
            path="/v1/vision/checks",
            summary="List vision checks and recent results",
            description=(
                "Return every registered vision check with its notification policy and schedule, "
                "and the most recent logged results."
            ),
            domain="Cameras",
            parameters=(_param("limit", "query", _INTEGER, default=20),),
            errors=_documented_errors(AccessError("400", "Invalid request")),
        ),
        AccessOperation(
            operation_id="house_signal",
            method="POST",
            path="/v1/house-signal",
            summary="Signal house lights with one Hue grouped-light pulse",
            description=(
                "Send one Hue CLIP v2 grouped-light signaling PUT that holds one "
                "palette color, then lets the bridge restore each light. color is a "
                "static palette name and defaults to blue. exclude=office uses the "
                "no-office grouped light and never falls back to the full house. "
                "Unknown color or exclude returns 400. Missing Hue configuration "
                "returns 503. A call that arrives during an active signal waits "
                "until that signal ends. The Hue application key is never returned."
            ),
            domain="House signal",
            parameters=(
                _param("color", "body", _HOUSE_SIGNAL_COLOR, default="blue"),
                _param("exclude", "body", _STRING),
            ),
            errors=_documented_errors(
                AccessError("400", "Invalid request"),
                AccessError("502", "Hue bridge rejected the signal request"),
                AccessError("503", "Hue bridge is not configured"),
                AccessError("504", "Timed out calling Hue bridge"),
            ),
            body_component="HouseSignalRequest",
        ),
    )
)


PEBBLE_PHONE_URL = "https://homelab-functions.home.feocco.com/v1/pebble"
# Existing Tailscale Serve mapping (hosts/macmini/tailscale-serve.yaml).
PEBBLE_TAILNET_HTTP_URL = "http://100.81.237.11:8091/v1/pebble"


@dataclass(frozen=True)
class HttpOnlyOperation:
    """A protected `/v1` route that must not join `ACCESS_VECTOR`.

    Membership in `ACCESS_VECTOR` means the shared `HOMELAB_FUNCTIONS_TOKEN`
    plus a JSON client method and an MCP tool. A route belongs here only when
    those three projections would be the wrong contract.
    """

    operation_id: str
    method: str
    path: str
    summary: str
    description: str
    domain: str
    auth_scheme: str
    auth_env: str
    exclusion_reason: str
    errors: tuple[AccessError, ...] = ()

    def __post_init__(self) -> None:
        if not self.operation_id:
            raise ValueError("operation_id is required")
        if self.auth_scheme == "bearerAuth":
            raise ValueError(f"{self.operation_id} must not use the shared bearer scheme")
        if self.auth_env == "HOMELAB_FUNCTIONS_TOKEN":
            raise ValueError(f"{self.operation_id} must not use the shared broker token")
        if not self.exclusion_reason:
            raise ValueError(f"{self.operation_id} must record why it is HTTP-only")
        if not self.path.startswith("/v1/"):
            raise ValueError(f"{self.operation_id} must be a protected /v1 path")
        object.__setattr__(self, "method", self.method.upper())
        object.__setattr__(self, "errors", tuple(self.errors))
        statuses = [error.status for error in self.errors]
        if len(statuses) != len(set(statuses)):
            raise ValueError(f"Duplicate error status on {self.operation_id}")
        if "401" not in statuses:
            raise ValueError(f"{self.operation_id} must document 401")

    def openapi_operation(self) -> dict[str, Any]:
        responses: dict[str, Any] = {"200": {"description": self.summary}}
        for error in self.errors:
            responses[error.status] = {
                "description": error.description,
                "content": {
                    "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}
                },
            }
        return {
            "operationId": self.operation_id,
            "summary": self.summary,
            "description": self.description,
            "tags": [self.domain],
            "security": [{self.auth_scheme: []}],
            "x-homelab-http-only": True,
            "x-homelab-auth-env": self.auth_env,
            "x-homelab-exclusion": self.exclusion_reason,
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {"schema": _PEBBLE_MULTIPART_SCHEMA},
                    "application/json": {"schema": _PEBBLE_JSON_SCHEMA},
                },
            },
            "responses": responses,
        }


_PEBBLE_TEXT_PROPERTIES: dict[str, Any] = {
    "transcription": {"type": "string"},
    "recordedAt": {
        "type": "string",
        "description": (
            "Unix milliseconds within five minutes of the server clock. "
            "One of recordedAt or timestamp is required."
        ),
    },
    "client": {"type": "string"},
    "test": {"type": "string"},
    "event_id": {"type": "string"},
    "event_type": {"type": "string"},
    "trigger": {"type": "string"},
    "timestamp": {
        "type": "string",
        "description": (
            "ISO-8601 time within five minutes of the server clock. "
            "One of recordedAt or timestamp is required."
        ),
    },
    "transcript": {"type": "string"},
    "audio_duration_seconds": {"type": "number"},
}
_PEBBLE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": _PEBBLE_TEXT_PROPERTIES,
}
_PEBBLE_MULTIPART_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "audio": {
            "type": "string",
            "format": "binary",
            "description": "AAC audio in an M4A container. Archived permanently on this host, byte for byte. Never forwarded.",
        },
        **_PEBBLE_TEXT_PROPERTIES,
    },
}

_PEBBLE_EXCLUSION = (
    "The Pebble ring posts multipart audio and authenticates with PEBBLE_RING_TOKEN. "
    "ACCESS_VECTOR membership would accept the call with HOMELAB_FUNCTIONS_TOKEN and "
    "would publish a JSON client method and an MCP tool. The client and MCP speak JSON "
    "with the shared token, and an MCP tool cannot carry this audio without putting the "
    "raw recording on the agent path."
)

HTTP_ONLY_OPERATIONS: tuple[HttpOnlyOperation, ...] = (
    HttpOnlyOperation(
        operation_id="relay_pebble",
        method="POST",
        path="/v1/pebble",
        summary="Relay a Pebble Index ring recording",
        description=(
            "Accept a Pebble Index webhook (multipart audio or JSON text) and forward JSON "
            "to the Grok webhook for that press count. single-click-hold uses "
            "GROK_PEBBLE_WEBHOOK_URL and GROK_PEBBLE_WEBHOOK_KEY. double-click-hold uses "
            "GROK_PEBBLE_WORK_WEBHOOK_URL and GROK_PEBBLE_WORK_WEBHOOK_KEY. Neither pair "
            "has a default. Any other gesture is rejected. A missing personal webhook "
            "returns 200 accepted with code webhook_not_configured. A missing work "
            "webhook returns 200 accepted with code work_webhook_not_configured and is "
            "not sent to the personal webhook. An empty speech-to-text result returns 200 accepted with "
            "code empty_transcript and is not forwarded. Only "
            "allowlisted fields and the ring_id are forwarded. Raw audio is archived "
            "permanently on this host, keyed by the ring whose token signed the request. "
            "Event timestamps must be within five minutes of the server clock, and the "
            "request body is limited to 9 MiB. "
            f"The phone posts to {PEBBLE_PHONE_URL} with Authorization: Bearer $PEBBLE_RING_TOKEN or a PEBBLE_RING_TOKENS entry. "
            "This route is HTTP-only. It is not a HomelabFunctionsClient method or an MCP tool."
        ),
        domain="Pebble",
        auth_scheme="pebbleRingAuth",
        auth_env="PEBBLE_RING_TOKEN",
        exclusion_reason=_PEBBLE_EXCLUSION,
        errors=(
            AccessError("400", "Invalid request"),
            AccessError("401", "Missing or invalid pebble token"),
            AccessError("409", "Another request is processing this event id"),
            AccessError("413", "Pebble request or audio payload is too large"),
            AccessError("415", "Unsupported media type"),
            AccessError("502", "Transcription or webhook forwarding failed"),
            AccessError("503", "Pebble relay is not configured"),
            AccessError("504", "Timed out during transcription or webhook forwarding"),
        ),
    ),
)


def _assert_http_only_disjoint() -> None:
    registry_ids = {operation.operation_id for operation in ACCESS_VECTOR}
    registry_routes = {(operation.method, operation.path) for operation in ACCESS_VECTOR}
    seen: set[str] = set()
    for operation in HTTP_ONLY_OPERATIONS:
        if operation.operation_id in seen:
            raise ValueError(f"Duplicate HTTP-only operation_id {operation.operation_id}")
        seen.add(operation.operation_id)
        if operation.operation_id in registry_ids:
            raise ValueError(f"{operation.operation_id} cannot be both registry and HTTP-only")
        if (operation.method, operation.path) in registry_routes:
            raise ValueError(f"HTTP-only route collides with ACCESS_VECTOR: {operation.path}")


_assert_http_only_disjoint()
