import base64
import hashlib
import io
import json
import logging
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from homelab.pebble import RingToken, ring_id_for_event, ring_tokens_from_env
from homelab.pebble_archive import PebbleAudioArchive, main, probe_m4a
from homelab.server import create_app

from test_pebble_relay import (
    RECORDED_AT,
    RING,
    WEBHOOK_KEY,
    WORK_WEBHOOK_URL,
    FakeForwarder,
    FakeTranscriber,
    make_config,
)

SECOND_RING = "pebble-second-ring-token-do-not-log"
SECOND_RING_ID = "ring-2"
DEVICE_A = "0A1B2C3D4E5F"
DEVICE_B = "F0E1D2C3B4A5"


def device_delivery(device: str, index: int) -> str:
    return f"ring_{device}-{index}-{uuid.UUID(int=index)}"


CLIP = (Path(__file__).parent / "fixtures" / "synthetic-tone-16k-mono.m4a").read_bytes()
CLIP_SHA = hashlib.sha256(CLIP).hexdigest()


class RingTokenConfigTests(unittest.TestCase):
    def test_primary_and_extra_rings(self):
        rings = ring_tokens_from_env(RING, "ring-1", f" {SECOND_RING_ID}={SECOND_RING} ,")
        self.assertEqual(rings, (RingToken("ring-1", RING), RingToken(SECOND_RING_ID, SECOND_RING)))

    def test_bad_entries_raise_without_echoing_the_token(self):
        cases = (
            (RING, "ring-1", f"no-separator{SECOND_RING}"),
            (RING, "ring-1", f"ring-1={SECOND_RING}"),
            (RING, "ring-1", f"ring-2={RING}"),
            (RING, "Ring/../x", ""),
            (RING, "ring-1", "ring-2= "),
        )
        for primary, ring_id, extra in cases:
            with self.subTest(extra=extra.split("=")[0]):
                with self.assertRaises(ValueError) as caught:
                    ring_tokens_from_env(primary, ring_id, extra)
                self.assertNotIn(SECOND_RING, str(caught.exception))
                self.assertNotIn(RING, str(caught.exception))

    def test_bad_ring_config_fails_at_startup(self):
        with TemporaryDirectory() as tmp:
            config = make_config(Path(tmp), pebble_ring_tokens="ring-1=duplicate-id-token")
            with self.assertRaises(ValueError):
                create_app(config)


class RingIdFromDeliveryTests(unittest.TestCase):
    def test_device_prefix_wins_and_other_shapes_fall_back(self):
        cases = {
            device_delivery(DEVICE_A, 3352): ("0a1b2c3d4e5f", "delivery-id"),
            device_delivery(DEVICE_A.lower(), 1): ("0a1b2c3d4e5f", "delivery-id"),
            "text-42": ("ring-1", "token"),
            "a" * 64: ("ring-1", "token"),
            f"ring_{DEVICE_A}": ("ring-1", "token"),
            f"ring_{DEVICE_A}0-1-{uuid.UUID(int=1)}": ("ring-1", "token"),
            f"ring_{DEVICE_A}-x-{uuid.UUID(int=1)}": ("ring-1", "token"),
            f"ring_../../etc-1-{uuid.UUID(int=1)}": ("ring-1", "token"),
        }
        for event_id, expected in cases.items():
            with self.subTest(event_id=event_id[:24]):
                self.assertEqual(ring_id_for_event(event_id, "ring-1"), expected)


class PebbleArchiveRelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.audio_root = self.root / "audio"
        self.forwarder = FakeForwarder()
        self.transcriber = FakeTranscriber()
        await self.start()

    async def start(self, forwarder=None, **overrides):
        values = {"pebble_ring_tokens": f"{SECOND_RING_ID}={SECOND_RING}"}
        values.update(overrides)
        app = create_app(
            make_config(self.root, **values),
            pebble_forwarder=forwarder or self.forwarder,
            pebble_transcriber=self.transcriber,
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def post(
        self, *, token=RING, trigger="single-click-hold", delivery="d-1", audio=CLIP, **fields
    ):
        form = {"recordedAt": RECORDED_AT, "client": "ring", **fields}
        data = FormData(default_to_multipart=True)
        for key, value in form.items():
            data.add_field(key, value)
        if audio is not None:
            data.add_field("audio", audio, filename="rec-synthetic.m4a", content_type="audio/mp4")
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Index-Trigger": trigger,
            "X-Index-Delivery": delivery,
            "X-Index-Webhook-Version": "1",
            "X-Index-Signature": "f" * 64,
            "X-Audio-Size": str(len(audio or b"")),
        }
        return await self.client.post("/v1/pebble", data=data, headers=headers)

    def clips(self):
        return sorted(self.audio_root.rglob("*.m4a"))

    def sidecar(self, clip: Path) -> dict:
        return json.loads(clip.with_suffix(".json").read_text())

    async def test_device_id_in_the_delivery_id_separates_rings_on_one_token(self):
        for device in (DEVICE_A, DEVICE_B):
            for index, trigger in enumerate(("single-click-hold", "double-click-hold")):
                response = await self.post(
                    trigger=trigger,
                    delivery=device_delivery(device, index),
                    transcription="synthetic words",
                )
                self.assertEqual(response.status, 200, await response.text())
        personal = make_config(self.root).grok_pebble_webhook_url
        self.assertEqual(
            [(call["url"], call["payload"]["ring_id"]) for call in self.forwarder.calls],
            [
                (personal, DEVICE_A.lower()),
                (WORK_WEBHOOK_URL, DEVICE_A.lower()),
                (personal, DEVICE_B.lower()),
                (WORK_WEBHOOK_URL, DEVICE_B.lower()),
            ],
        )
        sidecars = [self.sidecar(clip) for clip in self.clips()]
        self.assertEqual(
            sorted((s["ring_id"], s["gesture"], s["ring_id_source"]) for s in sidecars),
            sorted(
                (device.lower(), gesture, "delivery-id")
                for device in (DEVICE_A, DEVICE_B)
                for gesture in ("single-click-hold", "double-click-hold")
            ),
        )
        for clip in self.clips():
            self.assertEqual(
                clip.relative_to(self.audio_root).parts[0], self.sidecar(clip)["ring_id"]
            )

    async def test_token_ring_is_the_fallback_without_a_device_id(self):
        for token, ring_id in ((RING, "ring-1"), (SECOND_RING, SECOND_RING_ID)):
            for trigger in ("single-click-hold", "double-click-hold"):
                response = await self.post(
                    token=token,
                    trigger=trigger,
                    delivery=f"{ring_id}-{trigger}",
                    transcription="synthetic words",
                )
                self.assertEqual(response.status, 200, await response.text())
        routes = [(call["url"], call["payload"]["ring_id"]) for call in self.forwarder.calls]
        personal = make_config(self.root).grok_pebble_webhook_url
        self.assertEqual(
            routes,
            [
                (personal, "ring-1"),
                (WORK_WEBHOOK_URL, "ring-1"),
                (personal, SECOND_RING_ID),
                (WORK_WEBHOOK_URL, SECOND_RING_ID),
            ],
        )
        self.assertEqual(self.forwarder.calls[0]["key"], WEBHOOK_KEY)
        by_ring = {}
        for clip in self.clips():
            sidecar = self.sidecar(clip)
            relative = clip.relative_to(self.audio_root).parts
            self.assertEqual(relative[0], sidecar["ring_id"])
            by_ring.setdefault(sidecar["ring_id"], []).append(sidecar["gesture"])
        self.assertEqual(
            {ring: sorted(gestures) for ring, gestures in by_ring.items()},
            {
                "ring-1": ["double-click-hold", "single-click-hold"],
                SECOND_RING_ID: ["double-click-hold", "single-click-hold"],
            },
        )

    async def test_ring_id_and_device_id_form_fields_are_ignored(self):
        response = await self.post(
            token=SECOND_RING,
            transcription="synthetic words",
            ring_id="ring-1",
            device_id=DEVICE_A,
        )
        self.assertEqual(response.status, 200)
        (clip,) = self.clips()
        self.assertEqual(self.sidecar(clip)["ring_id"], SECOND_RING_ID)
        self.assertEqual(self.sidecar(clip)["ring_id_source"], "token")
        self.assertEqual(self.forwarder.calls[0]["payload"]["ring_id"], SECOND_RING_ID)

    async def test_unknown_token_archives_nothing(self):
        response = await self.post(token="not-a-ring-token-at-all", transcription="x")
        self.assertEqual(response.status, 401)
        self.assertFalse(self.audio_root.exists() and any(self.audio_root.rglob("*")))

    async def test_audio_is_stored_byte_for_byte_with_full_metadata(self):
        response = await self.post(transcription="synthetic words", secret_token="must-not-be-kept")
        self.assertEqual(response.status, 200)
        (clip,) = self.clips()
        self.assertEqual(clip.read_bytes(), CLIP)
        relative = clip.relative_to(self.audio_root).as_posix()
        year, month, day = self.forwarder.calls[0]["payload"]["timestamp"][:10].split("-")
        self.assertRegex(
            relative,
            rf"^ring-1/{year}/{month}/{day}/\d{{8}}T\d{{9}}Z_{hashlib.sha256(b'd-1').hexdigest()[:16]}\.m4a$",
        )
        sidecar = self.sidecar(clip)
        self.assertEqual(sidecar["schema"], "pebble-clip/1")
        self.assertEqual(sidecar["event_id"], "d-1")
        self.assertEqual(sidecar["gesture"], "single-click-hold")
        self.assertEqual(sidecar["transcript"], "synthetic words")
        self.assertEqual(sidecar["transcript_source"], "ring")
        audio = sidecar["audio"]
        self.assertEqual(audio["sha256"], CLIP_SHA)
        self.assertEqual(audio["bytes"], len(CLIP))
        self.assertEqual(audio["codec"], "aac-lc")
        self.assertEqual(audio["sample_rate_hz"], 16000)
        self.assertEqual(audio["channels"], 1)
        self.assertAlmostEqual(audio["duration_seconds"], 1.5, delta=0.1)
        self.assertEqual(audio["content_type"], "audio/mp4")
        self.assertEqual(audio["original_filename"], "rec-synthetic.m4a")
        self.assertEqual(sidecar["source"]["fields"]["recordedAt"], RECORDED_AT)
        self.assertNotIn("secret_token", sidecar["source"]["fields"])
        headers = sidecar["source"]["headers"]
        self.assertEqual(headers["X-Index-Delivery"], "d-1")
        self.assertEqual(headers["X-Audio-Size"], str(len(CLIP)))
        text = clip.with_suffix(".json").read_text()
        self.assertNotIn(RING, text)
        self.assertNotIn("Authorization", text)
        self.assertNotIn("X-Index-Signature", text)

    async def test_retries_converge_on_one_clip(self):
        await self.client.close()
        flaky = FakeForwarder(fail_times=1)
        await self.start(forwarder=flaky)
        failed = await self.post(transcription="synthetic words")
        self.assertEqual(failed.status, 502)
        (clip,) = self.clips()
        first_sidecar = clip.with_suffix(".json").read_bytes()
        retried = await self.post(transcription="synthetic words")
        self.assertEqual(retried.status, 200)
        duplicate = await self.post(transcription="synthetic words", audio=b"different-bytes")
        self.assertTrue((await duplicate.json())["duplicate"])
        self.assertEqual(self.clips(), [clip])
        self.assertEqual(clip.read_bytes(), CLIP)
        self.assertEqual(clip.with_suffix(".json").read_bytes(), first_sidecar)
        self.assertEqual(len(list(self.audio_root.rglob("*.json"))), 1)

    async def test_audio_is_archived_even_when_the_destination_is_unset(self):
        await self.client.close()
        await self.start(grok_pebble_work_webhook_url="", grok_pebble_work_webhook_key="")
        response = await self.post(trigger="double-click-hold", transcription="synthetic words")
        self.assertEqual(response.status, 200)
        self.assertEqual(
            await response.json(),
            {
                "status": "accepted",
                "event_id": "d-1",
                "duplicate": False,
                "code": "work_webhook_not_configured",
            },
        )
        (clip,) = self.clips()
        self.assertEqual(clip.read_bytes(), CLIP)
        self.assertEqual(self.forwarder.calls, [])

    async def test_server_side_transcript_is_written_to_the_sidecar(self):
        response = await self.post()
        self.assertEqual(response.status, 200)
        (clip,) = self.clips()
        sidecar = self.sidecar(clip)
        self.assertEqual(sidecar["transcript"], "lights off")
        self.assertEqual(sidecar["transcript_source"], "xai-stt")

    async def test_forward_carries_no_audio_bytes_or_archive_location(self):
        captured = []

        async def take(request: web.Request) -> web.Response:
            captured.append(await request.read())
            return web.json_response({"ok": True})

        receiver = web.Application()
        receiver.router.add_post("/hook", take)
        hook = TestServer(receiver)
        await hook.start_server()
        try:
            await self.client.close()
            app = create_app(
                make_config(
                    self.root,
                    pebble_ring_tokens=f"{SECOND_RING_ID}={SECOND_RING}",
                    grok_pebble_webhook_url=str(hook.make_url("/hook")),
                    grok_pebble_work_webhook_url=str(hook.make_url("/hook")),
                ),
                pebble_transcriber=self.transcriber,
            )
            self.client = TestClient(TestServer(app))
            await self.client.start_server()
            for trigger, delivery in (
                ("single-click-hold", "leak-1"),
                ("double-click-hold", "leak-2"),
            ):
                response = await self.post(
                    trigger=trigger, delivery=delivery, transcription="synthetic words"
                )
                self.assertEqual(response.status, 200)
            response = await self.post(delivery="leak-3")
            self.assertEqual(response.status, 200)
        finally:
            await hook.close()
        self.assertEqual(len(captured), 3)
        (clip, *_rest) = self.clips()
        forbidden_text = (
            CLIP_SHA,
            base64.b64encode(CLIP).decode(),
            CLIP.hex(),
            str(self.audio_root),
            clip.name,
            ".m4a",
            "rec-synthetic",
            "pebble-audio",
        )
        for body in captured:
            json.loads(body)
            self.assertNotIn(CLIP[-64:], body)
            self.assertNotIn(CLIP[:64], body)
            text = body.decode("utf-8")
            for needle in forbidden_text:
                self.assertNotIn(needle, text)
            self.assertNotIn("audio", set(json.loads(body)))

    async def test_logs_omit_ring_ids_and_transcripts(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("homelab-functions")
        previous = logger.level
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            await self.post(token=SECOND_RING, transcription="synthetic private words")
            await self.post(token=SECOND_RING, transcription="synthetic private words")
            await self.post(
                delivery=device_delivery(DEVICE_A, 7), transcription="synthetic private words"
            )
            await self.post(token="wrong-token-for-log-test")
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous)
        text = stream.getvalue()
        self.assertIn("pebble relay", text)
        for needle in (
            SECOND_RING_ID,
            DEVICE_A,
            DEVICE_A.lower(),
            "synthetic private words",
            SECOND_RING,
            CLIP_SHA,
        ):
            self.assertNotIn(needle, text)


