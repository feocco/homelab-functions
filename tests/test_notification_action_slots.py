"""A client payload with <=2 buttons is always accepted.
The Home Assistant payload has <=3 actions.
A request that cannot fit fails before sending, and the error names the limit.
"""

import json
from typing import Any
from urllib.request import Request

from homelab.client import HomelabFunctionsClient
from homelab.feedback import apply_notification_actions
from homelab.server import ValidationError, build_service_data, validate_notification_payload
from hypothesis import assume, given, settings
from hypothesis import strategies as st


def attached_reply(feedback: bool | None, button_count: int) -> bool | None:
    """Return None when more than 3 caller buttons cannot fit.

    Return False when feedback is False and button_count <= 3.
    Return True when feedback is True and button_count <= 2.
    Return None when feedback is True and button_count == 3.
    Return True when feedback is None and button_count <= 2.
    Return False when feedback is None and button_count == 3, because the
    server keeps 3 caller buttons by dropping Feedback.
    """
    if button_count > 3:
        return None
    if feedback is False:
        return False
    if feedback is True:
        if button_count <= 2:
            return True
        return None
    return button_count <= 2


class RecordingClient(HomelabFunctionsClient):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:8091", token="property-test")
        self.captured: Request | None = None

    def _read_response(self, request: Request) -> dict[str, Any]:
        self.captured = request
        return {}


@given(
    button_count=st.integers(min_value=0, max_value=5),
    feedback=st.sampled_from([None, False, True]),
    default_reply=st.booleans(),
    recipient=st.sampled_from(["joe", "jess"]),
)
@settings(database=None, deadline=None, derandomize=True, max_examples=100)
def test_notification_action_slots(
    button_count: int,
    feedback: bool | None,
    default_reply: bool,
    recipient: str,
) -> None:
    attached = attached_reply(feedback, button_count)
    if attached is not None:
        assume(default_reply == attached)

    client = RecordingClient()
    arguments: dict[str, Any] = {}
    if button_count:
        arguments["buttons"] = [
            {"title": f"B{i}", "action": f"ACT_{i}"} for i in range(button_count)
        ]
    if feedback is not None:
        arguments["feedback"] = feedback
    if recipient == "joe":
        client.notify_joe("Title", "Body", **arguments)
    else:
        client.notify_jess("Title", "Body", **arguments)

    captured = client.captured
    assert captured is not None
    body = captured.data
    assert isinstance(body, bytes)
    assert captured.full_url == f"http://127.0.0.1:8091/v1/notify/{recipient}"
    payload = json.loads(body)
    client_buttons = payload.get("buttons") or []

    try:
        validated = validate_notification_payload(payload)
    except ValidationError as exc:
        assert attached is None, payload
        assert len(client_buttons) > 2
        assert "3" in str(exc)
        return

    notified = apply_notification_actions(validated, 1)
    service_data = build_service_data(notified)
    actions = service_data["data"].get("actions", [])
    feedback_present = any(action.get("title") == "Feedback" for action in actions)
    assert len(client_buttons) <= 2 or attached is False
    assert len(actions) <= 3
    assert feedback_present == default_reply == attached
