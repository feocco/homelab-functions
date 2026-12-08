from __future__ import annotations

import asyncio
import logging
import os
import unittest
from pathlib import Path
from typing import Any, Self, cast
from unittest.mock import patch

from aiohttp import ClientConnectorError, ClientWebSocketResponse
from aiohttp.client_reqrep import ConnectionKey
from homelab.action_recorder import NotificationActionRecorder
from homelab.home_assistant import (
    HomeAssistantConfig,
    HomeAssistantError,
    HomeAssistantWebSocketClient,
    websocket_url,
)
from homelab.notification_ledger import NotificationLedger


class NotificationActionRecorderTests(unittest.TestCase):
    def test_records_mobile_notification_action_event(self):
        from homelab.action_recorder import record_notification_action_event

        with self.subTest("synthetic mobile action is attached to latest matching notification"):
            from pathlib import Path
            from tempfile import TemporaryDirectory

            with TemporaryDirectory() as tmpdir:
                ledger = NotificationLedger(str(Path(tmpdir) / "notifications.sqlite3"))
                notification = ledger.record_sent(
                    {
                        "title": "Updates available",
                        "message": "One update needs review.",
                        "tag": "hass-janitor-update-confirm",
                        "group": "hass-janitor",
                    },
                    {"title": "Updates available", "message": "One update needs review."},
                    ha_context_id="context-123",
                )

                result = record_notification_action_event(
                    ledger,
                    {
                        "event_type": "mobile_app_notification_action",
                        "data": {
                            "action": "HASS_JANITOR_CONFIRM_UPDATE::token",
                            "tag": "hass-janitor-update-confirm",
                            "group": "hass-janitor",
                            "sourceDeviceName": "Pixel",
                        },
                    },
                )

                record = ledger.get_notification(notification["id"])

        assert result is not None
        assert record is not None
        self.assertEqual(result["status"], "recorded")
        self.assertEqual(result["notification_id"], notification["id"])
        self.assertEqual(record["status"], "responded")
        self.assertEqual(record["actions"][0]["action"], "HASS_JANITOR_CONFIRM_UPDATE::token")
        self.assertEqual(record["actions"][0]["event"]["sourceDeviceName"], "Pixel")


class HomeAssistantHelperTests(unittest.TestCase):
    def test_builds_websocket_url(self):
        self.assertEqual(
            websocket_url("https://example.ui.nabu.casa"),
            "wss://example.ui.nabu.casa/api/websocket",
        )
        self.assertEqual(
            websocket_url("http://homeassistant.local:8123"),
            "ws://homeassistant.local:8123/api/websocket",
        )
        self.assertEqual(
            websocket_url("wss://example.ui.nabu.casa/api/websocket"),
            "wss://example.ui.nabu.casa/api/websocket",
        )

    def test_rejects_unsupported_url_scheme(self):
        with self.assertRaisesRegex(HomeAssistantError, "HA_URL"):
            websocket_url("ftp://example")

    def test_config_from_env_requires_home_assistant_values(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(HomeAssistantError, "HA_URL, HA_LONG_LIVED_TOKEN"),
        ):
            HomeAssistantConfig.from_env()

    def test_config_from_env_reads_home_assistant_values(self):
        with patch.dict(
            os.environ,
            {
                "HA_URL": "https://example.ui.nabu.casa",
                "HA_LONG_LIVED_TOKEN": "token",
                "HA_REQUEST_TIMEOUT_SECONDS": "12.5",
            },
            clear=True,
        ):
            config = HomeAssistantConfig.from_env()

        self.assertEqual(config.ha_url, "https://example.ui.nabu.casa")
        self.assertEqual(config.ha_long_lived_token, "token")
        self.assertEqual(config.request_timeout_seconds, 12.5)

    def test_websocket_client_exposes_wait_closed(self):
        client = HomeAssistantWebSocketClient(
            HomeAssistantConfig(
                ha_url="https://example.ui.nabu.casa",
                ha_long_lived_token="token",
            )
        )

        self.assertTrue(callable(client.wait_closed))


class FakeSession:
    def __init__(self, websocket=None, error=None, **kwargs):
        self.websocket = websocket
        self.error = error
        self.closed = False

    async def ws_connect(self, url):
        if self.error:
            raise self.error
        return self.websocket

    async def close(self):
        self.closed = True


class FakeWebSocket:
    def __init__(self, messages):
        self.messages = list(messages)
        self.sent = []
        self.closed = False

    async def receive_json(self):
        return self.messages.pop(0)

    async def send_json(self, payload):
        self.sent.append(payload)

    async def close(self):
        self.closed = True


