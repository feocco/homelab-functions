from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .access import ACCESS_VECTOR


DEFAULT_FUNCTIONS_URL = "http://127.0.0.1:8091"
WORKFLOW_REPORT_ACTION_PREFIX = "WORKFLOW_REPORT"
_BODY_METHODS = {"POST", "PUT", "PATCH"}


class HomelabFunctionsError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.detail = detail


class HomelabFunctionsClient:
    """Synchronous client for protected homelab-functions actions.

    Pass the service URL, bearer token, and timeout to the constructor, then
    call the method for the action you need.

    ```python
    from homelab import HomelabFunctionsClient

    client = HomelabFunctionsClient(
        "http://127.0.0.1:8091",
        token="replace_me",
        timeout=10,
    )
    client.notify_joe("Plant status", "Ficus needs water.")
    ```
    """

    def __init__(
        self,
        service_url: str | None = None,
        token: str | None = None,
        timeout: float = 10,
    ) -> None:
        resolved_url = service_url or os.environ.get("HOMELAB_FUNCTIONS_URL") or DEFAULT_FUNCTIONS_URL
        resolved_token = token if token is not None else os.environ.get("HOMELAB_FUNCTIONS_TOKEN")
        self.service_url = resolved_url.rstrip("/")
        self.token = resolved_token or ""
        self.timeout = timeout

    def notify_joe(
        self,
        title: str,
        message: str,
        *,
        tag: str | None = None,
        group: str | None = None,
        url: str | None = None,
        buttons: list[dict[str, Any]] | None = None,
        feedback: bool | None = None,
        approval: bool | None = None,
        source_bot: str | None = None,
    ) -> dict[str, Any]:
        """Send a mobile notification to Joe."""

        arguments: dict[str, Any] = {
            "title": title,
            "message": message,
            "tag": tag,
            "group": group,
            "url": url,
            "buttons": buttons,
            "approval": approval,
            "source_bot": source_bot,
        }
        if feedback is not None:
            arguments["feedback"] = feedback
        return self.call("notify_joe", arguments)

    def notify_jess(
        self,
        title: str,
        message: str,
        *,
        tag: str | None = None,
        group: str | None = None,
        url: str | None = None,
        buttons: list[dict[str, Any]] | None = None,
        feedback: bool | None = None,
        approval: bool | None = None,
        source_bot: str | None = None,
    ) -> dict[str, Any]:
        """Send a mobile notification to Jess."""

        arguments: dict[str, Any] = {
            "title": title,
            "message": message,
            "tag": tag,
            "group": group,
            "url": url,
            "buttons": buttons,
            "approval": approval,
            "source_bot": source_bot,
        }
        if feedback is not None:
            arguments["feedback"] = feedback
        return self.call("notify_jess", arguments)

    def list_notifications(
        self,
        *,
        limit: int = ACCESS_VECTOR.get("list_notifications").parameter("limit").default,
        group: str | None = None,
        tag: str | None = None,
    ) -> dict[str, Any]:
        """List notification records from the shared ledger."""

        return self.call(
            "list_notifications",
            {"limit": limit, "group": group, "tag": tag},
        )

    def record_notification_action(
        self,
        action: str,
        *,
        tag: str | None = None,
        group: str | None = None,
        reply_text: str | None = None,
        event: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a mobile notification action against the latest matching notification."""

        return self.call(
            "record_notification_action",
            {
                "action": action,
                "tag": tag,
                "group": group,
                "reply_text": reply_text,
                "event": event,
            },
        )

    def submit_feedback(
        self,
        text: str,
        kind: str,
        service: str,
        surface: str | None = None,
        page: str | None = None,
        route: str | None = None,
        item_id: str | None = None,
        notification_id: int | None = None,
        app_version: str | None = None,
        app_commit: str | None = None,
        user_agent: str | None = None,
        attachment_ref: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record free-text feedback from a notification, UI, or voice client."""

        return self.call(
            "submit_feedback",
            {
                "text": text,
                "kind": kind,
                "service": service,
                "surface": surface,
                "page": page,
                "route": route,
                "item_id": item_id,
                "notification_id": notification_id,
                "app_version": app_version,
                "app_commit": app_commit,
                "user_agent": user_agent,
                "attachment_ref": attachment_ref,
                "idempotency_key": idempotency_key,
            },
        )

    def list_feedback(
        self,
        *,
        limit: int = ACCESS_VECTOR.get("list_feedback").parameter("limit").default,
        kind: str | None = None,
        service: str | None = None,
        notification_id: int | None = None,
    ) -> dict[str, Any]:
        """List feedback records with delivery status and actions."""

        return self.call(
            "list_feedback",
            {
                "limit": limit,
                "kind": kind,
                "service": service,
                "notification_id": notification_id,
            },
        )

    def get_feedback(self, feedback_id: int) -> dict[str, Any]:
        """Get one feedback record with delivery status and actions."""

        return self.call("get_feedback", {"feedback_id": feedback_id})

    def record_feedback_action(
        self,
        feedback_id: int,
        action: str,
        url: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Record a triage action for one feedback record."""

        return self.call(
            "record_feedback_action",
            {
                "feedback_id": feedback_id,
                "action": action,
                "url": url,
                "note": note,
            },
        )

    def get_service_catalog(self) -> dict[str, Any]:
        """Return the service catalog JSON generated by homelab-config."""

        return self.call("get_service_catalog")

    def get_smoke_signal_targets(self) -> dict[str, Any]:
        """Return the Smoke Signal target list generated by homelab-config."""

        return self.call("get_smoke_signal_targets")

    def record_workflow_report(
        self,
        workflow_slug: str,
        summary: str,
        *,
        source: str | None = None,
        notification_id: int | None = None,
        event: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a workflow report for later investigation."""

        return self.call(
            "record_workflow_report",
            {
                "workflow_slug": workflow_slug,
                "summary": summary,
                "source": source,
                "notification_id": notification_id,
                "event": event,
            },
        )

    def list_workflow_reports(
        self,
        *,
        limit: int = ACCESS_VECTOR.get("list_workflow_reports").parameter("limit").default,
        workflow: str | None = None,
    ) -> dict[str, Any]:
        """List workflow reports from the shared ledger."""

        return self.call(
            "list_workflow_reports",
            {"limit": limit, "workflow": workflow},
        )

    def get_workflow_report(self, report_id: int) -> dict[str, Any]:
        """Get one workflow report by id."""

        return self.call("get_workflow_report", {"report_id": report_id})

    def post_pr_review(
        self,
        repo: str,
        pr: int,
        commit_sha: str,
        body: str,
        comments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Post a COMMENT pull request review as the configured GitHub App."""

        return self.call(
            "post_pr_review",
            {
                "repo": repo,
                "pr": pr,
                "commit_sha": commit_sha,
                "body": body,
                "comments": comments,
            },
        )

    def post_status_update(
        self,
        text: str,
        *,
        question: str | None = None,
        question_id: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Post bot's latest status update for Joe, written to be heard."""

        return self.call(
            "post_status_update",
            {"text": text, "question": question, "question_id": question_id, "source": source},
        )

    def send_catchup(self, *, test: bool = False) -> dict[str, Any]:
        """Speak bot's latest status to Joe's phone as a tap-to-play notification."""

        return self.call("send_catchup", {"test": test})

    def report_credit(
        self,
        provider: str,
        service: str,
        kind: str,
        *,
        status: int | None = None,
        body: str | None = None,
        balance_usd: float | None = None,
        daily_burn_usd: float | None = None,
        observed_at: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Report a provider credit observation."""

        return self.call(
            "report_credit",
            {
                "provider": provider,
                "service": service,
                "kind": kind,
                "status": status,
                "body": body,
                "balance_usd": balance_usd,
                "daily_burn_usd": daily_burn_usd,
                "observed_at": observed_at,
                "dry_run": dry_run,
            },
        )

    def get_credit_status(self) -> dict[str, Any]:
        """Return the stored credit state of xAI, X, OpenAI, and Cursor."""

        return self.call("get_credit_status")

    def get_camera_snapshot(self, camera: str, *, include_image: bool = False) -> dict[str, Any]:
        """Capture and store a still image from a Home Assistant camera."""

        return self.call("get_camera_snapshot", {"camera": camera, "include_image": include_image})

    def get_camera_image(self, image_ref: str) -> dict[str, Any]:
        """Return a stored snapshot as base64 JPEG with its metadata."""

        return self.call("get_camera_image", {"image_ref": image_ref})

    def run_vision_check(self, name: str, *, image_ref: str | None = None) -> dict[str, Any]:
        """Run a named Grok vision check on a fresh or stored snapshot."""

        return self.call("run_vision_check", {"name": name, "image_ref": image_ref})

    def list_vision_checks(self, *, limit: int = 20) -> dict[str, Any]:
        """List vision checks with their policies and the most recent results."""

        return self.call("list_vision_checks", {"limit": limit})

    def house_signal(
        self,
        color: str = "blue",
        exclude: str | None = None,
    ) -> dict[str, Any]:
        """Signal house lights with one Hue grouped-light pulse."""

        return self.call("house_signal", {"color": color, "exclude": exclude})

    def call(self, operation_id: str, arguments: Mapping[str, Any] | None = None) -> Any:

        """Call one registry operation by id.

        Named methods are the usual API. This entry point is for callers that
        already have an operation id, including the MCP server.
        """

        try:
            operation = ACCESS_VECTOR.get(operation_id)
        except KeyError:
            raise HomelabFunctionsError(
                f"Unknown operation: {operation_id}",
                code="unknown_operation",
            ) from None

        if not self.token:
            raise HomelabFunctionsError(
                "HOMELAB_FUNCTIONS_TOKEN is required to call homelab-functions",
                code="missing_client_token",
            )

        supplied = dict(arguments or {})
        unknown = sorted(set(supplied) - {parameter.name for parameter in operation.parameters})
        if unknown:
            raise HomelabFunctionsError(
                f"Unknown arguments: {', '.join(unknown)}",
                code="unknown_argument",
            )

        body: dict[str, Any] = {}
        query: list[tuple[str, str]] = []
        path_values: dict[str, str] = {}
        for parameter in operation.parameters:
            if parameter.name in supplied and supplied[parameter.name] is not None:
                value = supplied[parameter.name]
            elif parameter.required:
                raise HomelabFunctionsError(
                    f"{parameter.name} is required",
                    code="missing_argument",
                    detail=parameter.name,
                )
            elif parameter.has_default():
                value = parameter.default
            else:
                continue
            if parameter.location == "body":
                body[parameter.name] = value
            elif parameter.location == "query":
                query.append((parameter.name, str(value)))
            else:
                path_values[parameter.name] = str(value)

        rendered = operation.path
        for name, value in path_values.items():
            needle = "{" + name + "}"
            if needle not in rendered:
                raise HomelabFunctionsError(
                    f"Path template for {operation.operation_id} has no {needle}",
                    code="invalid_path",
                    detail=name,
                )
            rendered = rendered.replace(needle, quote(value, safe=""))
        if "{" in rendered or "}" in rendered:
            raise HomelabFunctionsError(
                f"Unresolved path template for {operation.operation_id}",
                code="invalid_path",
            )

        url = f"{self.service_url}{rendered}"
        if query:
            url = f"{url}?{urlencode(query)}"
        data = json.dumps(body).encode("utf-8") if operation.method in _BODY_METHODS else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=operation.method)
        return self._read_response(request)

    def _read_response(self, request: Request) -> Any:
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            body_text = exc.read().decode("utf-8", errors="replace")
            error_payload = _parse_error_payload(body_text)
            raise HomelabFunctionsError(
                error_payload.get("message") or f"homelab-functions returned HTTP {exc.code}",
                status=exc.code,
                code=error_payload.get("code"),
                detail=error_payload.get("detail"),
            ) from exc
        except URLError as exc:
            raise HomelabFunctionsError(
                f"Could not reach homelab-functions at {self.service_url}: {exc.reason}",
                code="service_unreachable",
            ) from exc
        except TimeoutError as exc:
            raise HomelabFunctionsError(
                f"Timed out calling homelab-functions at {self.service_url}",
                code="service_timeout",
            ) from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HomelabFunctionsError(
                "homelab-functions returned a non-JSON response",
                code="invalid_response",
            ) from exc


def workflow_report_button(workflow_slug: str) -> dict[str, str]:
    """Return a standard Home Assistant text-input button for workflow reports."""

    slug = workflow_slug.strip()
    if not slug:
        raise ValueError("workflow_slug is required")
    return {
        "title": "Report",
        "action": f"{WORKFLOW_REPORT_ACTION_PREFIX}::{slug}",
        "behavior": "textInput",
        "textInputButtonTitle": "Send",
        "textInputPlaceholder": "What went wrong?",
    }


def notify_joe(
    title: str,
    message: str,
    *,
    tag: str | None = None,
    group: str | None = None,
    url: str | None = None,
    buttons: list[dict[str, Any]] | None = None,
    feedback: bool | None = None,
    approval: bool | None = None,
    source_bot: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Send a mobile notification to Joe."""

    return HomelabFunctionsClient(service_url, token, timeout).notify_joe(
        title,
        message,
        tag=tag,
        group=group,
        url=url,
        buttons=buttons,
        feedback=feedback,
        approval=approval,
        source_bot=source_bot,
    )


def notify_jess(
    title: str,
    message: str,
    *,
    tag: str | None = None,
    group: str | None = None,
    url: str | None = None,
    buttons: list[dict[str, Any]] | None = None,
    feedback: bool | None = None,
    approval: bool | None = None,
    source_bot: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Send a mobile notification to Jess."""

    return HomelabFunctionsClient(service_url, token, timeout).notify_jess(
        title,
        message,
        tag=tag,
        group=group,
        url=url,
        buttons=buttons,
        feedback=feedback,
        approval=approval,
        source_bot=source_bot,
    )


def record_notification_action(
    action: str,
    *,
    tag: str | None = None,
    group: str | None = None,
    reply_text: str | None = None,
    event: dict[str, Any] | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Record a mobile notification action against the latest matching notification."""

    return HomelabFunctionsClient(service_url, token, timeout).record_notification_action(
        action,
        tag=tag,
        group=group,
        reply_text=reply_text,
        event=event,
    )


def submit_feedback(
    text: str,
    kind: str,
    service: str,
    *,
    surface: str | None = None,
    page: str | None = None,
    route: str | None = None,
    item_id: str | None = None,
    notification_id: int | None = None,
    app_version: str | None = None,
    app_commit: str | None = None,
    user_agent: str | None = None,
    attachment_ref: str | None = None,
    idempotency_key: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Record free-text feedback from a notification, UI, or voice client."""

    return HomelabFunctionsClient(service_url, token, timeout).submit_feedback(
        text,
        kind,
        service,
        surface=surface,
        page=page,
        route=route,
        item_id=item_id,
        notification_id=notification_id,
        app_version=app_version,
        app_commit=app_commit,
        user_agent=user_agent,
        attachment_ref=attachment_ref,
        idempotency_key=idempotency_key,
    )


def list_feedback(
    *,
    limit: int = ACCESS_VECTOR.get("list_feedback").parameter("limit").default,
    kind: str | None = None,
    service: str | None = None,
    notification_id: int | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """List feedback records with delivery status and actions."""

    return HomelabFunctionsClient(service_url, token, timeout).list_feedback(
        limit=limit,
        kind=kind,
        service=service,
        notification_id=notification_id,
    )


def get_feedback(
    feedback_id: int,
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Get one feedback record with delivery status and actions."""

    return HomelabFunctionsClient(service_url, token, timeout).get_feedback(feedback_id)


def record_feedback_action(
    feedback_id: int,
    action: str,
    *,
    url: str | None = None,
    note: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Record a triage action for one feedback record."""

    return HomelabFunctionsClient(service_url, token, timeout).record_feedback_action(
        feedback_id,
        action,
        url=url,
        note=note,
    )


def record_workflow_report(
    workflow_slug: str,
    summary: str,
    *,
    source: str | None = None,
    notification_id: int | None = None,
    event: dict[str, Any] | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Record a human-submitted workflow incident for later investigation."""

    return HomelabFunctionsClient(service_url, token, timeout).record_workflow_report(
        workflow_slug,
        summary,
        source=source,
        notification_id=notification_id,
        event=event,
    )


def list_notifications(
    *,
    limit: int = ACCESS_VECTOR.get("list_notifications").parameter("limit").default,
    group: str | None = None,
    tag: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """List notification records from the shared ledger."""

    return HomelabFunctionsClient(service_url, token, timeout).list_notifications(
        limit=limit,
        group=group,
        tag=tag,
    )


def get_service_catalog(
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Return the service catalog JSON generated by homelab-config."""

    return HomelabFunctionsClient(service_url, token, timeout).get_service_catalog()


def get_smoke_signal_targets(
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Return the Smoke Signal target list generated by homelab-config."""

    return HomelabFunctionsClient(service_url, token, timeout).get_smoke_signal_targets()


def list_workflow_reports(
    *,
    limit: int = ACCESS_VECTOR.get("list_workflow_reports").parameter("limit").default,
    workflow: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """List workflow reports from the shared ledger."""

    return HomelabFunctionsClient(service_url, token, timeout).list_workflow_reports(
        limit=limit,
        workflow=workflow,
    )


def get_workflow_report(
    report_id: int,
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Get one workflow report by id."""

    return HomelabFunctionsClient(service_url, token, timeout).get_workflow_report(report_id)


def post_pr_review(
    repo: str,
    pr: int,
    commit_sha: str,
    body: str,
    comments: list[dict[str, Any]] | None = None,
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Post a COMMENT pull request review as the configured GitHub App."""

    return HomelabFunctionsClient(service_url, token, timeout).post_pr_review(
        repo,
        pr,
        commit_sha,
        body,
        comments=comments,
    )


def get_credit_status(
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Return the stored credit state of xAI, X, OpenAI, and Cursor."""

    return HomelabFunctionsClient(service_url, token, timeout).get_credit_status()


def report_credit(
    provider: str,
    service: str,
    kind: str,
    *,
    status: int | None = None,
    body: str | None = None,
    balance_usd: float | None = None,
    daily_burn_usd: float | None = None,
    observed_at: str | None = None,
    dry_run: bool = False,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Report a provider credit observation."""

    return HomelabFunctionsClient(service_url, token, timeout).report_credit(
        provider,
        service,
        kind,
        status=status,
        body=body,
        balance_usd=balance_usd,
        daily_burn_usd=daily_burn_usd,
        observed_at=observed_at,
        dry_run=dry_run,
    )


CAMERA_TIMEOUT_SECONDS = 90


def get_camera_snapshot(
    camera: str,
    *,
    include_image: bool = False,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = CAMERA_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Capture and store a still image from a Home Assistant camera."""

    return HomelabFunctionsClient(service_url, token, timeout).get_camera_snapshot(
        camera, include_image=include_image
    )


def get_camera_image(
    image_ref: str,
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Return a stored snapshot as base64 JPEG with its metadata."""

    return HomelabFunctionsClient(service_url, token, timeout).get_camera_image(image_ref)


def run_vision_check(
    name: str,
    *,
    image_ref: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = CAMERA_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run a named Grok vision check on a fresh or stored snapshot."""

    return HomelabFunctionsClient(service_url, token, timeout).run_vision_check(
        name, image_ref=image_ref
    )


def list_vision_checks(
    *,
    limit: int = 20,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """List vision checks with their policies and the most recent results."""

    return HomelabFunctionsClient(service_url, token, timeout).list_vision_checks(limit=limit)


def house_signal(
    color: str = "blue",
    exclude: str | None = None,
    *,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Signal house lights with one Hue grouped-light pulse."""

    return HomelabFunctionsClient(service_url, token, timeout).house_signal(
        color, exclude=exclude
    )


def _parse_error_payload(body: str) -> dict[str, str]:

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return {"message": body}

    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        error = payload["error"]
        return {
            "message": str(error.get("message") or ""),
            "code": str(error.get("code") or ""),
            "detail": str(error.get("detail") or ""),
        }
    if isinstance(payload, dict):
        return {"message": str(payload.get("message") or payload)}
    return {"message": str(payload)}


def post_status_update(
    text: str,
    *,
    question: str | None = None,
    question_id: str | None = None,
    source: str | None = None,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 10,
) -> dict[str, Any]:
    """Post bot's latest status update for Joe, written to be heard."""

    return HomelabFunctionsClient(service_url, token, timeout).post_status_update(
        text,
        question=question,
        question_id=question_id,
        source=source,
    )


def send_catchup(
    *,
    test: bool = False,
    service_url: str | None = None,
    token: str | None = None,
    timeout: float = 60,
) -> dict[str, Any]:
    """Speak bot's latest status to Joe's phone as a tap-to-play notification."""

    return HomelabFunctionsClient(service_url, token, timeout).send_catchup(test=test)