class ArchiveUnitTests(unittest.TestCase):
    def test_probe_reads_the_real_container(self):
        info = probe_m4a(CLIP)
        self.assertEqual((info.codec, info.sample_rate_hz, info.channels), ("aac-lc", 16000, 1))

    def test_probe_tolerates_garbage(self):
        for data in (b"", b"not an mp4", CLIP[:40], b"\x00\x00\x00\x01moov"):
            self.assertIsNone(probe_m4a(data).sample_rate_hz)

    def test_manifest_cli_writes_jsonl_and_verifies_hashes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "pebble-audio"
            archive = PebbleAudioArchive(root)
            for ring_id, event_id, moment in (
                ("ring-1", "e-1", "2026-01-02T03:04:05.006Z"),
                ("ring-2", "e-2", "2026-01-03T00:00:00.000Z"),
            ):
                archive.store(
                    ring_id=ring_id,
                    event_id=event_id,
                    gesture="single-click-hold",
                    recorded_at=moment,
                    received_at=moment,
                    audio=CLIP,
                    content_type="audio/mp4",
                    original_filename="synthetic.m4a",
                    transcript=f"synthetic {event_id}",
                    transcript_source="ring",
                    fields={},
                    headers={},
                )
            (root / "unrelated.m4a").write_bytes(b"legacy")
            tampered = next((root / "ring-2").rglob("*.m4a"))
            tampered.write_bytes(b"tampered")
            out = Path(tmp) / "manifest.jsonl"
            self.assertEqual(
                main(["manifest", "--root", str(root), "--out", str(out), "--verify"]), 0
            )
            rows = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(
            [(row["ring_id"], row["event_id"], row["sha256_ok"]) for row in rows],
            [("ring-1", "e-1", True), ("ring-2", "e-2", False)],
        )
        self.assertEqual(
            rows[0]["audio_path"],
            "ring-1/2026/01/02/20260102T030405006Z_"
            + hashlib.sha256(b"e-1").hexdigest()[:16]
            + ".m4a",
        )
        self.assertEqual(rows[0]["transcript"], "synthetic e-1")
        self.assertEqual(rows[0]["sample_rate_hz"], 16000)
        self.assertEqual(rows[0]["gesture"], "single-click-hold")
        self.assertEqual(rows[0]["recorded_at"], "2026-01-02T03:04:05.006Z")


if __name__ == "__main__":
    unittest.main()
