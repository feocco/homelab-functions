import json
import sqlite3
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from aiohttp.test_utils import AioHTTPTestCase
from homelab.availability_tag import availability_tag
from homelab.feedback import feedback_button
from homelab.server import (
    IMMEDIATE_DELIVERY_PRIORITY,
    IMMEDIATE_DELIVERY_TTL,
    Config,
    HomeAssistantClient,
    build_service_data,
    create_app,
    split_ha_notify_service,
    validate_notification_payload,
    validate_workflow_report_payload,
)


class FakeHomeAssistantClient:
    def __init__(self):
        self.service_data = None
        self.notify_service = None
        self.calls = []

    async def send_notification(self, service_data, *, notify_service):
        self.service_data = service_data
        self.notify_service = notify_service
        self.calls.append({"service_data": service_data, "notify_service": notify_service})
        return "context-123"


class ValidationTests(unittest.TestCase):
    def test_requires_title_and_message(self):
        with self.assertRaisesRegex(ValueError, "title is required"):
            validate_notification_payload({"message": "Body"})

        with self.assertRaisesRegex(ValueError, "message is required"):
            validate_notification_payload({"title": "Title"})

    def test_limits_buttons_to_three(self):
        with self.assertRaisesRegex(ValueError, "at most 3"):
            validate_notification_payload(
                {
                    "title": "Title",
                    "message": "Body",
                    "buttons": [
                        {"title": "One"},
                        {"title": "Two"},
                        {"title": "Three"},
                        {"title": "Four"},
                    ],
                }
            )

    def test_immediate_delivery_constants_are_the_mobile_payload(self):
        self.assertEqual(IMMEDIATE_DELIVERY_TTL, 0)
        self.assertEqual(IMMEDIATE_DELIVERY_PRIORITY, "high")
        data = build_service_data(
            validate_notification_payload({"title": "Ping", "message": "Now"})
        )["data"]
        self.assertEqual(data["ttl"], 0)
        self.assertEqual(data["priority"], "high")
        self.assertEqual(data["ttl"], IMMEDIATE_DELIVERY_TTL)
        self.assertEqual(data["priority"], IMMEDIATE_DELIVERY_PRIORITY)

    def test_builds_home_assistant_mobile_payload(self):
        notification = validate_notification_payload(
            {
                "title": "Plant status",
                "message": "Ficus needs water.",
                "tag": "plant-ficus",
                "group": "plant-monitor",
                "url": "/lovelace/plants",
                "buttons": [{"title": "Open plants", "uri": "/lovelace/plants"}],
            }
        )

        self.assertEqual(
            build_service_data(notification),
            {
                "title": "Plant status",
                "message": "Ficus needs water.",
                "data": {
                    "ttl": 0,
                    "priority": "high",
                    "tag": "plant-ficus",
                    "group": "plant-monitor",
                    "url": "/lovelace/plants",
                    "clickAction": "/lovelace/plants",
                    "actions": [
                        {
                            "title": "Open plants",
                            "action": "NOTIFY_JOE_OPEN_PLANTS",
                            "uri": "/lovelace/plants",
                        }
                    ],
                },
            },
        )

    def test_builds_text_input_action_payload(self):
        notification = validate_notification_payload(
            {
                "title": "Bedtime follow-up",
                "message": "Why skipped?",
                "buttons": [
                    {
                        "title": "Reply",
                        "action": "BEDTIME_MISSED_REASON::token",
                        "behavior": "textInput",
                        "textInputButtonTitle": "Send",
                        "textInputPlaceholder": "Why didn't you use it?",
                    }
                ],
            }
        )

        self.assertEqual(
            build_service_data(notification)["data"]["actions"],
            [
                {
                    "title": "Reply",
                    "action": "BEDTIME_MISSED_REASON::token",
                    "behavior": "textInput",
                    "textInputButtonTitle": "Send",
                    "textInputPlaceholder": "Why didn't you use it?",
                }
            ],
        )

    def test_splits_notify_service(self):
        self.assertEqual(
            split_ha_notify_service("notify.mobile_app_pixel"),
            ("notify", "mobile_app_pixel"),
        )

    def test_validates_workflow_report_payload(self):
        report = validate_workflow_report_payload(
            {
                "workflow_slug": "cat-food-monitor",
                "summary": "The morning check did not run.",
                "source": "mobile-action",
                "notification_id": 12,
                "event": {"sourceDeviceName": "Pixel"},
            }
        )

        self.assertEqual(
            report,
            {
                "workflow_slug": "cat-food-monitor",
                "summary": "The morning check did not run.",
                "source": "mobile-action",
                "notification_id": 12,
                "event": {"sourceDeviceName": "Pixel"},
            },
        )

    def test_requires_workflow_report_slug_and_summary(self):
        with self.assertRaisesRegex(ValueError, "workflow_slug is required"):
            validate_workflow_report_payload({"summary": "Broken"})

        with self.assertRaisesRegex(ValueError, "summary is required"):
            validate_workflow_report_payload({"workflow_slug": "cat-food-monitor"})