class HomeAssistantWebSocketClientTests(unittest.IsolatedAsyncioTestCase):
    def make_client(self):
        return HomeAssistantWebSocketClient(
            HomeAssistantConfig(
                ha_url="https://example.ui.nabu.casa",
                ha_long_lived_token="token",
            )
        )

    async def test_connect_closes_session_when_websocket_connect_fails(self):
        session = FakeSession(error=RuntimeError("connect failed"))
        client = self.make_client()

        with (
            patch("homelab.home_assistant.ClientSession", return_value=session) as session_cls,
            self.assertRaisesRegex(RuntimeError, "connect failed"),
        ):
            await client.connect()

        timeout = session_cls.call_args.kwargs["timeout"]
        self.assertEqual(timeout.total, client.config.request_timeout_seconds)
        self.assertEqual(timeout.connect, client.config.request_timeout_seconds)
        self.assertEqual(timeout.sock_connect, client.config.request_timeout_seconds)
        self.assertTrue(session.closed)
        self.assertIsNone(client._session)
        self.assertIsNone(client._ws)

    async def test_connect_closes_websocket_and_session_when_auth_fails(self):
        websocket = FakeWebSocket(
            [
                {"type": "auth_required"},
                {"type": "auth_invalid", "message": "bad token"},
            ]
        )
        session = FakeSession(websocket=websocket)
        client = self.make_client()

        with (
            patch("homelab.home_assistant.ClientSession", return_value=session),
            self.assertRaisesRegex(HomeAssistantError, "bad token"),
        ):
            await client.connect()

        self.assertTrue(websocket.closed)
        self.assertTrue(session.closed)
        self.assertIsNone(client._session)
        self.assertIsNone(client._ws)

    async def test_event_handler_can_make_request_on_same_websocket(self):
        websocket = FakeWebSocket([])
        client = self.make_client()
        client._ws = cast(ClientWebSocketResponse, websocket)
        handler_results = []

        async def handler(_event):
            handler_results.append(
                await client.call_service("script", "turn_on", {"entity_id": "script.test"})
            )

        client.add_event_handler(handler)

        client._dispatch_event({"event_type": "mobile_app_notification_action"})
        while not websocket.sent:
            await asyncio.sleep(0)
        client._finish_pending({"type": "result", "id": 1, "success": True, "result": {"ok": True}})
        await asyncio.gather(*client._event_tasks)

        self.assertEqual(handler_results, [{"ok": True}])
        self.assertIn(
            {
                "id": 1,
                "type": "call_service",
                "domain": "script",
                "service": "turn_on",
                "service_data": {"entity_id": "script.test"},
            },
            websocket.sent,
        )

    async def test_pending_result_matches_an_int_id_and_ignores_a_string_id(self):
        client = self.make_client()
        future = asyncio.get_running_loop().create_future()
        client._pending[1] = future

        client._finish_pending({"id": "1", "success": True, "result": {"ok": False}})

        self.assertFalse(future.done())
        self.assertIs(client._pending[1], future)
        client._finish_pending({"id": 1, "success": True, "result": {"ok": True}})
        self.assertEqual(
            await future,
            {"id": 1, "success": True, "result": {"ok": True}},
        )


HOST = "sensitive-host"
TOKEN = "sensitive-token"


def connector_error() -> ClientConnectorError:
    key = ConnectionKey(
        host=HOST,
        port=8123,
        is_ssl=True,
        ssl=True,
        proxy=None,
        proxy_auth=None,
        proxy_headers_hash=None,
    )
    return ClientConnectorError(key, OSError(111, f"Connect call failed token={TOKEN}"))


class ScriptedHomeAssistant:
    """Context-manager double for the action recorder reconnect loop."""

    def __init__(self, *, fail: set[int], hang: set[int], stop_at: int) -> None:
        self.fail = fail
        self.hang = hang
        self.stop_at = stop_at
        self.attempts = 0
        self.subscribed = 0
        self.exited = 0

    def factory(self, _config: HomeAssistantConfig) -> ScriptedHomeAssistant:
        self.attempts += 1
        return self

    async def __aenter__(self) -> Self:
        if self.attempts in self.hang:
            await asyncio.Future()
        if self.attempts in self.fail:
            raise connector_error()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.exited += 1

    def add_event_handler(self, _handler: object) -> None:
        return None

    async def subscribe_events(self, _event_type: str) -> None:
        self.subscribed += 1

    async def wait_closed(self) -> None:
        if self.attempts >= self.stop_at:
            raise asyncio.CancelledError


