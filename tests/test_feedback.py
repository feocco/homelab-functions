import ast
import asyncio
import logging
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase
from homelab import notify_jess, notify_joe
from homelab.feedback import (
    APPROVE_TEXT,
    FEEDBACK_WEBHOOK_KEY_ENV,
    FEEDBACK_WEBHOOK_KEY_SECRET,
    FEEDBACK_WEBHOOK_URL_ENV,
    FEEDBACK_WEBHOOK_URL_SECRET,
    WEBHOOK_BACKOFF_SECONDS,
    apply_notification_actions,
    approve_button,
    default_approval_tag,
    deliver_feedback,
    device_who,
    feedback_button,
    is_approve_action,
    notification_id_from_action,
    open_button,
    widget_javascript,
)
from homelab.server import Config, HomeAssistantClient, create_app

TOKEN = "broker-token"
WEBHOOK_KEY = "feedback-webhook-key-value"
WEBHOOK_URL = "https://hooks.example.test/feedback"


class FakeHomeAssistant:
    def __init__(self):
        self.calls = []

    async def send_notification(self, service_data, *, notify_service):
        self.calls.append({"notify_service": notify_service, "service_data": service_data})
        return "context-1"


def build_config(root: Path, **overrides) -> Config:
    values = {
        "ha_url": "https://ha.example.test",
        "ha_long_lived_token": "ha-token-value-long",
        "ha_notify_joe_service": "notify.mobile_app_pixel",
        "ha_notify_jess_service": "notify.mobile_app_jess",
        "homelab_functions_token": TOKEN,
        "notification_ledger_path": str(root / "notifications.sqlite3"),
        "notification_action_recorder_enabled": False,
        "grok_feedback_webhook_url": WEBHOOK_URL,
        "grok_feedback_webhook_key": WEBHOOK_KEY,
    }
    values.update(overrides)
    return Config(**values)