class AppTests(AioHTTPTestCase):
    async def get_application(self):
        self.fake_ha = FakeHomeAssistantClient()
        self.tmpdir = TemporaryDirectory()
        self.catalog_path = Path(self.tmpdir.name) / "service-catalog.json"
        self.smoke_targets_path = Path(self.tmpdir.name) / "smoke-signal-targets.json"
        self.catalog_path.write_text(
            json.dumps(
                {
                    "schema": "homelab-service-catalog.v1",
                    "services": [{"service": "grafana", "host": "macmini", "enabled": True}],
                }
            ),
            encoding="utf-8",
        )
        self.smoke_targets_path.write_text(
            json.dumps(
                {
                    "schema": "homelab-smoke-signal-targets.v1",
                    "targets": [{"name": "Grafana", "url": "http://grafana.local/api/health"}],
                }
            ),
            encoding="utf-8",
        )
        config = Config(
            ha_url="https://example.ui.nabu.casa",
            ha_long_lived_token="ha-token",
            ha_notify_joe_service="notify.mobile_app_pixel",
            ha_notify_jess_service="notify.mobile_app_jwellz2",
            homelab_functions_token="secret",
            homelab_catalog_path=str(self.catalog_path),
            homelab_smoke_signal_targets_path=str(self.smoke_targets_path),
            notification_ledger_path=str(Path(self.tmpdir.name) / "notifications.sqlite3"),
            notification_action_recorder_enabled=False,
        )
        return create_app(config, ha_client=cast(HomeAssistantClient, self.fake_ha))

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.tmpdir.cleanup()

    async def test_health(self):
        response = await self.client.request("GET", "/health")
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["service"], "homelab-functions")

    async def test_docs_page(self):
        response = await self.client.request("GET", "/docs")
        body = await response.text()

        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        self.assertIn("homelab-functions", body)
        self.assertIn("/openapi.json", body)
        self.assertIn("/llms.txt", body)
        self.assertIn("Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN", body)
        self.assertIn("does not store tokens", body)

    async def test_openapi_document(self):
        response = await self.client.request("GET", "/openapi.json")
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["openapi"], "3.1.0")
        self.assertEqual(payload["info"]["title"], "homelab-functions")
        self.assertIn("/health", payload["paths"])
        self.assertIn("/v1/notify/joe", payload["paths"])
        self.assertIn("/v1/catalog/services", payload["paths"])
        self.assertIn("/v1/catalog/smoke-signal-targets", payload["paths"])
        self.assertIn("/v1/workflow-reports/{report_id}", payload["paths"])
        self.assertEqual(
            payload["paths"]["/v1/notify/joe"]["post"]["security"],
            [{"bearerAuth": []}],
        )
        self.assertIn("bearerAuth", payload["components"]["securitySchemes"])

    async def test_llms_txt(self):
        from homelab.docs_page import render_llms_txt

        response = await self.client.request("GET", "/llms.txt")
        body = await response.text()

        self.assertEqual(response.status, 200)
        self.assertIn("text/markdown", response.headers["Content-Type"])
        self.assertEqual(body, render_llms_txt())
        self.assertIn("notify_joe", body)

    async def test_catalog_services_requires_bearer_token(self):
        response = await self.client.request("GET", "/v1/catalog/services")
        payload = await response.json()

        self.assertEqual(response.status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")

    async def test_catalog_services_returns_generated_catalog(self):
        response = await self.client.request(
            "GET",
            "/v1/catalog/services",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["schema"], "homelab-service-catalog.v1")
        self.assertEqual(payload["services"][0]["service"], "grafana")

    async def test_smoke_signal_targets_returns_generated_targets(self):
        response = await self.client.request(
            "GET",
            "/v1/catalog/smoke-signal-targets",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["schema"], "homelab-smoke-signal-targets.v1")
        self.assertEqual(payload["targets"][0]["name"], "Grafana")

    async def test_catalog_response_handles_missing_file(self):
        self.catalog_path.unlink()

        response = await self.client.request(
            "GET",
            "/v1/catalog/services",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 503)
        self.assertEqual(payload["error"]["code"], "catalog_unavailable")

    async def test_catalog_response_handles_malformed_json(self):
        self.smoke_targets_path.write_text("{not-json", encoding="utf-8")

        response = await self.client.request(
            "GET",
            "/v1/catalog/smoke-signal-targets",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 503)
        self.assertEqual(payload["error"]["code"], "catalog_unavailable")

    async def test_notify_requires_bearer_token(self):
        response = await self.client.request(
            "POST",
            "/v1/notify/joe",
            json={"title": "Title", "message": "Body"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")

    async def test_notify_calls_home_assistant_client(self):
        response = await self.client.request(
            "POST",
            "/v1/notify/joe",
            headers={"Authorization": "Bearer secret"},
            json={"title": "Title", "message": "Body", "tag": "test"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["status"], "sent")
        self.assertEqual(payload["ha_context_id"], "context-123")
        self.assertEqual(
            self.fake_ha.service_data,
            {
                "title": "Title",
                "message": "Body",
                "data": {
                    "ttl": 0,
                    "priority": "high",
                    "tag": "test",
                    "actions": [feedback_button(payload["notification_id"])],
                },
            },
        )
        self.assertEqual(self.fake_ha.notify_service, "notify.mobile_app_pixel")

    async def test_notify_jess_calls_jess_home_assistant_service(self):
        response = await self.client.request(
            "POST",
            "/v1/notify/jess",
            headers={"Authorization": "Bearer secret"},
            json={"title": "Dinner plan", "message": "Please review.", "group": "mealie-planner"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["status"], "sent")
        self.assertEqual(self.fake_ha.notify_service, "notify.mobile_app_jwellz2")
        self.assertEqual(
            self.fake_ha.service_data,
            {
                "title": "Dinner plan",
                "message": "Please review.",
                "data": {
                    "ttl": 0,
                    "priority": "high",
                    "group": "mealie-planner",
                    "actions": [feedback_button(payload["notification_id"])],
                },
            },
        )

    async def test_notify_records_sent_notification(self):
        response = await self.client.request(
            "POST",
            "/v1/notify/joe",
            headers={"Authorization": "Bearer secret"},
            json={
                "title": "Updates available",
                "message": "Two updates need review.",
                "tag": "hass-janitor-update-confirm",
                "group": "hass-janitor",
                "buttons": [{"title": "Update now", "action": "HASS_JANITOR_CONFIRM_UPDATE"}],
            },
        )
        sent_payload = await response.json()

        history_response = await self.client.request(
            "GET",
            "/v1/notifications?group=hass-janitor",
            headers={"Authorization": "Bearer secret"},
        )
        history_payload = await history_response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(history_response.status, 200)
        self.assertIsInstance(sent_payload["notification_id"], int)
        self.assertEqual(len(history_payload["notifications"]), 1)
        record = history_payload["notifications"][0]
        self.assertEqual(record["id"], sent_payload["notification_id"])
        self.assertEqual(record["title"], "Updates available")
        self.assertEqual(record["tag"], "hass-janitor-update-confirm")
        self.assertEqual(record["group"], "hass-janitor")
        self.assertEqual(record["status"], "sent")
        self.assertEqual(record["ha_context_id"], "context-123")
        self.assertEqual(record["actions"], [])

    async def test_records_notification_action_and_marks_latest_matching_notification(self):
        notify_response = await self.client.request(
            "POST",
            "/v1/notify/joe",
            headers={"Authorization": "Bearer secret"},
            json={
                "title": "Updates available",
                "message": "Two updates need review.",
                "tag": "hass-janitor-update-confirm",
                "group": "hass-janitor",
            },
        )
        notify_payload = await notify_response.json()

        action_response = await self.client.request(
            "POST",
            "/v1/notifications/actions",
            headers={"Authorization": "Bearer secret"},
            json={
                "action": "HASS_JANITOR_CONFIRM_UPDATE",
                "tag": "hass-janitor-update-confirm",
                "group": "hass-janitor",
                "reply_text": "run it",
                "event": {"sourceDeviceName": "Pixel"},
            },
        )
        action_payload = await action_response.json()

        history_response = await self.client.request(
            "GET",
            "/v1/notifications?group=hass-janitor",
            headers={"Authorization": "Bearer secret"},
        )
        history_payload = await history_response.json()

        self.assertEqual(action_response.status, 200)
        self.assertEqual(action_payload["notification_id"], notify_payload["notification_id"])
        record = history_payload["notifications"][0]
        self.assertEqual(record["status"], "responded")
        self.assertEqual(len(record["actions"]), 1)
        self.assertEqual(record["actions"][0]["action"], "HASS_JANITOR_CONFIRM_UPDATE")
        self.assertEqual(record["actions"][0]["reply_text"], "run it")

    async def test_workflow_report_requires_bearer_token(self):
        response = await self.client.request(
            "POST",
            "/v1/workflow-reports",
            json={"workflow_slug": "cat-food-monitor", "summary": "Broken"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")

    async def test_records_workflow_report(self):
        response = await self.client.request(
            "POST",
            "/v1/workflow-reports",
            headers={"Authorization": "Bearer secret"},
            json={
                "workflow_slug": "cat-food-monitor",
                "summary": "Bowl sensor stayed empty after refill.",
                "source": "mobile-action",
                "notification_id": 42,
                "event": {"sourceDeviceName": "Pixel"},
            },
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["status"], "reported")
        self.assertIsInstance(payload["report_id"], int)
        self.assertEqual(payload["report"]["workflow_slug"], "cat-food-monitor")
        self.assertEqual(payload["report"]["summary"], "Bowl sensor stayed empty after refill.")
        self.assertEqual(payload["report"]["source"], "mobile-action")
        self.assertEqual(payload["report"]["notification_id"], 42)
        self.assertEqual(payload["report"]["event"], {"sourceDeviceName": "Pixel"})

    async def test_workflow_report_rejects_invalid_request(self):
        response = await self.client.request(
            "POST",
            "/v1/workflow-reports",
            headers={"Authorization": "Bearer secret"},
            json={"workflow_slug": "cat-food-monitor"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_request")
        self.assertEqual(payload["error"]["detail"], "summary")

    async def test_lists_workflow_reports_by_workflow(self):
        await self.client.request(
            "POST",
            "/v1/workflow-reports",
            headers={"Authorization": "Bearer secret"},
            json={"workflow_slug": "cat-food-monitor", "summary": "First issue"},
        )
        await self.client.request(
            "POST",
            "/v1/workflow-reports",
            headers={"Authorization": "Bearer secret"},
            json={"workflow_slug": "plant-monitor", "summary": "Other issue"},
        )

        response = await self.client.request(
            "GET",
            "/v1/workflow-reports?workflow=cat-food-monitor&limit=20",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(len(payload["reports"]), 1)
        self.assertEqual(payload["reports"][0]["workflow_slug"], "cat-food-monitor")
        self.assertEqual(payload["reports"][0]["summary"], "First issue")

    async def test_gets_workflow_report_by_id(self):
        create_response = await self.client.request(
            "POST",
            "/v1/workflow-reports",
            headers={"Authorization": "Bearer secret"},
            json={"workflow_slug": "cat-food-monitor", "summary": "Needs investigation"},
        )
        create_payload = await create_response.json()

        response = await self.client.request(
            "GET",
            f"/v1/workflow-reports/{create_payload['report_id']}",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["report"]["id"], create_payload["report_id"])
        self.assertEqual(payload["report"]["summary"], "Needs investigation")

    async def test_investigated_availability_alert_drops_the_later_raw_page(self):
        tag = availability_tag("abc123def456", "2026-12-11T01:21:00.000Z", "firing")
        self.assertEqual(tag, "avail-abc123def456-20261211T012100Z-firing")
        first = await self._notify(
            {
                "title": "Homelab: plant-monitor down",
                "message": "plant-monitor is down.\nCause: container plant-monitor exited with code 1.",
                "tag": tag,
                "group": "homelab-availability",
            }
        )
        second = await self._notify(_grafana_availability_body())

        self.assertEqual(first["status"], "sent")
        self.assertEqual(second["status"], "deduped")
        self.assertEqual(len(self.fake_ha.calls), 1)
        self.assertIn("Cause:", self.fake_ha.calls[0]["service_data"]["message"])

    async def test_two_raw_availability_pages_for_one_episode_send_once(self):
        first = await self._notify(_grafana_availability_body())
        second = await self._notify(_grafana_availability_body())

        self.assertEqual(first["status"], "sent")
        self.assertEqual(second["status"], "deduped")
        self.assertEqual(len(self.fake_ha.calls), 1)
        self.assertEqual(
            self.fake_ha.calls[0]["service_data"]["data"]["tag"],
            "avail-abc123def456-20261211T012100Z-firing",
        )

    async def test_alert_without_the_investigate_label_is_not_deduped(self):
        body = _grafana_availability_body()
        for alert in body["alerts"]:
            alert["labels"].pop("investigate")
        first = await self._notify(body)
        second = await self._notify(body)

        self.assertEqual(first["status"], "sent")
        self.assertEqual(second["status"], "sent")
        self.assertEqual(len(self.fake_ha.calls), 2)

    async def test_stale_pending_availability_row_does_not_silence_the_fallback(self):
        tag = "avail-abc123def456-20261211T012100Z-firing"
        stale = (datetime.now(UTC) - timedelta(minutes=10)).isoformat(timespec="seconds")
        connection = sqlite3.connect(Path(self.tmpdir.name) / "notifications.sqlite3")
        connection.execute(
            """
            INSERT INTO notifications (
                created_at, updated_at, status, title, message, tag, group_name,
                url, ha_context_id, payload_json, service_data_json
            ) VALUES (?, ?, 'pending', 'old', 'old', ?, NULL, NULL, NULL, '{}', '{}')
            """,
            (stale, stale, tag),
        )
        connection.commit()
        connection.close()

        response = await self._notify(_grafana_availability_body())

        self.assertEqual(response["status"], "sent")
        self.assertEqual(len(self.fake_ha.calls), 1)

    def _insert_availability_row(
        self, status: str, *, hours_ago: float, tag: str | None = None
    ) -> None:
        tag = tag or "avail-abc123def456-20261211T012100Z-firing"
        when = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
        connection = sqlite3.connect(Path(self.tmpdir.name) / "notifications.sqlite3")
        connection.execute(
            """
            INSERT INTO notifications (
                created_at, updated_at, status, title, message, tag, group_name,
                url, ha_context_id, payload_json, service_data_json
            ) VALUES (?, ?, ?, 'old', 'old', ?, NULL, NULL, NULL, '{}', '{}')
            """,
            (when, when, status, tag),
        )
        connection.commit()
        connection.close()

    async def test_unanswered_availability_alert_pages_again_after_the_repage_window(self):
        self._insert_availability_row("sent", hours_ago=4.0)

        response = await self._notify(_grafana_availability_body())

        self.assertEqual(response["status"], "sent")
        self.assertEqual(len(self.fake_ha.calls), 1)

    async def test_unanswered_availability_alert_stays_quiet_inside_the_repage_window(self):
        self._insert_availability_row("sent", hours_ago=3.5)

        response = await self._notify(_grafana_availability_body())

        self.assertEqual(response["status"], "deduped")

    async def test_the_repage_is_itself_deduped_for_the_next_window(self):
        self._insert_availability_row("sent", hours_ago=5)

        first = await self._notify(_grafana_availability_body())
        second = await self._notify(_grafana_availability_body())

        self.assertEqual((first["status"], second["status"]), ("sent", "deduped"))

    async def test_answered_availability_alert_never_pages_again(self):
        self._insert_availability_row("responded", hours_ago=30)

        response = await self._notify(_grafana_availability_body())

        self.assertEqual(response["status"], "deduped")

    async def test_resolved_notice_is_not_repeated_after_the_repage_window(self):
        resolved_tag = "avail-abc123def456-20261211T012100Z-resolved"
        self._insert_availability_row("sent", hours_ago=9, tag=resolved_tag)

        response = await self._notify(_grafana_availability_body(status="resolved"))

        self.assertEqual(response["status"], "deduped")

    async def test_resolve_is_a_separate_availability_notification(self):
        firing = await self._notify(_grafana_availability_body())
        resolved = await self._notify(_grafana_availability_body(status="resolved"))

        self.assertEqual(firing["status"], "sent")
        self.assertEqual(resolved["status"], "sent")
        self.assertEqual(len(self.fake_ha.calls), 2)
        self.assertEqual(
            self.fake_ha.calls[1]["service_data"]["data"]["tag"],
            "avail-abc123def456-20261211T012100Z-resolved",
        )

    async def test_answered_grafana_alert_is_not_repeated_until_it_fires_again(self):
        body = _grafana_cpu_body()
        first = await self._notify(body)
        repeat_unanswered = await self._notify(body)
        self.assertEqual((first["status"], repeat_unanswered["status"]), ("sent", "sent"))

        tag = self.fake_ha.calls[-1]["service_data"]["data"]["tag"]
        self.assertTrue(tag.startswith("alert-"))
        action = await self.client.request(
            "POST",
            "/v1/notifications/actions",
            headers={"Authorization": "Bearer secret"},
            json={"action": "NOTIFICATION_FEEDBACK::1", "tag": tag, "reply_text": "looking"},
        )
        self.assertEqual(action.status, 200)

        repeat_answered = await self._notify(body)
        self.assertEqual(repeat_answered["status"], "deduped")
        self.assertEqual(len(self.fake_ha.calls), 2)

        refired = _grafana_cpu_body()
        refired["alerts"][0]["startsAt"] = "2026-12-12T09:00:00.000Z"
        again = await self._notify(refired)
        self.assertEqual(again["status"], "sent")
        self.assertNotEqual(self.fake_ha.calls[-1]["service_data"]["data"]["tag"], tag)

    async def test_a_new_alert_joining_an_answered_group_still_pages(self):
        body = _grafana_cpu_body()
        await self._notify(body)
        tag = self.fake_ha.calls[-1]["service_data"]["data"]["tag"]
        await self.client.request(
            "POST",
            "/v1/notifications/actions",
            headers={"Authorization": "Bearer secret"},
            json={"action": "NOTIFICATION_FEEDBACK::1", "tag": tag},
        )
        joined = _grafana_cpu_body()
        joined["alerts"].append(
            {
                "fingerprint": "zzz999",
                "startsAt": "2026-12-11T05:00:00.000Z",
                "labels": {"alertname": "Mac mini load pressure"},
            }
        )
        response = await self._notify(joined)
        self.assertEqual(response["status"], "sent")

    async def test_answering_an_investigated_alert_does_not_let_the_raw_page_through(self):
        tag = availability_tag("abc123def456", "2026-12-11T01:21:00.000Z", "firing")
        await self._notify(
            {"title": "Homelab: plant-monitor down", "message": "diagnosed", "tag": tag}
        )
        answered = await self.client.request(
            "POST",
            "/v1/notifications/actions",
            headers={"Authorization": "Bearer secret"},
            json={"action": "NOTIFICATION_FEEDBACK::1", "tag": tag, "reply_text": "ok"},
        )
        self.assertEqual(answered.status, 200)

        raw = await self._notify(_grafana_availability_body())

        self.assertEqual(raw["status"], "deduped")
        self.assertEqual(len(self.fake_ha.calls), 1)

    async def test_record_only_writes_the_ledger_without_pushing_and_blocks_the_fallback(self):
        body = _grafana_availability_body()
        recorded = await self._notify(
            {
                "title": "Homelab: homebox restarted",
                "message": "deploy recreate, not paged",
                "tag": "avail-abc123def456-20261211T012100Z-firing",
                "record_only": True,
            }
        )
        self.assertEqual(recorded["status"], "recorded")
        self.assertEqual(self.fake_ha.calls, [])

        listed = await self.client.request(
            "GET", "/v1/notifications?limit=5", headers={"Authorization": "Bearer secret"}
        )
        rows = (await listed.json())["notifications"]
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(rows[0]["tag"], "avail-abc123def456-20261211T012100Z-firing")

        fallback = await self._notify(body)
        self.assertEqual(fallback["status"], "deduped")
        self.assertEqual(self.fake_ha.calls, [])

    async def test_record_only_must_be_a_boolean(self):
        response = await self.client.request(
            "POST",
            "/v1/notify/joe",
            headers={"Authorization": "Bearer secret"},
            json={"title": "t", "message": "m", "record_only": "yes"},
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.fake_ha.calls, [])

    async def _notify(self, body):
        response = await self.client.request(
            "POST",
            "/v1/notify/joe",
            headers={"Authorization": "Bearer secret"},
            json=body,
        )
        self.assertEqual(response.status, 200)
        return await response.json()


def _grafana_cpu_body() -> dict:
    return {
        "status": "firing",
        "title": "Homelab: Mac mini CPU pressure",
        "message": "Mac mini CPU busy is above 90 percent.",
        "alerts": [
            {
                "status": "firing",
                "fingerprint": "cpu111",
                "startsAt": "2026-12-11T03:00:00.000Z",
                "labels": {"alertname": "Mac mini CPU pressure", "severity": "critical"},
            }
        ],
    }


def _grafana_availability_body(*, status: str = "firing") -> dict:
    return {
        "status": status,
        "title": (
            "Homelab: plant-monitor down"
            if status == "firing"
            else "Homelab: plant-monitor is back"
        ),
        "message": "plant-monitor probe failed\ninvestigation unavailable"
        if status == "firing"
        else "plant-monitor is back.",
        "alerts": [
            {
                "fingerprint": "abc123def456",
                "startsAt": "2026-12-11T01:21:00.000Z",
                "labels": {
                    "alertname": "homelab_http_probe_down",
                    "service": "plant-monitor",
                    "investigate": "availability",
                },
            }
        ],
    }
