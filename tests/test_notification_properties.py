"""Property checks for the notification ledger.

The same safety properties as specs/notification/Notification.tla, evaluated
on NotificationLedger and on notify_joe / notify_jess. Sequences are generated
by Hypothesis. Each HTTP call is one step, so a failed notify is already a
failed row before the next step. The known gaps are marked xfail(strict=True).
A fix makes that test fail until the mark is removed. The in-call tap is
split. The action is attached, and finish_notification then writes sent.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer
from homelab.action_recorder import record_notification_action_event
from homelab.notification_ledger import NotificationLedger
from homelab.server import LEDGER_KEY, Config, HomeAssistantClient, HomeAssistantError, create_app
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

AUTH = {"Authorization": "Bearer secret"}
JOE_SERVICE = "notify.mobile_app_pixel"
JESS_SERVICE = "notify.mobile_app_jwellz2"


def event_key(
    action: str, tag: str | None, group: str | None, event: dict[str, Any] | None
) -> tuple:
    """Dedup key used by NotificationLedger._existing_action."""

    return (
        action,
        tag or "",
        group or "",
        json.dumps(event or {}, sort_keys=True, separators=(",", ":"), default=str),
    )


def stored_actions(ledger: NotificationLedger) -> list[sqlite3.Row]:
    connection = sqlite3.connect(ledger.path)
    connection.row_factory = sqlite3.Row
    try:
        return list(connection.execute("SELECT * FROM notification_actions ORDER BY id"))
    finally:
        connection.close()


def no_dangling_action(notes: list[dict[str, Any]], actions: list[sqlite3.Row]) -> bool:
    """An action's notification id is null or a notification that was stored."""

    ids = {note["id"] for note in notes}
    return all(row["notification_id"] is None or row["notification_id"] in ids for row in actions)


def responded_matches_actions(notes: list[dict[str, Any]]) -> bool:
    """A stored row is responded exactly when it has an attached action."""

    return all((note["status"] == "responded") == bool(note["actions"]) for note in notes)


def attachment_matches_tag_and_group(notes: list[dict[str, Any]]) -> bool:
    """An attached action uses the notification's tag, and its group when it sent one."""

    for note in notes:
        for action in note["actions"]:
            if action["tag"] != note["tag"]:
                return False
            if action["group"] is not None and action["group"] != note["group"]:
                return False
    return True


def one_row_per_action_key(actions: list[sqlite3.Row]) -> bool:
    """The same action, tag, group, and event is stored once."""

    seen: set[tuple] = set()
    for row in actions:
        key = (row["action"], row["tag"] or "", row["group_name"] or "", row["event_json"])
        if key in seen:
            return False
        seen.add(key)
    return True


@dataclass
class ShadowNote:
    id: int
    status: str
    tag: str | None
    group: str | None
    ever_responded: bool = False
    actions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ShadowAction:
    id: int
    action: str
    tag: str | None
    group: str | None
    event: dict[str, Any]
    notification_id: int | None


class ShadowLedger:
    """Sequential reading of notify_recipient and record_action.

    Each notify attempt is begin_notification, then finish_notification or
    fail_notification, with no tap in between. A failed row stays failed.
    The tag matcher skips status failed, as _latest_matching_notification_id
    does. record_sent is the credit path and is not used here.
    """

    def __init__(self) -> None:
        self.notes: list[ShadowNote] = []
        self.actions: list[ShadowAction] = []

    def finish(self, tag: str | None, group: str | None) -> ShadowNote:
        return self._append(tag, group, "sent")

    def fail(self, tag: str | None, group: str | None) -> ShadowNote:
        return self._append(tag, group, "failed")

    def _append(self, tag: str | None, group: str | None, status: str) -> ShadowNote:
        note = ShadowNote(id=len(self.notes) + 1, status=status, tag=tag, group=group)
        self.notes.append(note)
        return note

    def record_action(
        self,
        action: str,
        tag: str | None,
        group: str | None,
        event: dict[str, Any] | None,
    ) -> ShadowAction:
        payload = event or {}
        key = event_key(action, tag, group, payload)
        for existing in self.actions:
            if event_key(existing.action, existing.tag, existing.group, existing.event) == key:
                return existing
        match: ShadowNote | None = None
        if tag:
            for note in self.notes:
                if note.status == "failed":
                    continue
                if note.tag == tag and (group is None or note.group == group):
                    match = note
        recorded = ShadowAction(
            id=len(self.actions) + 1,
            action=action,
            tag=tag,
            group=group,
            event=payload,
            notification_id=match.id if match else None,
        )
        self.actions.append(recorded)
        if match is not None:
            match.status = "responded"
            match.ever_responded = True
            match.actions.append({"action": action, "tag": tag, "group": group, "event": payload})
        return recorded


