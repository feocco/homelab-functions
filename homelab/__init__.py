"""Lazy public exports.

Package import stays free of aiohttp so `python -m homelab.mcp_server` can run
on a system Python that has not installed the HTTP server dependencies.
"""

from __future__ import annotations

import importlib
from typing import Any


_EXPORTS = {
    "HomeAssistantConfig": ("homelab.home_assistant", "HomeAssistantConfig"),
    "HomeAssistantError": ("homelab.home_assistant", "HomeAssistantError"),
    "HomeAssistantWebSocketClient": ("homelab.home_assistant", "HomeAssistantWebSocketClient"),
    "HomelabFunctionsClient": ("homelab.client", "HomelabFunctionsClient"),
    "HomelabFunctionsError": ("homelab.client", "HomelabFunctionsError"),
    "NotificationActionRouter": ("homelab.notification_actions", "NotificationActionRouter"),
    "get_camera_image": ("homelab.client", "get_camera_image"),
    "get_camera_snapshot": ("homelab.client", "get_camera_snapshot"),
    "get_credit_status": ("homelab.client", "get_credit_status"),
    "get_feedback": ("homelab.client", "get_feedback"),
    "get_service_catalog": ("homelab.client", "get_service_catalog"),
    "get_smoke_signal_targets": ("homelab.client", "get_smoke_signal_targets"),
    "get_workflow_report": ("homelab.client", "get_workflow_report"),
    "house_signal": ("homelab.client", "house_signal"),
    "list_feedback": ("homelab.client", "list_feedback"),
    "list_notifications": ("homelab.client", "list_notifications"),
    "list_vision_checks": ("homelab.client", "list_vision_checks"),
    "list_workflow_reports": ("homelab.client", "list_workflow_reports"),
    "notify_jess": ("homelab.client", "notify_jess"),
    "notify_joe": ("homelab.client", "notify_joe"),
    "post_pr_review": ("homelab.client", "post_pr_review"),
    "post_status_update": ("homelab.client", "post_status_update"),
    "record_feedback_action": ("homelab.client", "record_feedback_action"),
    "record_notification_action": ("homelab.client", "record_notification_action"),
    "record_workflow_report": ("homelab.client", "record_workflow_report"),
    "report_credit": ("homelab.client", "report_credit"),
    "run_vision_check": ("homelab.client", "run_vision_check"),
    "send_catchup": ("homelab.client", "send_catchup"),
    "submit_feedback": ("homelab.client", "submit_feedback"),
    "workflow_report_button": ("homelab.client", "workflow_report_button"),
    "websocket_url": ("homelab.home_assistant", "websocket_url"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module_name, attr = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(importlib.import_module(module_name), attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
