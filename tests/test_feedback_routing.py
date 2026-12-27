import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from aiohttp.test_utils import AioHTTPTestCase
from homelab.feedback import feedback_button
from homelab.feedback_routes import FeedbackRouteRegistry
from homelab.notification_ledger import NotificationLedger
from homelab.server import Config, HomeAssistantClient, create_app

TOKEN = "broker-token"
ENGINEER_URL = "https://hooks.example.test/engineer"
ENGINEER_KEY = "engineer-key-value"
BOT_URL = "https://hooks.example.test/rosie"
BOT_KEY = "rosie-key-value"


class FakeHomeAssistant:
    async def send_notification(self, service_data, *, notify_service):
        return "context-1"


def write_routes(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


class FeedbackRoutingTests(AioHTTPTestCase):
    enforce = False

    async def get_application(self):
        self.root = TemporaryDirectory()
        root = Path(self.root.name)
        self.routes_path = root / "feedback-routes.json"
        write_routes(
            self.routes_path,
            {
                "rosie": {"owner": "Rosie", "url": BOT_URL, "key": BOT_KEY},
                "grafana": {"owner": "grafana"},
            },
        )
        self.posts = []
        self.statuses = []

        async def poster(url, key, payload, timeout):
            self.posts.append({"url": url, "key": key})
            return self.statuses.pop(0) if self.statuses else 204

        async def sleep(_seconds):
            return None

        return create_app(
            Config(
                ha_url="https://ha.example.test",
                ha_long_lived_token="ha-token-value-long",
                ha_notify_joe_service="notify.mobile_app_pixel",
                ha_notify_jess_service="notify.mobile_app_jess",
                homelab_functions_token=TOKEN,
                notification_ledger_path=str(root / "notifications.sqlite3"),
                notification_action_recorder_enabled=False,
                grok_feedback_webhook_url=ENGINEER_URL,
                grok_feedback_webhook_key=ENGINEER_KEY,
                feedback_routes_path=str(self.routes_path),
                feedback_source_bot_required=self.enforce,
            ),
            ha_client=cast(HomeAssistantClient, FakeHomeAssistant()),
            feedback_poster=poster,
            feedback_sleep=sleep,
        )

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.root.cleanup()

    def auth(self):
        return {"Authorization": f"Bearer {TOKEN}"}

    async def notify(self, path="/v1/notify/joe", **body):
        payload = {"title": "Plant status", "message": "Ficus needs water.", **body}
        return await self.client.post(path, json=payload, headers=self.auth())

    async def reply(self, notification_id: int, text: str = "done"):
        return await self.client.post(
            "/v1/notifications/actions",
            json={"action": feedback_button(notification_id)["action"], "reply_text": text},
            headers=self.auth(),
        )

    async def source_bot_for(self, notification_id: int):
        listed = await (await self.client.get("/v1/notifications", headers=self.auth())).json()
        row = next(item for item in listed["notifications"] if item["id"] == notification_id)
        return row["source_bot"]

    async def test_phase1_records_source_bot_without_enforcing(self):
        missing = await (await self.notify()).json()
        unknown = await self.notify(source_bot="not-registered")
        self.assertEqual(unknown.status, 200)
        self.assertIsNone(await self.source_bot_for(missing["notification_id"]))
        self.assertEqual(
            await self.source_bot_for((await unknown.json())["notification_id"]),
            "not-registered",
        )

    async def test_query_param_records_source_bot(self):
        response = await self.client.post(
            "/v1/notify/joe?source_bot=grafana",
            json={"title": "Alert", "message": "Disk full"},
            headers=self.auth(),
        )
        body = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(await self.source_bot_for(body["notification_id"]), "grafana")

    async def test_reply_reaches_the_registered_sender(self):
        sent = await (await self.notify(source_bot="rosie")).json()
        delivery = (await (await self.reply(sent["notification_id"])).json())["delivery"]
        self.assertEqual(self.posts, [{"url": BOT_URL, "key": BOT_KEY}])
        self.assertEqual(delivery["target"], "rosie")
        self.assertEqual(delivery["fallback_reason"], "")

    async def test_fallback_when_bot_webhook_fails_and_when_missing(self):
        self.statuses = [503, 503, 503, 204]
        sent = await (await self.notify(source_bot="rosie")).json()
        delivery = (await (await self.reply(sent["notification_id"], "bot down")).json())[
            "delivery"
        ]
        self.assertEqual([post["url"] for post in self.posts], [BOT_URL] * 3 + [ENGINEER_URL])
        self.assertEqual(delivery["fallback_reason"], "delivery_failed")
        self.posts.clear()
        grafana = await (await self.notify(source_bot="grafana")).json()
        delivery = (await (await self.reply(grafana["notification_id"], "no webhook")).json())[
            "delivery"
        ]
        self.assertEqual(self.posts, [{"url": ENGINEER_URL, "key": ENGINEER_KEY}])
        self.assertEqual(delivery["fallback_reason"], "no_webhook")

    async def test_null_source_bot_and_ui_feedback_fall_back(self):
        sent = await (await self.notify()).json()
        delivery = (await (await self.reply(sent["notification_id"], "legacy")).json())["delivery"]
        self.assertEqual(delivery["fallback_reason"], "null_source_bot")
        ui = await self.client.post(
            "/v1/feedback",
            json={"kind": "ui", "service": "reader", "text": "page note"},
            headers=self.auth(),
        )
        self.assertEqual((await ui.json())["feedback"]["delivery"]["fallback_reason"], "ui")
        self.assertEqual(self.posts[-1]["url"], ENGINEER_URL)

    async def test_bad_registry_keeps_last_good_and_logs_omit_keys(self):
        sent = await (await self.notify(source_bot="rosie")).json()
        self.routes_path.write_text("{not-json", encoding="utf-8")
        with self.assertLogs("homelab-functions", level="WARNING") as captured:
            recorded = await self.reply(sent["notification_id"], "still rosie")
        self.assertEqual((await recorded.json())["delivery"]["target"], "rosie")
        rendered = "\n".join(captured.output)
        self.assertIn("reason=invalid", rendered)
        for secret in (BOT_KEY, ENGINEER_KEY):
            self.assertNotIn(secret, rendered)

    async def _reply_falls_back_to_engineer(self, source_bot: str = "rosie"):
        sent = await (await self.notify(source_bot=source_bot)).json()
        delivery = (await (await self.reply(sent["notification_id"])).json())["delivery"]
        self.assertEqual(self.posts, [{"url": ENGINEER_URL, "key": ENGINEER_KEY}])
        self.assertEqual(delivery["target"], "engineer")
        return delivery

    async def test_missing_registry_falls_back_and_warns(self):
        if self.enforce:
            self.skipTest("enforcement is on")
        self.routes_path.unlink()
        with self.assertLogs("homelab-functions", level="WARNING") as captured:
            delivery = await self._reply_falls_back_to_engineer()
        self.assertEqual(delivery["fallback_reason"], "no_webhook")
        self.assertIn("reason=missing", "\n".join(captured.output))

    async def test_unreadable_registry_falls_back(self):
        if self.enforce:
            self.skipTest("enforcement is on")
        self.routes_path.chmod(0)
        try:
            delivery = await self._reply_falls_back_to_engineer()
        finally:
            self.routes_path.chmod(0o600)
        self.assertEqual(delivery["fallback_reason"], "no_webhook")

    async def test_malformed_registry_on_first_load_falls_back(self):
        if self.enforce:
            self.skipTest("enforcement is on")
        self.routes_path.write_text("{not-json", encoding="utf-8")
        delivery = await self._reply_falls_back_to_engineer()
        self.assertEqual(delivery["fallback_reason"], "no_webhook")

    async def test_directory_registry_falls_back(self):
        if self.enforce:
            self.skipTest("enforcement is on")
        self.routes_path.unlink()
        self.routes_path.mkdir()
        delivery = await self._reply_falls_back_to_engineer()
        self.assertEqual(delivery["fallback_reason"], "no_webhook")

    async def test_unknown_bot_reply_falls_back(self):
        if self.enforce:
            self.skipTest("enforcement is on")
        delivery = await self._reply_falls_back_to_engineer("not-registered")
        self.assertEqual(delivery["fallback_reason"], "no_webhook")

    async def test_empty_source_bot_is_accepted_when_not_enforced(self):
        response = await self.notify(source_bot="")
        if self.enforce:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"]["detail"], "source_bot")
            return
        body = await response.json()
        self.assertEqual(response.status, 200)
        self.assertIsNone(await self.source_bot_for(body["notification_id"]))

    async def test_phone_reply_reaches_the_registered_sender(self):
        from homelab.action_recorder import NotificationActionRecorder
        from homelab.home_assistant import HomeAssistantConfig
        from homelab.server import LEDGER_KEY, _capture_recorded_reply

        sent = await (await self.notify(source_bot="rosie", tag="phone-1")).json()

        async def on_recorded(event, result):
            await _capture_recorded_reply(self.app, event, result)

        recorder = NotificationActionRecorder(
            self.app[LEDGER_KEY],
            HomeAssistantConfig(
                ha_url="https://ha.example.test", ha_long_lived_token="ha-token-value-long"
            ),
            on_recorded=on_recorded,
        )
        await recorder.handle_event(
            {
                "event_type": "mobile_app_notification_action",
                "data": {
                    "action": feedback_button(sent["notification_id"])["action"],
                    "reply_text": "from the phone",
                    "tag": "phone-1",
                },
            }
        )
        self.assertEqual(self.posts, [{"url": BOT_URL, "key": BOT_KEY}])


class EnforcedSourceBotTests(FeedbackRoutingTests):
    enforce = True

    async def test_missing_or_unknown_source_bot_is_rejected(self):
        missing = await self.notify()
        unknown = await self.notify(source_bot="not-registered")
        self.assertEqual(missing.status, 400)
        self.assertEqual((await missing.json())["error"]["detail"], "source_bot")
        self.assertEqual(unknown.status, 400)
        self.assertEqual((await unknown.json())["error"]["detail"], "source_bot")
        self.assertEqual((await self.notify(source_bot="grafana")).status, 200)

    async def test_phase1_records_source_bot_without_enforcing(self):
        self.skipTest("enforcement is on")

    async def test_null_source_bot_and_ui_feedback_fall_back(self):
        ui = await self.client.post(
            "/v1/feedback",
            json={"kind": "ui", "service": "reader", "text": "page note"},
            headers=self.auth(),
        )
        self.assertEqual((await ui.json())["feedback"]["delivery"]["fallback_reason"], "ui")


class RegistryAndMigrationTests(unittest.TestCase):
    def test_migration_runs_twice_and_leaves_old_rows_null(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "notifications.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, status TEXT NOT NULL, title TEXT NOT NULL,
                    message TEXT NOT NULL, tag TEXT, group_name TEXT, url TEXT,
                    ha_context_id TEXT, payload_json TEXT NOT NULL, service_data_json TEXT NOT NULL
                );
                INSERT INTO notifications (
                    created_at, updated_at, status, title, message, payload_json, service_data_json
                ) VALUES ('t', 't', 'sent', 'Old', 'Row', '{}', '{}');
                """
            )
            connection.close()
            NotificationLedger(str(path))
            NotificationLedger(str(path))
            check = sqlite3.connect(path)
            versions = [row[0] for row in check.execute("SELECT version FROM schema_migrations")]
            source_bot = check.execute(
                "SELECT source_bot FROM notifications WHERE id = 1"
            ).fetchone()[0]
            check.close()
            self.assertEqual(versions, [1, 2])
            self.assertIsNone(source_bot)
            self.assertTrue(Path(f"{path}.pre-migration-2.bak").exists())

    def test_registry_rejects_http_url_and_url_without_key(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "feedback-routes.json"
            registry = FeedbackRouteRegistry(str(path))
            write_routes(path, {"rosie": {"owner": "Rosie", "url": BOT_URL, "key": BOT_KEY}})
            self.assertEqual(registry.load()["rosie"].url, BOT_URL)
            write_routes(
                path,
                {"rosie": {"owner": "Rosie", "url": "http://hooks.example.test/x", "key": BOT_KEY}},
            )
            with self.assertLogs("homelab-functions", level="WARNING"):
                self.assertEqual(registry.load()["rosie"].key, BOT_KEY)
            write_routes(path, {"rosie": {"owner": "Rosie", "url": BOT_URL}})
            with self.assertLogs("homelab-functions", level="WARNING"):
                self.assertEqual(registry.load()["rosie"].url, BOT_URL)