class FakeHomeAssistant:
    def __init__(self) -> None:
        self.mode = "ok"
        self.calls = 0
        self.services: list[str] = []

    async def send_notification(self, service_data: dict[str, Any], *, notify_service: str) -> str:
        self.calls += 1
        self.services.append(notify_service)
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "error":
            raise HomeAssistantError("rejected")
        return "ctx-1"


def make_config(root: Path) -> Config:
    return Config(
        ha_url="https://example.ui.nabu.casa",
        ha_long_lived_token="ha-token",
        ha_notify_joe_service=JOE_SERVICE,
        ha_notify_jess_service=JESS_SERVICE,
        homelab_functions_token="secret",
        notification_ledger_path=str(root / "notifications.sqlite3"),
        notification_action_recorder_enabled=False,
        pebble_ledger_path=str(root / "pebble.sqlite3"),
        pebble_audio_dir=str(root / "pebble-audio"),
    )


class NotifyFlow(RuleBasedStateMachine):
    """Random notify, record, and list steps against the real broker routes."""

    def __init__(self) -> None:
        super().__init__()
        self.tmpdir = TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.fake = FakeHomeAssistant()
        self.app = create_app(make_config(root), ha_client=cast(HomeAssistantClient, self.fake))
        self.ledger: NotificationLedger = self.app[LEDGER_KEY]
        self.loop = asyncio.new_event_loop()
        self.client = self.loop.run_until_complete(self._open_client())
        self.shadow = ShadowLedger()
        self.attempts = 0
        self.ever_responded: set[int] = set()

    async def _open_client(self) -> TestClient:
        client = TestClient(TestServer(self.app))
        await client.start_server()
        return client

    def teardown(self) -> None:
        self.loop.run_until_complete(self.client.close())
        self.loop.close()
        self.tmpdir.cleanup()

    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    @rule(
        recipient=st.sampled_from(["joe", "jess"]),
        tag=st.sampled_from([None, "t1", "t2"]),
        group=st.sampled_from([None, "g1", "g2"]),
        outcome=st.sampled_from(["ok", "timeout", "error"]),
    )
    def notify(self, recipient: str, tag: str | None, group: str | None, outcome: str) -> None:
        self.fake.mode = outcome
        calls_before = self.fake.calls
        body: dict[str, Any] = {"title": "Incident", "message": "Needs a look"}
        if tag is not None:
            body["tag"] = tag
        if group is not None:
            body["group"] = group
        response = self.run(self.client.post(f"/v1/notify/{recipient}", json=body, headers=AUTH))
        payload = self.run(response.json())
        self.attempts += 1
        assert self.fake.calls == calls_before + 1
        expected_service = JOE_SERVICE if recipient == "joe" else JESS_SERVICE
        assert self.fake.services[-1] == expected_service
        if outcome == "ok":
            assert response.status == 200
            assert payload["status"] == "sent"
            note = self.shadow.finish(tag, group)
            assert payload["notification_id"] == note.id
        elif outcome == "timeout":
            assert response.status == 504
            assert payload["error"]["code"] == "ha_timeout"
            self.shadow.fail(tag, group)
        else:
            assert response.status == 502
            assert payload["error"]["code"] == "ha_error"
            self.shadow.fail(tag, group)

    @rule(
        action=st.sampled_from(["approve", "ignore"]),
        tag=st.sampled_from([None, "t1", "t2"]),
        group=st.sampled_from([None, "g1", "g2"]),
        event_n=st.sampled_from([1, 2]),
        via=st.sampled_from(["http", "recorder"]),
    )
    def record(
        self, action: str, tag: str | None, group: str | None, event_n: int, via: str
    ) -> None:
        event = {"n": event_n}
        if via == "http":
            body: dict[str, Any] = {"action": action, "event": event}
            if tag is not None:
                body["tag"] = tag
            if group is not None:
                body["group"] = group
            expected = self.shadow.record_action(action, tag, group, event)
            response = self.run(
                self.client.post("/v1/notifications/actions", json=body, headers=AUTH)
            )
            payload = self.run(response.json())
            assert response.status == 200
            assert payload["status"] == "recorded"
            assert payload["action_id"] == expected.id
            assert payload["notification_id"] == expected.notification_id
        else:
            data: dict[str, Any] = {"action": action, "n": event_n}
            if tag is not None:
                data["tag"] = tag
            if group is not None:
                data["group"] = group
            # The recorder stores the whole mobile-app data object as the event.
            expected = self.shadow.record_action(action, tag, group, data)
            result = record_notification_action_event(
                self.ledger,
                {"event_type": "mobile_app_notification_action", "data": data},
            )
            assert result is not None
            assert result["action_id"] == expected.id
            assert result["notification_id"] == expected.notification_id

    @rule(
        limit=st.sampled_from([0, 1, 50, 100, 1000]),
        tag=st.sampled_from([None, "t1", "t2"]),
        group=st.sampled_from([None, "g1", "g2"]),
    )
    def listing_respects_filter_and_limit(
        self, limit: int, tag: str | None, group: str | None
    ) -> None:
        query = [f"limit={limit}"]
        if tag is not None:
            query.append(f"tag={tag}")
        if group is not None:
            query.append(f"group={group}")
        response = self.run(self.client.get("/v1/notifications?" + "&".join(query), headers=AUTH))
        payload = self.run(response.json())
        assert response.status == 200
        rows = payload["notifications"]
        clamped = max(1, min(limit, 100))
        assert len(rows) <= clamped
        assert [row["id"] for row in rows] == sorted((row["id"] for row in rows), reverse=True)
        for row in rows:
            if tag is not None:
                assert row["tag"] == tag
            if group is not None:
                assert row["group"] == group

    @invariant()
    def safety(self) -> None:
        notes = self.ledger.list_notifications(limit=100)
        actions = stored_actions(self.ledger)
        assert len(notes) == self.attempts
        assert no_dangling_action(notes, actions)
        assert responded_matches_actions(notes)
        assert attachment_matches_tag_and_group(notes)
        assert one_row_per_action_key(actions)
        for note in notes:
            assert note["status"] in {"sent", "responded", "failed"}
            if note["status"] == "failed":
                assert note["actions"] == []
            if note["status"] == "responded":
                self.ever_responded.add(note["id"])
            if note["id"] in self.ever_responded:
                assert note["status"] == "responded"
            shadow = self.shadow.notes[note["id"] - 1]
            assert note["status"] == shadow.status
            assert note["tag"] == shadow.tag
            assert note["group"] == shadow.group
            assert [item["action"] for item in note["actions"]] == [
                item["action"] for item in shadow.actions
            ]