class FeedbackApiTests(AioHTTPTestCase):
    async def get_application(self):
        self.root = TemporaryDirectory()
        self.posts = []
        self.delays = []
        self.statuses = [204]

        async def poster(url, key, payload, timeout):
            self.posts.append(
                {
                    "url": url,
                    "key": key,
                    "payload": payload,
                    "timeout": timeout,
                    "authorization": f"Bearer {key}",
                }
            )
            status = self.statuses.pop(0) if self.statuses else 204
            if status == 599:
                raise TimeoutError("timed out")
            if isinstance(status, Exception):
                raise status
            return status

        async def sleep(seconds):
            self.delays.append(seconds)

        self.ha = FakeHomeAssistant()
        return create_app(
            build_config(Path(self.root.name)),
            ha_client=cast(HomeAssistantClient, self.ha),
            feedback_poster=poster,
            feedback_sleep=sleep,
        )

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.root.cleanup()

    def auth(self):
        return {"Authorization": f"Bearer {TOKEN}"}

    async def notify(self, path="/v1/notify/joe", **body):
        payload = {
            "title": "Plant status",
            "message": "Ficus needs water.",
            "tag": "plant-ficus",
            "group": "plant-monitor",
        }
        payload.update(body)
        return await self.client.post(path, json=payload, headers=self.auth())

    async def test_default_reply_is_injected_for_joe_and_jess(self):
        joe = await self.notify()
        jess = await self.notify("/v1/notify/jess", title="Dinner", message="Ready.")
        joe_body = await joe.json()
        jess_body = await jess.json()
        self.assertEqual(joe.status, 200)
        self.assertEqual(jess.status, 200)
        self.assertEqual(self.ha.calls[0]["notify_service"], "notify.mobile_app_pixel")
        self.assertEqual(self.ha.calls[1]["notify_service"], "notify.mobile_app_jess")
        self.assertEqual(
            self.ha.calls[0]["service_data"]["data"]["actions"],
            [feedback_button(joe_body["notification_id"])],
        )
        self.assertEqual(
            self.ha.calls[1]["service_data"]["data"]["actions"],
            [feedback_button(jess_body["notification_id"])],
        )
        self.assertEqual(
            self.ha.calls[0]["service_data"]["data"]["actions"][0]["behavior"], "textInput"
        )

    async def test_failed_send_stays_audited_and_is_not_matched(self):
        from homelab.server import HomeAssistantError

        sent = await self.notify(tag="plant-ficus")
        sent_id = (await sent.json())["notification_id"]

        async def failing(service_data, *, notify_service):
            raise HomeAssistantError("down")

        self.ha.send_notification = failing
        failed = await self.notify(tag="plant-ficus")
        self.assertEqual(failed.status, 502)
        listed = await self.client.get("/v1/notifications", headers=self.auth())
        rows = (await listed.json())["notifications"]
        statuses = {row["id"]: row["status"] for row in rows}
        self.assertEqual(statuses[sent_id], "sent")
        self.assertIn("failed", statuses.values())
        recorded = await self.client.post(
            "/v1/notifications/actions",
            json={"action": "OPEN", "tag": "plant-ficus", "group": "plant-monitor"},
            headers=self.auth(),
        )
        self.assertEqual((await recorded.json())["notification_id"], sent_id)

    def broker_base(self) -> str:
        return str(self.client.make_url("")).rstrip("/")

    async def notify_with_client(self, notify, **kwargs):
        return await asyncio.to_thread(
            notify,
            kwargs.pop("title", "Plant status"),
            kwargs.pop("message", "Ficus needs water."),
            service_url=self.broker_base(),
            token=TOKEN,
            **kwargs,
        )

    async def test_three_caller_actions_and_default_feedback_are_delivered(self):
        buttons = [
            {"title": "Snooze issue", "action": "URI", "uri": "https://logs.example.test/issue"},
            {
                "title": "Snooze service",
                "action": "URI",
                "uri": "https://logs.example.test/service",
            },
            {"title": "Snooze all", "action": "URI", "uri": "https://logs.example.test/all"},
        ]
        for notify in (notify_joe, notify_jess):
            self.ha.calls.clear()
            result = await self.notify_with_client(notify, buttons=buttons)
            actions = self.ha.calls[0]["service_data"]["data"]["actions"]
            self.assertEqual(result["status"], "sent")
            self.assertEqual(actions, buttons)

    async def test_omitted_feedback_still_adds_reply_when_a_slot_is_free(self):
        buttons = [{"title": "Open", "action": "OPEN"}]
        result = await self.notify_with_client(notify_joe, buttons=buttons)
        actions = self.ha.calls[0]["service_data"]["data"]["actions"]
        self.assertEqual(result["status"], "sent")
        self.assertEqual(actions[0], {"title": "Open", "action": "OPEN"})
        self.assertEqual(actions[1]["title"], "Feedback")
        self.assertEqual(actions[1]["behavior"], "textInput")
        self.assertEqual(actions[1]["textInputButtonTitle"], "Send")
        self.assertNotIn("textInputPlaceholder", actions[1])
        self.assertEqual(
            actions[1]["action"],
            feedback_button(result["notification_id"])["action"],
        )

    async def test_explicit_feedback_false_keeps_only_caller_actions(self):
        buttons = [{"title": "Open", "action": "OPEN"}]
        result = await self.notify_with_client(notify_joe, buttons=buttons, feedback=False)
        actions = self.ha.calls[0]["service_data"]["data"]["actions"]
        self.assertEqual(result["status"], "sent")
        self.assertEqual(actions, buttons)

    async def test_opt_out_omits_the_reply_action(self):
        response = await self.notify(feedback=False, buttons=[{"title": "Open", "action": "OPEN"}])
        self.assertEqual(response.status, 200)
        self.assertEqual(
            self.ha.calls[0]["service_data"]["data"]["actions"],
            [{"title": "Open", "action": "OPEN"}],
        )

    async def test_action_limit_reserves_one_slot_unless_opted_out(self):
        three = [
            {"title": "One", "action": "ONE"},
            {"title": "Two", "action": "TWO"},
            {"title": "Three", "action": "THREE"},
        ]
        blocked = await self.notify(feedback=True, buttons=three)
        blocked_body = await blocked.json()
        self.assertEqual(blocked.status, 400)
        self.assertIn("action slots", blocked_body["error"]["message"])
        allowed = await self.notify(feedback=False, buttons=three)
        self.assertEqual(allowed.status, 200)
        self.assertEqual(len(self.ha.calls[0]["service_data"]["data"]["actions"]), 3)
        legacy = await self.notify(tag="legacy-three", buttons=three)
        self.assertEqual(legacy.status, 200)
        self.assertEqual(self.ha.calls[1]["service_data"]["data"]["actions"], three)
        two = three[:2]
        with_reply = await self.notify(tag="two-buttons", buttons=two)
        body = await with_reply.json()
        actions = self.ha.calls[2]["service_data"]["data"]["actions"]
        self.assertEqual(with_reply.status, 200)
        self.assertEqual(
            [item["action"] for item in actions],
            ["ONE", "TWO", feedback_button(body["notification_id"])["action"]],
        )

    async def test_reply_links_notification_and_posts_the_notification_event(self):
        sent = await (await self.notify()).json()
        action = feedback_button(sent["notification_id"])["action"]
        recorded = await self.client.post(
            "/v1/notifications/actions",
            json={
                "action": action,
                "reply_text": "already watered",
                "tag": "plant-ficus",
                "group": "plant-monitor",
            },
            headers=self.auth(),
        )
        body = await recorded.json()
        history = await (
            await self.client.get("/v1/notifications?tag=plant-ficus", headers=self.auth())
        ).json()
        record = history["notifications"][0]
        self.assertEqual(recorded.status, 200)
        self.assertEqual(body["notification_id"], sent["notification_id"])
        self.assertEqual(record["feedback"][0]["kind"], "notification")
        self.assertEqual(record["feedback"][0]["notification_id"], sent["notification_id"])
        self.assertEqual(record["feedback"][0]["who"], "joe")
        self.assertEqual(record["feedback"][0]["service"], "notify.mobile_app_pixel")
        self.assertEqual(record["feedback"][0]["text"], "already watered")
        self.assertEqual(record["feedback"][0]["item_id"], str(sent["notification_id"]))
        self.assertEqual(record["feedback"][0]["notification_id"], sent["notification_id"])
        self.assertEqual(record["feedback"][0]["delivery"]["status"], "delivered")
        self.assertEqual(record["feedback"][0]["delivery"]["attempts"], 1)
        posted = self.posts[0]
        self.assertEqual(posted["url"], WEBHOOK_URL)
        self.assertEqual(posted["authorization"], f"Bearer {WEBHOOK_KEY}")
        self.assertEqual(posted["payload"]["type"], "homelab.notification_feedback.v1")
        self.assertEqual(posted["payload"]["notification_id"], sent["notification_id"])
        self.assertEqual(posted["payload"]["title"], "Plant status")
        self.assertEqual(posted["payload"]["body"], "Ficus needs water.")
        self.assertEqual(posted["payload"]["service"], "notify.mobile_app_pixel")
        self.assertEqual(posted["payload"]["tags"], ["plant-ficus", "plant-monitor"])
        self.assertEqual(posted["payload"]["text"], "already watered")
        self.assertEqual(posted["payload"]["timestamp"], record["feedback"][0]["created_at"])
        self.assertNotIn(WEBHOOK_KEY, str(posted["payload"]))

    async def test_retry_backoff_then_delivery_state_and_idempotent_replay(self):
        self.statuses = [500, 599, 204]
        sent = await (await self.notify()).json()
        action = feedback_button(sent["notification_id"])["action"]
        first = await self.client.post(
            "/v1/notifications/actions",
            json={"action": action, "reply_text": "retry me"},
            headers=self.auth(),
        )
        body = await first.json()
        self.assertEqual(body["delivery"]["status"], "delivered")
        self.assertEqual(body["delivery"]["attempts"], 3)
        self.assertEqual(self.delays, list(WEBHOOK_BACKOFF_SECONDS))
        self.assertEqual(len(self.posts), 3)
        again = await self.client.post(
            "/v1/notifications/actions",
            json={"action": action, "reply_text": "retry me"},
            headers=self.auth(),
        )
        self.assertEqual(len(self.posts), 3)
        self.assertEqual((await again.json())["feedback_id"], body["feedback_id"])

    async def test_approval_shape_is_sticky_with_three_actions(self):
        url = "https://github.com/feocco/homelab-functions/pull/111"
        response = await self.notify(approval=True, url=url, tag="eb-test-approve")
        body = await response.json()
        self.assertEqual(response.status, 200)
        data = self.ha.calls[0]["service_data"]["data"]
        notification_id = body["notification_id"]
        self.assertTrue(data["sticky"])
        self.assertEqual(data["tag"], "eb-test-approve")
        self.assertEqual(data["url"], url)
        self.assertEqual(data["clickAction"], url)
        self.assertEqual(
            data["actions"],
            [
                approve_button(notification_id),
                open_button(url),
                feedback_button(notification_id),
            ],
        )
        self.assertNotIn("behavior", data["actions"][0])
        self.assertEqual(data["actions"][1]["action"], "URI")
        self.assertEqual(data["actions"][2]["behavior"], "textInput")

    async def test_approval_requires_url_and_rejects_conflicting_flags(self):
        missing = await self.notify(approval=True, tag="needs-url")
        self.assertEqual(missing.status, 400)
        self.assertEqual((await missing.json())["error"]["detail"], "url")
        url = "https://github.com/feocco/homelab-functions/pull/111"
        buttons = await self.notify(
            approval=True,
            url=url,
            buttons=[{"title": "Other", "action": "OTHER"}],
        )
        self.assertEqual(buttons.status, 400)
        self.assertEqual((await buttons.json())["error"]["detail"], "buttons")
        opted_out = await self.notify(approval=True, url=url, feedback=False)
        self.assertEqual(opted_out.status, 400)
        self.assertEqual((await opted_out.json())["error"]["detail"], "feedback")

    async def test_approval_generates_a_stable_tag_when_omitted(self):
        url = "https://github.com/feocco/homelab-functions/pull/111"
        response = await self.client.post(
            "/v1/notify/joe",
            json={
                "title": "Plant status",
                "message": "Ficus needs water.",
                "approval": True,
                "url": url,
            },
            headers=self.auth(),
        )
        body = await response.json()
        self.assertEqual(response.status, 200)
        data = self.ha.calls[0]["service_data"]["data"]
        self.assertEqual(data["tag"], default_approval_tag(body["notification_id"]))
        listed = await self.client.get(f"/v1/notifications?tag={data['tag']}", headers=self.auth())
        rows = (await listed.json())["notifications"]
        self.assertEqual(rows[0]["id"], body["notification_id"])
        self.assertEqual(rows[0]["tag"], data["tag"])

    async def test_approve_tap_records_feedback_and_replaces_the_notification(self):
        url = "https://github.com/feocco/homelab-functions/pull/111"
        sent = await (await self.notify(approval=True, url=url, tag="eb-test-approve")).json()
        action = approve_button(sent["notification_id"])["action"]
        recorded = await self.client.post(
            "/v1/notifications/actions",
            json={"action": action, "tag": "eb-test-approve"},
            headers=self.auth(),
        )
        body = await recorded.json()
        self.assertEqual(recorded.status, 200)
        history = await (
            await self.client.get("/v1/notifications?tag=eb-test-approve", headers=self.auth())
        ).json()
        record = history["notifications"][0]["feedback"][0]
        self.assertEqual(record["text"], APPROVE_TEXT)
        self.assertEqual(record["who"], "joe/device")
        self.assertEqual(record["kind"], "notification")
        self.assertEqual(record["notification_id"], sent["notification_id"])
        self.assertEqual(record["tags"], ["eb-test-approve", "plant-monitor"])
        self.assertEqual(record["delivery"]["status"], "delivered")
        self.assertEqual(body["feedback_id"], record["id"])
        posted = self.posts[0]["payload"]
        self.assertEqual(posted["text"], "approve")
        self.assertEqual(posted["who"], "joe/device")
        self.assertEqual(posted["tags"], ["eb-test-approve", "plant-monitor"])
        self.assertEqual(posted["notification_id"], sent["notification_id"])
        self.assertEqual(len(self.ha.calls), 2)
        replacement = self.ha.calls[1]["service_data"]
        self.assertEqual(self.ha.calls[1]["notify_service"], "notify.mobile_app_pixel")
        self.assertEqual(replacement["title"], "Approved ✓")
        self.assertEqual(replacement["data"]["tag"], "eb-test-approve")
        self.assertFalse(replacement["data"]["sticky"])
        self.assertEqual(replacement["data"]["actions"], [open_button(url)])

    async def test_approve_double_tap_is_idempotent(self):
        url = "https://github.com/feocco/homelab-functions/pull/111"
        sent = await (await self.notify(approval=True, url=url, tag="eb-test-approve")).json()
        action = approve_button(sent["notification_id"])["action"]
        first = await self.client.post(
            "/v1/notifications/actions",
            json={"action": action, "tag": "eb-test-approve"},
            headers=self.auth(),
        )
        second = await self.client.post(
            "/v1/notifications/actions",
            json={"action": action, "tag": "eb-test-approve"},
            headers=self.auth(),
        )
        first_body = await first.json()
        second_body = await second.json()
        self.assertEqual(first.status, 200)
        self.assertEqual(second.status, 200)
        self.assertEqual(second_body["feedback_id"], first_body["feedback_id"])
        self.assertEqual(len(self.posts), 1)
        listed = await (
            await self.client.get("/v1/notifications?tag=eb-test-approve", headers=self.auth())
        ).json()
        self.assertEqual(len(listed["notifications"][0]["feedback"]), 1)

    async def test_typed_reply_still_works_on_an_approval_notification(self):
        url = "https://github.com/feocco/homelab-functions/pull/111"
        sent = await (await self.notify(approval=True, url=url, tag="eb-test-approve")).json()
        action = feedback_button(sent["notification_id"])["action"]
        recorded = await self.client.post(
            "/v1/notifications/actions",
            json={"action": action, "reply_text": "looks good", "tag": "eb-test-approve"},
            headers=self.auth(),
        )
        body = await recorded.json()
        self.assertEqual(recorded.status, 200)
        history = await (
            await self.client.get("/v1/notifications?tag=eb-test-approve", headers=self.auth())
        ).json()
        record = history["notifications"][0]["feedback"][0]
        self.assertEqual(record["text"], "looks good")
        self.assertEqual(record["who"], "joe")
        self.assertEqual(body["feedback_id"], record["id"])
        self.assertEqual(len(self.ha.calls), 1)

    async def test_ui_and_voice_share_the_audit_and_actions(self):
        self.statuses = [204, 204]
        ui = await self.client.post(
            "/v1/feedback",
            json={
                "kind": "ui",
                "service": "reader",
                "surface": "article",
                "page": "https://reader.home.feocco.com/article/9",
                "route": "/article/9",
                "item_id": "article-9",
                "app_version": "1.4.0",
                "app_commit": "abc1234",
                "text": "Skipped a paragraph.",
            },
            headers={**self.auth(), "User-Agent": "ReaderTest"},
        )
        voice = await self.client.post(
            "/v1/feedback",
            json={
                "kind": "voice",
                "service": "pebble",
                "text": "Lights off",
                "idempotency_key": "voice-1",
            },
            headers=self.auth(),
        )
        ui_body = await ui.json()
        voice_body = await voice.json()
        self.assertEqual(ui.status, 200)
        self.assertEqual(ui_body["feedback"]["kind"], "ui")
        self.assertEqual(ui_body["feedback"]["user_agent"], "ReaderTest")
        self.assertEqual(ui_body["feedback"]["source"]["surface"], "article")
        self.assertEqual(ui_body["feedback"]["delivery"]["status"], "delivered")
        self.assertEqual(self.posts[0]["payload"]["type"], "homelab.feedback.v1")
        self.assertEqual(voice_body["feedback"]["kind"], "voice")
        action = await self.client.post(
            f"/v1/feedback/{ui_body['feedback_id']}/actions",
            json={
                "action": "pr_opened",
                "url": "https://example.test/pull/88",
                "note": "Reader fix",
            },
            headers=self.auth(),
        )
        action_body = await action.json()
        duplicate = await self.client.post(
            f"/v1/feedback/{ui_body['feedback_id']}/actions",
            json={"action": "pr_opened", "url": "https://example.test/pull/88"},
            headers=self.auth(),
        )
        declined = await self.client.post(
            f"/v1/feedback/{ui_body['feedback_id']}/actions",
            json={"action": "declined"},
            headers=self.auth(),
        )
        deployed = await self.client.post(
            f"/v1/feedback/{voice_body['feedback_id']}/actions",
            json={"action": "deployed", "url": "https://example.test/deploy/3"},
            headers=self.auth(),
        )
        triaged = await self.client.post(
            f"/v1/feedback/{ui_body['feedback_id']}/actions",
            json={"action": "triaged", "note": "Looking"},
            headers=self.auth(),
        )
        fetched = await (
            await self.client.get(f"/v1/feedback/{ui_body['feedback_id']}", headers=self.auth())
        ).json()
        listed = await (
            await self.client.get("/v1/feedback?service=reader", headers=self.auth())
        ).json()
        duplicate_body = await duplicate.json()
        self.assertTrue(duplicate_body["duplicate"])
        self.assertEqual(duplicate_body["action_id"], action_body["action_id"])
        self.assertEqual(declined.status, 200)
        self.assertEqual(deployed.status, 200)
        self.assertEqual(triaged.status, 200)
        self.assertEqual(
            [item["action"] for item in fetched["feedback"]["actions"]],
            ["pr_opened", "declined", "triaged"],
        )
        self.assertEqual(listed["feedback"][0]["id"], ui_body["feedback_id"])
        missing_link = await self.client.post(
            f"/v1/feedback/{ui_body['feedback_id']}/actions",
            json={"action": "pr_opened"},
            headers=self.auth(),
        )
        self.assertEqual(missing_link.status, 400)

    async def test_idempotency_conflict_and_rejected_upload(self):
        first = await self.client.post(
            "/v1/feedback",
            json={"kind": "ui", "service": "reader", "text": "One", "idempotency_key": "same"},
            headers=self.auth(),
        )
        conflict = await self.client.post(
            "/v1/feedback",
            json={"kind": "ui", "service": "reader", "text": "Two", "idempotency_key": "same"},
            headers=self.auth(),
        )
        upload = await self.client.post(
            "/v1/feedback",
            json={
                "kind": "ui",
                "service": "reader",
                "text": "Shot",
                "attachment_ref": "data:image/png;base64,aaaa",
            },
            headers=self.auth(),
        )
        self.assertEqual(first.status, 200)
        self.assertEqual(conflict.status, 409)
        self.assertEqual(upload.status, 400)
        self.assertEqual((await upload.json())["error"]["detail"], "attachment_ref")

    async def test_missing_webhook_is_stored_without_a_post(self):
        from homelab.server import CONFIG_KEY

        config = self.app[CONFIG_KEY]
        object.__setattr__(config, "grok_feedback_webhook_url", "")
        object.__setattr__(config, "grok_feedback_webhook_key", "")
        response = await self.client.post(
            "/v1/feedback",
            json={"kind": "ui", "service": "reader", "text": "No webhook"},
            headers=self.auth(),
        )
        body = await response.json()
        self.assertEqual(body["feedback"]["delivery"]["status"], "not_configured")
        self.assertEqual(body["feedback"]["delivery"]["attempts"], 0)
        self.assertEqual(self.posts, [])

    async def test_secrets_stay_out_of_logs_and_widget_source(self):
        import io

        buffer = io.StringIO()
        stream = logging.StreamHandler(buffer)
        logger = logging.getLogger("homelab-functions")
        previous = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(stream)
        try:
            logger.info("probe %s %s", WEBHOOK_KEY, TOKEN)
            await self.client.post(
                "/v1/feedback",
                json={"kind": "ui", "service": "reader", "text": "Logged safely"},
                headers=self.auth(),
            )
        finally:
            logger.removeHandler(stream)
            logger.setLevel(previous)
        text = buffer.getvalue()
        self.assertNotIn(WEBHOOK_KEY, text)
        self.assertNotIn(TOKEN, text)
        self.assertIn("[redacted]", text)
        script = widget_javascript()
        self.assertNotIn("HOMELAB_FUNCTIONS_TOKEN", script)
        self.assertNotIn("Authorization", script)
        self.assertIn('credentials: "include"', script)
        self.assertIn('kind: "ui"', script)
        widget = await self.client.get("/v1/feedback/widget.js")
        self.assertEqual(widget.status, 200)
        self.assertIn("javascript", widget.headers["Content-Type"])
        self.assertNotIn(TOKEN, await widget.text())

    async def test_cross_origin_without_a_token_fails_closed(self):
        denied = await self.client.post(
            "/v1/feedback",
            json={"kind": "ui", "service": "reader", "text": "nope"},
            headers={"Origin": "https://evil.example"},
        )
        allowed = await self.client.post(
            "/v1/feedback",
            json={"kind": "ui", "service": "reader", "text": "nope"},
            headers={"Origin": "https://reader.home.feocco.com"},
        )
        preflight = await self.client.options(
            "/v1/feedback",
            headers={
                "Origin": "https://reader.home.feocco.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(denied.status, 401)
        self.assertNotIn("Access-Control-Allow-Origin", denied.headers)
        self.assertEqual(allowed.status, 401)
        self.assertEqual(
            allowed.headers["Access-Control-Allow-Origin"], "https://reader.home.feocco.com"
        )
        self.assertEqual(preflight.status, 204)
        self.assertEqual(preflight.headers["Access-Control-Allow-Credentials"], "true")

    async def test_same_origin_proxy_adds_the_broker_token(self):
        broker = self.client

        async def proxy(request: web.Request) -> web.Response:
            if request.cookies.get("reader_session") != "ok":
                return web.json_response({"error": {"code": "unauthorized"}}, status=401)
            self.assertNotIn("authorization", {key.lower() for key in request.headers})
            async with request.app["session"].post(
                f"{request.app['broker']}/v1/feedback",
                json=await request.json(),
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as upstream:
                return web.Response(
                    status=upstream.status,
                    body=await upstream.read(),
                    content_type="application/json",
                )

        proxy_app = web.Application()
        proxy_app.router.add_post("/v1/feedback", proxy)
        proxy_app["session"] = self.client.session
        proxy_app["broker"] = ""
        runner = web.AppRunner(proxy_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        proxy_app["broker"] = str(self.client.make_url("")).rstrip("/")
        import aiohttp

        async with aiohttp.ClientSession() as session:
            anonymous = await session.post(
                f"http://127.0.0.1:{port}/v1/feedback",
                json={"kind": "ui", "service": "reader", "text": "from the page"},
            )
            signed_in = await session.post(
                f"http://127.0.0.1:{port}/v1/feedback",
                json={
                    "kind": "ui",
                    "service": "reader",
                    "surface": "article",
                    "text": "from the page",
                    "page": "https://reader.home.feocco.com/article/9",
                    "route": "/article/9",
                },
                cookies={"reader_session": "ok"},
            )
            signed_body = await signed_in.json()
        await runner.cleanup()
        self.assertEqual(anonymous.status, 401)
        self.assertEqual(signed_in.status, 200)
        self.assertEqual(signed_body["feedback"]["service"], "reader")
        self.assertEqual(signed_body["feedback"]["text"], "from the page")
        self.assertTrue(broker)


class FeedbackEnvTests(unittest.TestCase):
    def test_process_env_is_unprefixed_and_actions_secret_names_are_ignored(self):
        with patch.dict(
            os.environ,
            {
                "HA_URL": "https://ha.example.test",
                "HA_LONG_LIVED_TOKEN": "ha-token",
                "HA_NOTIFY_JOE_SERVICE": "notify.mobile_app_pixel",
                "HA_NOTIFY_JESS_SERVICE": "notify.mobile_app_jess",
                "HOMELAB_FUNCTIONS_TOKEN": TOKEN,
                FEEDBACK_WEBHOOK_URL_SECRET: "https://wrong.example/secret-url",
                FEEDBACK_WEBHOOK_KEY_SECRET: "prefixed-secret-key-should-not-be-read",
                FEEDBACK_WEBHOOK_URL_ENV: "https://hooks.example.test/feedback",
                FEEDBACK_WEBHOOK_KEY_ENV: "container-process-key",
            },
            clear=True,
        ):
            config = Config.from_env()
        self.assertEqual(config.grok_feedback_webhook_url, "https://hooks.example.test/feedback")
        self.assertEqual(config.grok_feedback_webhook_key, "container-process-key")
        self.assertNotEqual(FEEDBACK_WEBHOOK_URL_ENV, FEEDBACK_WEBHOOK_URL_SECRET)
        self.assertTrue(FEEDBACK_WEBHOOK_URL_SECRET.startswith("HOMELAB_FUNCTIONS__"))

    def test_widget_contract_strings(self):
        script = widget_javascript()
        for needle in (
            "data-service",
            "data-surface",
            "data-item-id",
            "data-app-commit",
            "data-app-version",
            "prefers-reduced-motion",
            "prefers-color-scheme",
            "aria-expanded",
            "focus-visible",
            "attachShadow",
        ):
            self.assertIn(needle, script)


class RecorderFeedbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_mobile_event_uses_the_same_reply_path(self):
        from aiohttp.test_utils import TestClient, TestServer
        from homelab.action_recorder import NotificationActionRecorder
        from homelab.home_assistant import HomeAssistantConfig
        from homelab.server import LEDGER_KEY, _capture_recorded_reply

        posts = []

        async def poster(url, key, payload, timeout):
            posts.append(payload)
            return 204

        async def sleep(_seconds):
            return None

        with TemporaryDirectory() as tmp:
            app = create_app(
                build_config(Path(tmp)),
                ha_client=cast(HomeAssistantClient, FakeHomeAssistant()),
                feedback_poster=poster,
                feedback_sleep=sleep,
            )

            async def on_recorded(event, result):
                await _capture_recorded_reply(app, event, result)

            recorder = NotificationActionRecorder(
                app[LEDGER_KEY],
                HomeAssistantConfig(
                    ha_url="https://ha.example.test", ha_long_lived_token="ha-token-value-long"
                ),
                on_recorded=on_recorded,
            )
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                sent = await (
                    await client.post(
                        "/v1/notify/joe",
                        json={"title": "Hi", "message": "There", "tag": "mobile-1"},
                        headers={"Authorization": f"Bearer {TOKEN}"},
                    )
                ).json()
                await recorder.handle_event(
                    {
                        "event_type": "mobile_app_notification_action",
                        "data": {
                            "action": feedback_button(sent["notification_id"])["action"],
                            "reply_text": "from the phone",
                            "tag": "mobile-1",
                        },
                    }
                )
                history = await (
                    await client.get(
                        "/v1/notifications?tag=mobile-1",
                        headers={"Authorization": f"Bearer {TOKEN}"},
                    )
                ).json()
            finally:
                await client.close()
        self.assertEqual(history["notifications"][0]["feedback"][0]["text"], "from the phone")
        self.assertEqual(posts[0]["type"], "homelab.notification_feedback.v1")
        self.assertEqual(posts[0]["text"], "from the phone")


class FeedbackWebhookLogTests(unittest.IsolatedAsyncioTestCase):
    async def _deliver(self, *, url=WEBHOOK_URL, key=WEBHOOK_KEY, poster=None):
        async def sleep(_seconds):
            return None

        async def ok_poster(_url, _key, _payload, _timeout):
            return 204

        return await deliver_feedback(
            url=url,
            key=key,
            record={
                "id": 7,
                "kind": "ui",
                "service": "reader",
                "text": "logged safely",
                "created_at": "2026-11-30T02:13:34+00:00",
                "source": "api",
            },
            poster=poster or ok_poster,
            sleep=sleep,
            timeout=1,
        )

    def _webhook_records(self, captured):
        return [record for record in captured.records if "feedback webhook" in record.getMessage()]

    async def test_delivered_webhook_is_debug_and_omits_the_error_token(self):
        logger = logging.getLogger("homelab-functions")
        previous = logger.level
        logger.setLevel(logging.INFO)
        self.addCleanup(logger.setLevel, previous)
        with self.assertNoLogs("homelab-functions", level=logging.INFO):
            quiet = await self._deliver()
        self.assertEqual(quiet["status"], "delivered")
        self.assertEqual(quiet["attempts"], 1)
        self.assertEqual(quiet["last_error"], "")

        with self.assertLogs("homelab-functions", level=logging.DEBUG) as captured:
            delivery = await self._deliver()
        records = self._webhook_records(captured)
        self.assertEqual(len(records), 1)
        rendered = f"{records[0].levelname}:{records[0].name}:{records[0].getMessage()}"
        self.assertEqual(records[0].levelno, logging.DEBUG)
        self.assertEqual(delivery["status"], "delivered")
        self.assertIn("feedback_id=7", rendered)
        self.assertIn("status=delivered", rendered)
        self.assertIn("attempts=1", rendered)
        self.assertNotIn("error", rendered.lower())

    async def test_failed_webhook_stays_a_warning_with_the_reason(self):
        async def fail_poster(_url, _key, _payload, _timeout):
            return 503

        with self.assertLogs("homelab-functions", level=logging.DEBUG) as captured:
            delivery = await self._deliver(poster=fail_poster)
        records = self._webhook_records(captured)
        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["attempts"], 3)
        self.assertEqual(delivery["last_error"], "http_503")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelno, logging.WARNING)
        self.assertIn("status=failed", records[0].getMessage())
        self.assertIn("error=http_503", records[0].getMessage())

    async def test_not_configured_webhook_stays_a_warning(self):
        with self.assertLogs("homelab-functions", level=logging.DEBUG) as captured:
            delivery = await self._deliver(url="", key="")
        records = self._webhook_records(captured)
        self.assertEqual(delivery["status"], "not_configured")
        self.assertEqual(delivery["attempts"], 0)
        self.assertEqual(delivery["last_error"], "")
        self.assertEqual(len(records), 1)
        self.assertGreaterEqual(records[0].levelno, logging.WARNING)
        self.assertIn("status=not_configured", records[0].getMessage())
        self.assertNotIn("error=", records[0].getMessage())


def logging_calls_with_error_field(source: str) -> list[int]:
    """Line numbers of log calls whose format text contains ``error=``.

    Scrapers match that token even when the value is empty. Append it only
    after a non-empty reason, in ``homelab.feedback._log_delivery``.
    """

    tree = ast.parse(source)
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr not in {"debug", "info", "warning", "error", "exception", "critical"}:
            continue
        if node.args and _expr_contains_error_field(node.args[0]):
            lines.append(node.lineno)
    return lines


def _expr_contains_error_field(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return "error=" in node.value
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and "error=" in part.value
            for part in node.values
        )
    return False


class FeedbackLogFormatTests(unittest.TestCase):
    def test_log_calls_do_not_format_an_error_field(self):
        root = Path(__file__).resolve().parents[1] / "homelab"
        found: list[str] = []
        for path in sorted(root.glob("*.py")):
            lines = logging_calls_with_error_field(path.read_text(encoding="utf-8"))
            found.extend(f"{path.name}:{line}" for line in lines)
        self.assertEqual(
            found,
            [],
            "Do not put error= in a log format. Scrapers match an empty error= "
            "field. Append error=<reason> in homelab.feedback._log_delivery only "
            "when the reason is non-empty.",
        )


class ApprovalHelperTests(unittest.TestCase):
    def test_approve_action_parses_like_feedback_actions(self):
        action = approve_button(42)["action"]
        self.assertTrue(is_approve_action(action))
        self.assertFalse(is_approve_action(feedback_button(42)["action"]))
        self.assertEqual(notification_id_from_action(action), 42)
        self.assertEqual(device_who("joe"), "joe/device")
        self.assertEqual(device_who(None), "unknown/device")

    def test_apply_notification_actions_fills_the_approval_shape(self):
        updated = apply_notification_actions(
            {
                "title": "Need a yes",
                "message": "Merge #111?",
                "approval": True,
                "url": "https://example.test/pull/111",
            },
            9,
        )
        self.assertEqual(updated["tag"], default_approval_tag(9))
        self.assertEqual(
            updated["buttons"],
            [
                approve_button(9),
                open_button("https://example.test/pull/111"),
                feedback_button(9),
            ],
        )