class NotificationActionRecorderReconnectTests(unittest.IsolatedAsyncioTestCase):
    def recorder(
        self,
        script: ScriptedHomeAssistant,
        *,
        initial: float,
        cap: float,
        timeout: float,
        pauses: list[tuple[float, bool, str]],
    ) -> NotificationActionRecorder:
        async def sleep(seconds: float) -> None:
            pauses.append((seconds, recorder.connected, recorder.last_error))

        recorder = NotificationActionRecorder(
            cast(NotificationLedger, object()),
            HomeAssistantConfig(
                ha_url="https://ha.invalid",
                ha_long_lived_token="not-a-real-token",
                request_timeout_seconds=timeout,
            ),
            client_factory=cast(Any, script.factory),
            reconnect_delay_seconds=initial,
            reconnect_max_delay_seconds=cap,
            sleep=sleep,
        )
        return recorder

    async def test_failed_connect_schedules_another_attempt_without_error_per_retry(self):
        script = ScriptedHomeAssistant(fail={1, 2, 4}, hang=set(), stop_at=5)
        pauses: list[tuple[float, bool, str]] = []
        recorder = self.recorder(script, initial=0.5, cap=1.0, timeout=30, pauses=pauses)

        with (
            self.assertNoLogs("asyncio", level="ERROR"),
            self.assertLogs("homelab.action_recorder", level="DEBUG") as logs,
            self.assertRaises(asyncio.CancelledError),
        ):
            await recorder.run_forever()

        self.assertEqual(script.attempts, 5)
        self.assertEqual(script.subscribed, 2)
        self.assertEqual(
            pauses,
            [
                (0.5, False, "connect_failed"),
                (1.0, False, "connect_failed"),
                (0.5, False, "connect_failed"),
            ],
        )
        self.assertEqual(recorder.last_error, "")
        self.assertFalse(recorder.connected)
        warnings = [record for record in logs.records if record.levelno == logging.WARNING]
        errors = [record for record in logs.records if record.levelno >= logging.ERROR]
        self.assertEqual(len(warnings), 2)
        self.assertEqual(errors, [])
        rendered = " ".join(record.getMessage() for record in logs.records)
        self.assertNotIn(HOST, rendered)
        self.assertNotIn(TOKEN, rendered)
        self.assertNotIn(HOST, recorder.last_error)
        for record in logs.records:
            self.assertIsNone(record.exc_info)
        self.assertIn("connect_failed", warnings[0].getMessage())
        self.assertNotIn("ERROR", warnings[0].getMessage())

    async def test_hung_connect_schedules_another_attempt_and_recovers(self):
        script = ScriptedHomeAssistant(fail=set(), hang={1}, stop_at=2)
        pauses: list[tuple[float, bool, str]] = []
        recorder = self.recorder(script, initial=0.25, cap=0.25, timeout=0.05, pauses=pauses)

        with (
            self.assertNoLogs("asyncio", level="ERROR"),
            self.assertLogs("homelab.action_recorder", level="WARNING") as logs,
            self.assertRaises(asyncio.CancelledError),
        ):
            await recorder.run_forever()

        self.assertEqual(script.attempts, 2)
        self.assertEqual(script.subscribed, 1)
        self.assertEqual(pauses, [(0.25, False, "connect_failed")])
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].levelno, logging.WARNING)
        self.assertNotIn(HOST, logs.records[0].getMessage())


class SingleHomeAssistantClientTests(unittest.IsolatedAsyncioTestCase):
    def test_only_the_shared_client_opens_a_websocket(self):
        root = Path(__file__).resolve().parents[1] / "homelab"
        offenders = []
        for path in sorted(root.glob("*.py")):
            if path.name == "home_assistant.py":
                continue
            text = path.read_text(encoding="utf-8")
            if ".ws_connect(" in text or "def websocket_url(" in text:
                offenders.append(path.name)
        self.assertEqual(
            offenders,
            [],
            "Open Home Assistant sockets only in "
            "homelab.home_assistant.HomeAssistantWebSocketClient. "
            "A second ws_connect missed the sock_connect timeout (commit 0a606a1).",
        )

    async def test_notify_client_uses_the_shared_handshake_timeout(self):
        from homelab.server import Config, HomeAssistantClient

        config = Config(
            ha_url="https://ha.example",
            ha_long_lived_token="token",
            ha_notify_joe_service="notify.mobile_app_pixel",
            ha_notify_jess_service="notify.mobile_app_jess",
            homelab_functions_token="broker",
            request_timeout_seconds=4.5,
        )
        session = FakeSession(error=RuntimeError("connect failed"))
        with (
            patch("homelab.home_assistant.ClientSession", return_value=session) as session_cls,
            self.assertRaisesRegex(RuntimeError, "connect failed"),
        ):
            await HomeAssistantClient(config).call_service(
                "notify",
                "mobile_app_pixel",
                {"message": "hi"},
            )

        timeout = session_cls.call_args.kwargs["timeout"]
        self.assertEqual(timeout.total, 4.5)
        self.assertEqual(timeout.connect, 4.5)
        self.assertEqual(timeout.sock_connect, 4.5)
        self.assertTrue(session.closed)