NotifyFlowCase = NotifyFlow.TestCase
NotifyFlowCase.settings = settings(
    derandomize=True,
    max_examples=12,
    stateful_step_count=8,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


class SequentialLedgerProperties(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = TemporaryDirectory()
        self.ledger = NotificationLedger(str(Path(self.tmpdir.name) / "notifications.sqlite3"))

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_replaying_the_same_action_stores_one_row(self) -> None:
        self.ledger.record_sent(
            {"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"},
            {},
            ha_context_id="ctx",
        )
        event = {"n": 1}
        first = self.ledger.record_action(
            {"action": "approve", "tag": "t1", "group": "g1", "event": event}
        )
        second = self.ledger.record_action(
            {"action": "approve", "tag": "t1", "group": "g1", "event": event}
        )

        self.assertEqual(first["action_id"], second["action_id"])
        self.assertTrue(one_row_per_action_key(stored_actions(self.ledger)))
        note = self.ledger.get_notification(1)
        self.assertIsNotNone(note)
        assert note is not None
        self.assertEqual(note["status"], "responded")
        self.assertEqual(len(note["actions"]), 1)

    def test_a_different_event_is_a_second_action(self) -> None:
        self.ledger.record_sent(
            {"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"},
            {},
            ha_context_id="ctx",
        )
        self.ledger.record_action(
            {"action": "approve", "tag": "t1", "group": "g1", "event": {"n": 1}}
        )
        self.ledger.record_action(
            {"action": "ignore", "tag": "t1", "group": "g1", "event": {"n": 1}}
        )

        note = self.ledger.get_notification(1)
        assert note is not None
        self.assertEqual(note["status"], "responded")
        self.assertEqual([item["action"] for item in note["actions"]], ["approve", "ignore"])

    def test_group_and_missing_tag_follow_the_matcher(self) -> None:
        first = self.ledger.record_sent(
            {"title": "A", "message": "a", "tag": "t1", "group": "g1"},
            {},
            ha_context_id=None,
        )
        second = self.ledger.record_sent(
            {"title": "B", "message": "b", "tag": "t1", "group": "g2"},
            {},
            ha_context_id=None,
        )
        matched = self.ledger.record_action(
            {"action": "approve", "tag": "t1", "group": "g1", "event": {}}
        )
        latest = self.ledger.record_action({"action": "ignore", "tag": "t1", "event": {}})
        unattached = self.ledger.record_action({"action": "approve", "event": {}})

        self.assertEqual(matched["notification_id"], first["id"])
        self.assertEqual(latest["notification_id"], second["id"])
        self.assertIsNone(unattached["notification_id"])
        notes = self.ledger.list_notifications(limit=10)
        self.assertTrue(attachment_matches_tag_and_group(notes))
        self.assertTrue(no_dangling_action(notes, stored_actions(self.ledger)))

    def test_tag_match_skips_a_later_failed_row(self) -> None:
        sent = {"title": "Sent", "message": "s", "tag": "t1", "group": "g1"}
        sent_id = self.ledger.begin_notification(sent)
        self.ledger.finish_notification(sent_id, sent, {}, ha_context_id="ctx")
        failed = {"title": "Failed", "message": "f", "tag": "t1", "group": "g1"}
        failed_id = self.ledger.begin_notification(failed)
        self.ledger.fail_notification(failed_id)

        attached = self.ledger.record_action(
            {"action": "approve", "tag": "t1", "group": "g1", "event": {}}
        )
        failed_note = self.ledger.get_notification(failed_id)

        self.assertEqual(attached["notification_id"], sent_id)
        assert failed_note is not None
        self.assertEqual(failed_note["status"], "failed")
        self.assertEqual(failed_note["actions"], [])

    def test_a_lone_failed_row_is_not_tag_matched(self) -> None:
        notification = {"title": "Failed", "message": "f", "tag": "t1", "group": "g1"}
        notification_id = self.ledger.begin_notification(notification)
        self.ledger.fail_notification(notification_id)

        missed = self.ledger.record_action(
            {"action": "approve", "tag": "t1", "group": "g1", "event": {}}
        )
        note = self.ledger.get_notification(notification_id)

        self.assertIsNone(missed["notification_id"])
        assert note is not None
        self.assertEqual(note["status"], "failed")
        self.assertEqual(note["actions"], [])

    def test_fail_after_a_tap_leaves_responded(self) -> None:
        notification = {"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"}
        notification_id = self.ledger.begin_notification(notification)
        self.ledger.record_action(
            {"action": "approve", "tag": "t1", "group": "g1", "event": {"n": 1}}
        )
        self.ledger.fail_notification(notification_id)
        note = self.ledger.get_notification(notification_id)

        assert note is not None
        self.assertEqual(note["status"], "responded")
        self.assertEqual([item["action"] for item in note["actions"]], ["approve"])

    def test_an_explicit_id_attaches_to_a_failed_row(self) -> None:
        notification = {"title": "Failed", "message": "f", "tag": "t1", "group": "g1"}
        notification_id = self.ledger.begin_notification(notification)
        self.ledger.fail_notification(notification_id)

        attached = self.ledger.record_action(
            {
                "action": "approve",
                "tag": "t1",
                "notification_id": notification_id,
                "event": {},
            }
        )
        note = self.ledger.get_notification(notification_id)

        self.assertEqual(attached["notification_id"], notification_id)
        assert note is not None
        self.assertEqual(note["status"], "responded")
        self.assertEqual([item["action"] for item in note["actions"]], ["approve"])


class NotifyAttemptProperties(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = TemporaryDirectory()
        self.fake = FakeHomeAssistant()
        self.app = create_app(
            make_config(Path(self.tmpdir.name)),
            ha_client=cast(HomeAssistantClient, self.fake),
        )
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.tmpdir.cleanup()

    async def test_a_failed_attempt_makes_one_call_and_keeps_a_failed_row(self) -> None:
        self.fake.mode = "timeout"
        timeout = await self.client.post(
            "/v1/notify/joe",
            json={"title": "Incident", "message": "disk", "tag": "t1"},
            headers=AUTH,
        )
        self.fake.mode = "error"
        rejected = await self.client.post(
            "/v1/notify/jess",
            json={"title": "Incident", "message": "disk", "tag": "t1"},
            headers=AUTH,
        )
        listed = await self.client.get("/v1/notifications", headers=AUTH)
        notes = (await listed.json())["notifications"]
        recorded = await self.client.post(
            "/v1/notifications/actions",
            json={"action": "approve", "tag": "t1", "event": {"n": 1}},
            headers=AUTH,
        )
        recorded_body = await recorded.json()
        again = await self.client.get("/v1/notifications", headers=AUTH)
        after = (await again.json())["notifications"]

        self.assertEqual(timeout.status, 504)
        self.assertEqual(rejected.status, 502)
        self.assertEqual(self.fake.calls, 2)
        self.assertEqual([note["id"] for note in notes], [2, 1])
        self.assertEqual([note["status"] for note in notes], ["failed", "failed"])
        self.assertEqual(recorded.status, 200)
        self.assertIsNone(recorded_body["notification_id"])
        self.assertEqual([note["status"] for note in after], ["failed", "failed"])

    async def test_each_successful_post_is_its_own_delivery(self) -> None:
        first = await self.client.post(
            "/v1/notify/joe",
            json={"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"},
            headers=AUTH,
        )
        second = await self.client.post(
            "/v1/notify/jess",
            json={"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"},
            headers=AUTH,
        )

        self.assertEqual(first.status, 200)
        self.assertEqual(second.status, 200)
        self.assertEqual(self.fake.calls, 2)
        self.assertEqual(self.fake.services, [JOE_SERVICE, JESS_SERVICE])
        listed = await self.client.get("/v1/notifications?tag=t1", headers=AUTH)
        notes = (await listed.json())["notifications"]
        self.assertEqual(len(notes), 2)
        self.assertEqual({note["status"] for note in notes}, {"sent"})


class KnownLedgerGaps(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = TemporaryDirectory()
        self.ledger = NotificationLedger(str(Path(self.tmpdir.name) / "notifications.sqlite3"))

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "record_action checks for an existing row and inserts on a later "
            "connection, so two overlapping calls store the same tap twice. "
            "See specs/notification/traces/duplicate-action.txt."
        ),
    )
    def test_overlapping_record_action_stores_one_row(self) -> None:
        self.ledger.record_sent(
            {"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"},
            {},
            ha_context_id="ctx",
        )
        barrier = threading.Barrier(2)
        original = NotificationLedger._existing_action

        def pause_after_check(this: NotificationLedger, *args: Any, **kwargs: Any) -> Any:
            result = original(this, *args, **kwargs)
            barrier.wait(timeout=5)
            return result

        def record() -> None:
            self.ledger.record_action(
                {"action": "approve", "tag": "t1", "group": "g1", "event": {"n": 1}}
            )

        with patch.object(NotificationLedger, "_existing_action", pause_after_check):
            threads = [threading.Thread(target=record) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertTrue(one_row_per_action_key(stored_actions(self.ledger)))

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "list_notifications reads the row, then reads actions on a second "
            "connection. A tap committed between the reads is returned with "
            "status sent. See specs/notification/traces/torn-list.txt."
        ),
    )
    def test_list_status_agrees_with_actions(self) -> None:
        self.ledger.record_sent(
            {"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"},
            {},
            ha_context_id="ctx",
        )
        barrier = threading.Barrier(2)
        inserted = threading.Event()
        original = NotificationLedger._actions_for_notification
        entered = False

        def pause_before_actions(this: NotificationLedger, notification_id: int) -> Any:
            nonlocal entered
            if not entered:
                entered = True
                barrier.wait(timeout=5)
                inserted.wait(timeout=5)
            return original(this, notification_id)

        def record() -> None:
            barrier.wait(timeout=5)
            self.ledger.record_action(
                {"action": "approve", "tag": "t1", "group": "g1", "event": {"n": 1}}
            )
            inserted.set()

        writer = threading.Thread(target=record)
        with patch.object(NotificationLedger, "_actions_for_notification", pause_before_actions):
            writer.start()
            listed = self.ledger.list_notifications(limit=10)
            writer.join()

        self.assertTrue(responded_matches_actions(listed))

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "_latest_matching_notification_id and the insert use different "
            "connections. A newer row committed between them keeps the older "
            "id. See specs/notification/traces/stale-match.txt."
        ),
    )
    def test_action_attaches_to_the_latest_row_present_at_insert(self) -> None:
        self.ledger.record_sent(
            {"title": "Incident", "message": "first", "tag": "t1", "group": "g1"},
            {},
            ha_context_id="ctx-1",
        )
        ready = threading.Event()
        release = threading.Event()
        original = NotificationLedger._latest_matching_notification_id

        def pause_after_lookup(
            this: NotificationLedger, *, tag: str | None, group: str | None
        ) -> Any:
            found = original(this, tag=tag, group=group)
            ready.set()
            if not release.wait(timeout=5):
                raise TimeoutError("second notification was not recorded")
            return found

        result: dict[str, Any] = {}

        def record() -> None:
            result["value"] = self.ledger.record_action(
                {"action": "approve", "tag": "t1", "group": "g1", "event": {"n": 1}}
            )

        with patch.object(
            NotificationLedger, "_latest_matching_notification_id", pause_after_lookup
        ):
            worker = threading.Thread(target=record)
            worker.start()
            if not ready.wait(timeout=5):
                release.set()
                worker.join()
                self.fail("lookup did not run")
            newer = self.ledger.record_sent(
                {"title": "Incident", "message": "second", "tag": "t1", "group": "g1"},
                {},
                ha_context_id="ctx-2",
            )
            release.set()
            worker.join()

        self.assertEqual(result["value"]["notification_id"], newer["id"])


