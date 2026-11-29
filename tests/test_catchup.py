import io
import json
import logging
import os
import sqlite3
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import cast

from aiohttp.test_utils import TestClient, TestServer
from homelab.catchup import (
    AUDIO_LIFETIME,
    REPLY_WINDOW,
    CatchupError,
    CatchupStore,
    is_catchup_request,
    scrub_secrets,
    spoken_script,
    token_digest,
    trailing_question,
)
from homelab.pebble import SecretRedactingFilter
from homelab.server import CATCHUP_KEY, HomeAssistantClient, create_app

from test_pebble_relay import BROKER, RING, XAI_KEY, FakeForwarder, make_config, recorded_at

PROXY = "caddy-proxy-secret-for-tests-0123456789abcdef"
VIA_CADDY = {"X-Homelab-Proxy-Auth": PROXY}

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

    def test_sweeper_deletes_expired_files_and_token_rows(self):
        old = self.store.save_audio(
            MP3, None, now=datetime.now(UTC) - AUDIO_LIFETIME - timedelta(hours=1)
        )
        fresh = self.store.save_audio(MP3, None, now=datetime.now(UTC) - timedelta(days=1))
        old_file = self.store.audio_dir / f"{token_digest(old)}.mp3"
        self.assertTrue(old_file.is_file())
        self.assertEqual(self.store.sweep_expired(), 1)
        self.assertFalse(old_file.exists())
        with sqlite3.connect(self.store.path) as connection:
            digests = {
                row[0] for row in connection.execute("SELECT token_sha256 FROM catchup_audio")
            }
        self.assertEqual(digests, {token_digest(fresh)})
        self.assertIsNotNone(self.store.audio_path(fresh))

    def test_scrub_removes_known_values_and_token_shapes_but_keeps_plain_text(self):
        known = ("configured-secret-value-1234",)
        dirty = (
            "configured-secret-value-1234 Bearer abc123 xai-0123456789abcdefABCD "
            "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q "
            "0123456789abcdef0123456789abcdef Zx9Zx9Zx9Zx9Zx9Zx9Zx9Zx9Zx9Zx9Zx9Zx9"
        )
        self.assertNotRegex(
            scrub_secrets(dirty, known), r"secret-value|abc123|xai-|eyJ|0123456789abcdef|Zx9"
        )
        plain = "PR 91 is green and the backup ran at 3:00 AM. Should I merge it?"
        self.assertEqual(scrub_secrets(plain, known), plain)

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
        app = self.app = create_app(
            make_config(Path(self.tmp.name), proxy_secret=PROXY),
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
        self.assertTrue(audio_url.startswith("https://homelab-functions.home.feocco.com/listen/"))

        audio = await self.listen(
            audio_url.removeprefix("https://homelab-functions.home.feocco.com")
        )
        self.assertEqual(audio.status, 200)
        self.assertEqual(audio.headers["Content-Type"], "audio/mpeg")
        self.assertEqual(audio.headers["Cache-Control"], "private, no-store")
        self.assertEqual(audio.headers["Referrer-Policy"], "no-referrer")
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

    async def listen(self, path, **headers):
        return await self.client.get(
            path, headers={**VIA_CADDY, "X-Authentik-Username": "joe", **headers}
        )

    @property
    def catchup(self):
        return self.app[CATCHUP_KEY]

    async def test_every_link_failure_is_the_same_404(self):
        store = self.catchup.store
        live = store.save_audio(MP3, None)
        expired = store.save_audio(
            MP3, None, now=datetime.now(UTC) - AUDIO_LIFETIME - timedelta(minutes=1)
        )
        missing_file = store.save_audio(MP3, None)
        (store.audio_dir / f"{token_digest(missing_file)}.mp3").unlink()
        failures = [
            await self.listen("/listen/" + "a" * 32),
            await self.listen("/listen/short"),
            await self.listen("/listen/" + "a" * 33),
            await self.listen("/listen/" + expired),
            await self.listen("/listen/" + missing_file),
        ]
        shapes = {
            (
                response.status,
                await response.text(),
                response.headers["Content-Type"],
                response.headers["Cache-Control"],
                response.headers["Referrer-Policy"],
            )
            for response in failures
        }
        self.assertEqual(len(shapes), 1)
        status, _, _, cache, referrer = shapes.pop()
        self.assertEqual((status, cache, referrer), (404, "private, no-store", "no-referrer"))
        self.assertEqual((await self.listen("/listen/" + live)).status, 200)

    async def test_link_without_authentik_identity_is_401_for_any_token(self):
        live = self.catchup.store.save_audio(MP3, None)
        answers = set()
        for token in (live, "a" * 32, "short"):
            for headers in ({}, {"X-Authentik-Username": ""}, {"X-Authentik-Username": "  "}):
                response = await self.client.get(
                    "/listen/" + token, headers={**VIA_CADDY, **headers}
                )
                answers.add((response.status, await response.text()))
                self.assertEqual(response.headers["Cache-Control"], "private, no-store")
                self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers.pop()[0], 401)

    async def test_identity_headers_sent_without_caddys_proxy_secret_are_refused(self):
        # HL-SEC-011: a caller on :8091 or host.docker.internal:8091 can send
        # any X-Authentik-* header, so the identity counts only with the secret.
        live = self.catchup.store.save_audio(MP3, None)
        refused = [
            await self.client.get("/listen/" + live, headers={"X-Authentik-Username": "joe"}),
            await self.listen("/listen/" + live, **{"X-Homelab-Proxy-Auth": "wrong"}),
            await self.listen("/listen/" + live, **{"X-Homelab-Proxy-Auth": PROXY[:-1]}),
            await self.listen("/listen/" + live, **{"X-Homelab-Proxy-Auth": ""}),
        ]
        self.assertEqual({response.status for response in refused}, {401})
        for response in refused:
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual((await self.listen("/listen/" + live)).status, 200)

    async def test_identity_routes_fail_closed_when_the_proxy_secret_is_unset(self):
        await self.assert_every_request_refused(proxy_secret="")

    async def test_placeholder_proxy_secrets_count_as_unset(self):
        # The public repo declares the key empty; a short or placeholder value
        # that leaked into the overlay must not become a guessable secret.
        for placeholder in ("replace_me", "x" * 31):
            await self.assert_every_request_refused(proxy_secret=placeholder)

    async def assert_every_request_refused(self, *, proxy_secret):
        data = Path(mkdtemp(dir=self.tmp.name))
        app = create_app(
            make_config(data, proxy_secret=proxy_secret),
            ha_client=cast(HomeAssistantClient, self.ha),
            pebble_forwarder=self.forwarder,
            catchup_speech=self.speech,
        )
        async with TestClient(TestServer(app)) as client:
            live = app[CATCHUP_KEY].store.save_audio(MP3, None)
            for proxy in ("", PROXY, proxy_secret):
                response = await client.get(
                    "/listen/" + live,
                    headers={"X-Homelab-Proxy-Auth": proxy, "X-Authentik-Username": "joe"},
                )
                self.assertEqual(response.status, 401)

    async def test_link_route_is_get_only_with_no_listing(self):
        token = self.catchup.store.save_audio(MP3, None)
        for method in ("POST", "PUT", "DELETE", "HEAD"):
            response = await self.client.request(
                method, "/listen/" + token, headers={"X-Authentik-Username": "joe"}
            )
            self.assertEqual(response.status, 405, method)
        for path in ("/listen/", "/listen", "/v1/catchup/audio/" + token):
            self.assertEqual((await self.listen(path)).status, 404, path)

    async def test_tokens_are_192_bit_and_only_their_hash_is_stored(self):
        store = self.catchup.store
        tokens = {store.save_audio(MP3, None) for _ in range(20)}
        self.assertEqual(len(tokens), 20)
        self.assertEqual({len(token) for token in tokens}, {32})  # 24 random bytes, url-safe base64
        database = Path(store.path).read_bytes()
        for token in tokens:
            self.assertNotIn(token.encode(), database)
            self.assertIn(token_digest(token).encode(), database)
            self.assertTrue((store.audio_dir / f"{token_digest(token)}.mp3").is_file())
        self.assertFalse(
            any(token in name for token in tokens for name in os.listdir(store.audio_dir))
        )

    async def test_ledger_and_api_responses_never_carry_the_link_token(self):
        await self.post_status("All green.")
        sent = await self.client.post(
            "/v1/catchup/joe", json={}, headers={"Authorization": f"Bearer {BROKER}"}
        )
        token = self.ha.sent[0][1]["data"]["clickAction"].rsplit("/", 1)[1]
        self.assertNotIn(token, await sent.text())
        history = await self.client.get(
            "/v1/notifications", headers={"Authorization": f"Bearer {BROKER}"}
        )
        body = await history.text()
        self.assertIn("/listen/[redacted]", body)
        self.assertNotIn(token, body)

    async def test_failed_lookups_are_rate_limited_per_client(self):
        token = self.catchup.store.save_audio(MP3, None)
        for _ in range(10):
            await self.listen("/listen/" + "b" * 32, **{"X-Forwarded-For": "192.0.2.7"})
        limited = await self.listen("/listen/" + token, **{"X-Forwarded-For": "192.0.2.7"})
        self.assertEqual(limited.status, 429)
        other = await self.listen("/listen/" + token, **{"X-Forwarded-For": "192.0.2.8"})
        self.assertEqual(other.status, 200)

    async def test_status_text_is_scrubbed_of_secrets_before_it_is_stored_or_spoken(self):
        status = await self.post_status(
            f"Rotated the key {XAI_KEY} and {BROKER}. Token ghp_abcdefghijklmnop1234 is gone. Done?"
        )
        for secret in (XAI_KEY, BROKER, "ghp_abcdefghijklmnop1234"):
            self.assertNotIn(secret, status["text"])
        await self.client.post(
            "/v1/catchup/joe", json={}, headers={"Authorization": f"Bearer {BROKER}"}
        )
        spoken = self.speech.scripts[-1] + json.dumps(self.ha.sent[-1][1])
        for secret in (XAI_KEY, BROKER, "ghp_abcdefghijklmnop1234"):
            self.assertNotIn(secret, spoken)

    async def test_a_secret_that_reaches_the_store_is_never_spoken(self):
        store = self.catchup.store
        store.latest_status()  # creates the schema
        with sqlite3.connect(store.path) as connection:
            connection.execute(
                "INSERT INTO status_updates (text, created_at) VALUES (?, ?)",
                (f"leak {RING}", "2026-11-29T20:00:00Z"),
            )
        response = await self.client.post(
            "/v1/catchup/joe", json={}, headers={"Authorization": f"Bearer {BROKER}"}
        )
        self.assertEqual(response.status, 502)
        self.assertEqual((await response.json())["error"]["code"], "secret_in_text")
        self.assertEqual((self.speech.scripts, self.ha.sent), ([], []))

    def test_link_tokens_are_redacted_from_log_lines_and_tracebacks(self):
        token = "Zz" * 16
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(SecretRedactingFilter(()))
        handler.handle(
            logging.LogRecord(
                "aiohttp.access",
                logging.INFO,
                "",
                0,
                '"GET /listen/%s HTTP/1.1" 200',
                (token,),
                None,
            )
        )
        try:
            raise RuntimeError(f"failed serving /listen/{token}")
        except RuntimeError:
            exc_info = sys.exc_info()
        handler.handle(
            logging.LogRecord(
                "aiohttp.server",
                logging.ERROR,
                "",
                0,
                "handler crashed for /listen/%s",
                (token,),
                exc_info,
            )
        )
        output = stream.getvalue()
        self.assertNotIn(token, output)
        self.assertIn('"GET /listen/[redacted] HTTP/1.1" 200', output)
        self.assertIn("handler crashed for /listen/[redacted]", output)
        self.assertIn("RuntimeError: failed serving /listen/[redacted]", output)
