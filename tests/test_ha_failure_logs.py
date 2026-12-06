"""Home Assistant failure logs use reason codes, never exception text."""

from __future__ import annotations

import ast
import logging
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from aiohttp.test_utils import AioHTTPTestCase
from homelab.server import (
    Config,
    HomeAssistantClient,
    HomeAssistantError,
    _acknowledge_approval,
    create_app,
)

HOST = "ha.internal"
CONNECTOR = f"Cannot connect to host {HOST}:8123 ssl:default"
LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}


def exception_embedding_logs(source: str) -> list[int]:
    """Lines that pass an exception into a log call.

    Log ``failure_reason(exc)`` instead. Connector messages embed the
    Home Assistant host, and scraped logs treat that text as an incident.
    """

    tree = ast.parse(source)
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        receiver = node.func.value
        if not isinstance(receiver, ast.Name) or receiver.id not in {"LOGGER", "logger"}:
            continue
        if node.func.attr not in LOG_METHODS:
            continue
        if node.func.attr == "exception":
            lines.append(node.lineno)
            continue
        for arg in node.args[1:]:
            if isinstance(arg, ast.Name) and arg.id == "exc":
                lines.append(node.lineno)
        for keyword in node.keywords:
            if keyword.arg == "exc_info":
                lines.append(node.lineno)
    return lines


def _assert_reason_code(testcase: unittest.TestCase, records: list[logging.LogRecord]) -> None:
    rendered = " ".join(record.getMessage() for record in records)
    testcase.assertNotIn(HOST, rendered)
    testcase.assertIn("home_assistant_unavailable", rendered)
    for record in records:
        testcase.assertIsNone(record.exc_info)


class ExceptionEmbeddingLogTests(unittest.TestCase):
    def test_log_calls_do_not_embed_exceptions(self):
        root = Path(__file__).resolve().parents[1] / "homelab"
        found: list[str] = []
        for path in sorted(root.glob("*.py")):
            for line in exception_embedding_logs(path.read_text(encoding="utf-8")):
                found.append(f"{path.name}:{line}")
        self.assertEqual(
            found,
            [],
            "Log failure_reason(exc), not the exception. Connector errors embed "
            "the Home Assistant host. Do not pass exc to a logger or set exc_info.",
        )


class _Boom:
    async def send_notification(self, service_data: dict[str, Any], *, notify_service: str) -> str:
        raise HomeAssistantError(CONNECTOR)


def _config(tmp: str) -> Config:
    root = Path(tmp)
    catalog = root / "catalog.json"
    targets = root / "targets.json"
    catalog.write_text('{"schema":"homelab-service-catalog.v1","services":[]}', encoding="utf-8")
    targets.write_text(
        '{"schema":"homelab-smoke-signal-targets.v1","targets":[]}',
        encoding="utf-8",
    )
    return Config(
        ha_url=f"https://{HOST}",
        ha_long_lived_token="ha-token",
        ha_notify_joe_service="notify.mobile_app_pixel",
        ha_notify_jess_service="notify.mobile_app_jess",
        homelab_functions_token="broker-token",
        homelab_catalog_path=str(catalog),
        homelab_smoke_signal_targets_path=str(targets),
        notification_ledger_path=str(root / "notifications.sqlite3"),
        notification_action_recorder_enabled=False,
        pebble_ledger_path=str(root / "pebble.sqlite3"),
        pebble_audio_dir=str(root / "audio"),
    )


class HomeAssistantFailureLogTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmpdir = TemporaryDirectory()
        return create_app(
            _config(self.tmpdir.name),
            ha_client=cast(HomeAssistantClient, _Boom()),
        )

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.tmpdir.cleanup()

    async def test_notify_failure_logs_a_reason_code(self):
        with self.assertLogs("homelab-functions", level="WARNING") as captured:
            response = await self.client.request(
                "POST",
                "/v1/notify/joe",
                json={"title": "Ping", "message": "Now"},
                headers={"Authorization": "Bearer broker-token"},
            )
        body = await response.json()
        self.assertEqual(response.status, 502)
        self.assertEqual(body["error"]["code"], "ha_error")
        self.assertIn(HOST, body["error"]["detail"])
        _assert_reason_code(self, captured.records)

    async def test_credit_failure_logs_a_reason_code(self):
        with self.assertLogs("homelab-functions", level="WARNING") as captured:
            response = await self.client.request(
                "POST",
                "/v1/credits/report",
                json={
                    "provider": "xai",
                    "service": "pirate-radio",
                    "kind": "error",
                    "status": 403,
                    "body": "used all available credits",
                    "observed_at": "2026-11-20T15:04:00+00:00",
                },
                headers={"Authorization": "Bearer broker-token"},
            )
        self.assertEqual(response.status, 502)
        _assert_reason_code(self, captured.records)

    async def test_approval_replacement_logs_a_reason_code(self):
        with self.assertLogs("homelab-functions", level="WARNING") as captured:
            await _acknowledge_approval(
                self.app,
                {
                    "tag": "approve-1",
                    "title": "Merge",
                    "url": "https://example.test/pull/1",
                    "payload": {"notify_service": "notify.mobile_app_pixel"},
                },
            )
        _assert_reason_code(self, captured.records)