class TapDuringAccept(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = TemporaryDirectory()
        self.ledger = NotificationLedger(str(Path(self.tmpdir.name) / "notifications.sqlite3"))
        ledger = self.ledger

        class AcceptThenTap:
            async def send_notification(
                self, service_data: dict[str, Any], *, notify_service: str
            ) -> str:
                ledger.record_action(
                    {"action": "approve", "tag": "t1", "group": "g1", "event": {"n": 1}}
                )
                return "ctx"

        self.app = create_app(
            make_config(Path(self.tmpdir.name)),
            ha_client=cast(HomeAssistantClient, AcceptThenTap()),
            ledger=self.ledger,
        )
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.tmpdir.cleanup()

    async def _notify(self) -> tuple[Any, dict[str, Any]]:
        response = await self.client.post(
            "/v1/notify/joe",
            json={"title": "Incident", "message": "disk", "tag": "t1", "group": "g1"},
            headers=AUTH,
        )
        listed = await self.client.get("/v1/notifications?tag=t1", headers=AUTH)
        note = (await listed.json())["notifications"][0]
        return response, note

    async def test_tap_during_the_call_is_attached(self) -> None:
        response, note = await self._notify()

        self.assertEqual(response.status, 200)
        self.assertEqual([item["action"] for item in note["actions"]], ["approve"])

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "finish_notification writes status sent with no status predicate, "
            "so a tap that attached during the pending window is stored and "
            "the row is sent. See specs/notification/traces/finish-clobbers-responded.txt."
        ),
    )
    async def test_tap_during_the_call_stays_responded(self) -> None:
        _response, note = await self._notify()

        self.assertEqual([item["action"] for item in note["actions"]], ["approve"])
        self.assertEqual(note["status"], "responded")
        self.assertTrue(responded_matches_actions([note]))
