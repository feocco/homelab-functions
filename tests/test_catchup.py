import logging
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from aiohttp.test_utils import TestClient, TestServer
from homelab.catchup import (
    AUDIO_LIFETIME,
    REPLY_WINDOW,
    CatchupError,
    CatchupStore,
    is_catchup_request,
    spoken_script,
    trailing_question,
)
from homelab.pebble import SecretRedactingFilter
from homelab.server import HomeAssistantClient, create_app

from test_pebble_relay import BROKER, RING, FakeForwarder, make_config, recorded_at

MP3 = b"ID3" + b"\x00" * 2048


class FakeSpeech:
    def __init__(self, *, fail_times: int = 0):
        self.scripts = []
        self.fail_times = fail_times

    async def speak(self, text):
        self.scripts.append(text)
        if len(self.scripts) <= self.fail_times:
            raise CatchupError("tts_failed", "Grok speech failed with status 503")
        return MP3


class FakeHomeAssistant:
    def __init__(self):
        self.sent = []

    async def send_notification(self, service_data, *, notify_service):
        self.sent.append((notify_service, service_data))
        return "context-1"


class PhraseTests(unittest.TestCase):
    def test_whole_utterance_catch_up_phrases_match(self):
        for text in (
            "Catch me up.",
            "hey bot, catch me up",
            "Okay, catch up!",
            "What did I miss?",
            "catchup",
        ):
            self.assertTrue(is_catchup_request(text), text)

    def test_notes_that_mention_catching_up_still_go_to_bot(self):
        for text in (
            "Remind me to catch up with Sam",
            "catch me up on the PR later",
            "",
            "lights off",
        ):
            self.assertFalse(is_catchup_request(text), text)

    def test_trailing_question_is_the_last_sentence_only(self):
        self.assertEqual(
            trailing_question("PR 91 is green. Should I merge it?"), "Should I merge it?"
        )
        self.assertIsNone(trailing_question("Is it green? Yes, it merged."))

    def test_spoken_script_drops_markdown_and_links(self):
        store = CatchupStore(":memory:", "/tmp/unused")
        status = store.post_status("**PR** is up at https://github.com/x/y/pull/1. Merge it?")
        script = spoken_script(status)
        self.assertNotIn("http", script)
        self.assertNotIn("*", script)
        self.assertIn("Merge it?", script)
        self.assertIn("hold the ring", script)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = CatchupStore(str(root / "db.sqlite3"), str(root / "audio"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_reply_window_closes_and_a_question_is_answered_once(self):
        asked = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)
        status = self.store.post_status("Merge it?")
        self.store.mark_asked(status, now=asked)
        self.assertIsNone(
            self.store.link_reply("late", now=asked + REPLY_WINDOW + timedelta(seconds=1))
        )
        link = self.store.link_reply("e1", now=asked + timedelta(minutes=5))
        assert link is not None
        self.assertEqual(link.question_id, status.question_id)
        self.assertEqual(self.store.link_reply("e1", now=asked + timedelta(minutes=6)), link)
        self.assertIsNone(self.store.link_reply("e2", now=asked + timedelta(minutes=7)))

    def test_status_without_question_opens_no_reply(self):
        self.store.mark_asked(self.store.post_status("All green."))
        self.assertIsNone(self.store.link_reply("e1"))

    def test_audio_links_expire_and_reject_odd_tokens(self):
        token = self.store.save_audio(MP3, None)
        self.assertIsNotNone(self.store.audio_path(token))
        later = datetime.now(UTC) + AUDIO_LIFETIME + timedelta(minutes=1)
        self.assertIsNone(self.store.audio_path(token, now=later))
        self.assertIsNone(self.store.audio_path("../../etc/passwd"))


class RingLoopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.forwarder = FakeForwarder()
        self.speech = FakeSpeech()
        self.ha = FakeHomeAssistant()
        app = create_app(
            make_config(Path(self.tmp.name)),
            ha_client=cast(HomeAssistantClient, self.ha),
            pebble_forwarder=self.forwarder,
            catchup_speech=self.speech,
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def ring(self, transcript, *, event_id, trigger="single-click-hold"):
        return await self.client.post(
            "/v1/pebble",
            json={
                "transcription": transcript,
                "recordedAt": recorded_at(),
                "client": "ring",
                "event_id": event_id,
            },
            headers={"Authorization": f"Bearer {RING}", "X-Index-Trigger": trigger},
        )

    async def post_status(self, text):
        response = await self.client.post(
            "/v1/status/joe",
            json={"text": text, "source": "bot"},
            headers={"Authorization": f"Bearer {BROKER}"},
        )
        self.assertEqual(response.status, 200)
        return (await response.json())["status_update"]

    async def test_catch_me_up_speaks_the_status_and_links_the_next_reply(self):
        status = await self.post_status("PR 91 is green. Should I merge it?")

        caught_up = await self.ring("Hey bot, catch me up.", event_id="ring_A-1")
        self.assertEqual(caught_up.status, 200)
        self.assertEqual((await caught_up.json())["status"], "catchup")
        self.assertEqual(self.forwarder.calls, [])
        self.assertIn("Should I merge it?", self.speech.scripts[0])
        notify_service, service_data = self.ha.sent[0]
        self.assertEqual(notify_service, "notify.mobile_app_pixel")
        self.assertEqual(service_data["title"], "Bot catch-up")
        audio_url = service_data["data"]["clickAction"]
        self.assertTrue(
            audio_url.startswith("https://homelab-functions.home.feocco.com/v1/catchup/audio/")
        )

        audio = await self.client.get(
            audio_url.removeprefix("https://homelab-functions.home.feocco.com")
        )
        self.assertEqual(audio.status, 200)
        self.assertEqual(audio.headers["Content-Type"], "audio/mpeg")
        self.assertEqual(await audio.read(), MP3)

        replied = await self.ring("Yes, merge it.", event_id="ring_A-2")
        self.assertEqual((await replied.json())["status"], "forwarded")
        reply_to = self.forwarder.calls[0]["payload"]["reply_to"]
        self.assertEqual(reply_to["question_id"], status["question_id"])
        self.assertEqual(reply_to["question"], "Should I merge it?")
        self.assertEqual(reply_to["status_update_id"], status["id"])

        await self.ring("Buy milk.", event_id="ring_A-3")
        self.assertNotIn("reply_to", self.forwarder.calls[1]["payload"])

    async def test_repeated_catch_up_delivery_is_deduped(self):
        await self.post_status("All green.")
        await self.ring("catch me up", event_id="ring_A-9")
        again = await self.ring("catch me up", event_id="ring_A-9")
        self.assertTrue((await again.json())["duplicate"])
        self.assertEqual(len(self.ha.sent), 1)

    async def test_work_gesture_never_triggers_catch_up_or_reply_links(self):
        await self.post_status("Should I merge it?")
        await self.client.post(
            "/v1/catchup/joe", json={}, headers={"Authorization": f"Bearer {BROKER}"}
        )
        response = await self.ring("catch me up", event_id="ring_A-4", trigger="double-click-hold")
        self.assertEqual((await response.json())["status"], "forwarded")
        self.assertNotIn("reply_to", self.forwarder.calls[0]["payload"])
        self.assertEqual(len(self.ha.sent), 1)

    async def test_speech_failure_releases_the_event_so_the_ring_retry_works(self):
        self.speech.fail_times = 1
        failed = await self.ring("catch me up", event_id="ring_A-5")
        self.assertEqual(failed.status, 502)
        self.assertEqual(self.ha.sent, [])
        retried = await self.ring("catch me up", event_id="ring_A-5")
        self.assertEqual((await retried.json())["status"], "catchup")
        self.assertIn("not posted a status update yet", self.speech.scripts[-1])

    async def test_api_catch_up_marks_tests_and_needs_the_broker_token(self):
        denied = await self.client.post("/v1/catchup/joe", json={"test": True})
        self.assertEqual(denied.status, 401)
        sent = await self.client.post(
            "/v1/catchup/joe", json={"test": True}, headers={"Authorization": f"Bearer {BROKER}"}
        )
        self.assertEqual(sent.status, 200)
        self.assertEqual(self.ha.sent[0][1]["title"], "Test: bot catch-up")

    async def test_unknown_audio_token_is_not_found(self):
        response = await self.client.get("/v1/catchup/audio/" + "a" * 32)
        self.assertEqual(response.status, 404)

    def test_audio_links_are_redacted_from_logs(self):
        redactor = SecretRedactingFilter(())
        record = logging.LogRecord(
            "aiohttp.access",
            logging.INFO,
            "",
            0,
            '"GET /v1/catchup/audio/%s HTTP/1.1" 200',
            ("a" * 32,),
            None,
        )
        redactor.filter(record)
        self.assertEqual(record.getMessage(), '"GET /v1/catchup/audio/[redacted] HTTP/1.1" 200')
