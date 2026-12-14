import base64
import json
import unittest
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestClient, TestServer
from homelab.camera import (
    CameraError,
    Snapshot,
    SnapshotSettings,
    SnapshotStore,
    ice_servers,
    is_real_frame,
    luma_stats,
    new_image_ref,
    normalize_answer_sdp,
)
from homelab.server import Config, create_app
from homelab.vision import (
    NotifyPolicy,
    Schedule,
    VisionError,
    VisionLedger,
    decide_notification,
    due_slot,
    load_registry,
    parse_answer,
)
from homelab.vision_service import VisionService

TOKEN = "camera-test-token"


def _jpeg(width=640, height=360):
    import io

    import av

    frame = av.VideoFrame(width, height, "yuvj420p")
    for plane in frame.planes:
        plane.update(bytes([128]) * plane.buffer_size)
    codec = av.CodecContext.create("mjpeg", "w")
    codec.width, codec.height, codec.pix_fmt = width, height, "yuvj420p"
    codec.time_base = Fraction(1, 90000)
    frame.pts = 0
    del io
    return b"".join(bytes(p) for p in [*codec.encode(frame), *codec.encode(None)])


JPEG = _jpeg()
NEST_ANSWER = (
    "v=0\r\n"
    "m=audio 19305 UDP/TLS/RTP/SAVPF 96\r\n"
    "a=candidate: 1 udp 2113932031 192.0.2.10 19305 typ host generation 0\r\n"
    "a=candidate: 1 tcp 2113932030 192.0.2.11 19305 typ host tcptype passive generation 0\r\n"
    "a=candidate: 1 ssltcp 2113932029 192.0.2.11 443 typ host generation 0\r\n"
    "m=video 9 UDP/TLS/RTP/SAVPF 99 100 99 100"
)


def snapshot(camera="camera.sun_room_camera", when=None):
    captured = when or datetime(2026, 12, 14, 2, 13, 28, tzinfo=UTC)
    return Snapshot(
        camera=camera,
        image_ref=new_image_ref(camera, captured),
        jpeg=JPEG,
        width=640,
        height=360,
        mean_luma=143.4,
        luma_stddev=49.0,
        captured_at=captured,
        elapsed_ms=9000,
        frames=20,
    )


class FrameTests(unittest.TestCase):
    def test_dark_placeholder_is_not_real_and_a_scene_is(self):
        settings = SnapshotSettings()
        self.assertFalse(is_real_frame(5.9, 2.0, settings))
        self.assertFalse(is_real_frame(128.0, 1.0, settings))
        self.assertTrue(is_real_frame(143.4, 49.0, settings))

    def test_luma_stats_respects_line_padding(self):
        width, height, line_size = 4, 4, 8
        plane = bytes(([10, 10, 30, 30] + [255] * 4) * height)
        mean, spread = luma_stats(plane, width, height, line_size, step=1)
        self.assertEqual(mean, 20)
        self.assertEqual(spread, 10)


class SdpTests(unittest.TestCase):
    def test_nest_answer_gets_foundations_udp_only_and_unique_payloads(self):
        fixed = normalize_answer_sdp(NEST_ANSWER).splitlines()
        candidates = [line for line in fixed if line.startswith("a=candidate:")]
        self.assertEqual(
            candidates, ["a=candidate:0 1 udp 2113932031 192.0.2.10 19305 typ host generation 0"]
        )
        self.assertIn("m=video 9 UDP/TLS/RTP/SAVPF 99 100", fixed)

    def test_turn_over_tcp_comes_first(self):
        config = {
            "configuration": {
                "iceServers": [
                    {"urls": "stun:stun.example.com:3478"},
                    {
                        "urls": [
                            "turn:turn.example.com:3478?transport=udp",
                            "turn:turn.example.com:3478?transport=tcp",
                        ],
                        "username": "u",
                        "credential": "c",
                    },
                ]
            }
        }
        servers = ice_servers(config)
        self.assertEqual(servers[0]["urls"], ["stun:stun.example.com:3478"])
        self.assertEqual(servers[1]["urls"][0], "turn:turn.example.com:3478?transport=tcp")
        self.assertEqual(servers[1]["username"], "u")


class StoreTests(unittest.TestCase):
    def test_round_trip_rejects_traversal_and_sweeps_old_days(self):
        with TemporaryDirectory() as tmp:
            store = SnapshotStore(tmp, retention_days=30)
            old = snapshot(when=datetime(2026, 10, 1, tzinfo=UTC))
            new = snapshot()
            store.save(old)
            store.save(new)
            jpeg, metadata = store.load(new.image_ref)
            self.assertEqual(jpeg, new.jpeg)
            self.assertEqual(metadata["camera"], "camera.sun_room_camera")
            for bad in ("../etc/passwd", "x-20261214T021328Z-zz"):
                with self.assertRaises(CameraError) as caught:
                    store.load(bad)
                self.assertEqual(caught.exception.status, 400)
            self.assertEqual(store.sweep(datetime(2026, 12, 14, tzinfo=UTC)), 1)
            with self.assertRaises(CameraError) as caught:
                store.load(old.image_ref)
            self.assertEqual(caught.exception.status, 404)
            store.load(new.image_ref)


class PolicyTests(unittest.TestCase):
    policy = NotifyPolicy(enabled=True, states=("empty",), min_confidence=0.8, max_per_day=1)

    def decide(self, policy=None, previous="full", state="empty", confidence=0.9, sent=0):
        return decide_notification(
            policy or self.policy,
            previous_state=previous,
            state=state,
            confidence=confidence,
            sent_last_day=sent,
        )

    def test_each_rule(self):
        self.assertEqual(self.decide(), (True, "notify"))
        self.assertEqual(
            self.decide(policy=NotifyPolicy(states=("empty",))), (False, "policy_disabled")
        )
        self.assertEqual(self.decide(state="partial"), (False, "state_not_alerting"))
        self.assertEqual(self.decide(confidence=0.79), (False, "low_confidence"))
        self.assertEqual(self.decide(previous="empty"), (False, "unchanged"))
        self.assertEqual(self.decide(sent=1), (False, "daily_cap"))

    def test_bundled_registry_ships_disabled_and_joe_only(self):
        check = load_registry()["check_dog_bowl"]
        self.assertEqual(check.camera, "camera.sun_room_camera")
        self.assertEqual(check.labels, ("empty", "partial", "full", "unknown"))
        self.assertFalse(check.notify.enabled)
        self.assertFalse(check.schedule.enabled)
        self.assertEqual(check.notify.recipient, "joe")
        self.assertEqual(check.notify.min_confidence, 0.8)
        self.assertEqual(check.notify.max_per_day, 1)
        self.assertEqual(check.schedule.times, ("08:00", "13:00", "18:00"))

    def test_registry_refuses_any_recipient_but_joe(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "checks.json"
            entry = {
                "name": "check_x",
                "camera": "camera.x",
                "prompt": "Is it there?",
                "labels": ["yes", "unknown"],
                "notify": {"recipient": "jess"},
            }
            path.write_text(json.dumps({"checks": [entry]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_registry(str(path))

    def test_due_slot(self):
        schedule = Schedule(enabled=True, times=("08:00", "13:00"), timezone="America/New_York")
        now = datetime(2026, 12, 14, 13, 10, tzinfo=UTC) + timedelta(hours=5)
        slot = due_slot(schedule, now, None)
        self.assertIsNotNone(slot)
        self.assertIsNone(due_slot(schedule, now, slot))
        self.assertIsNone(due_slot(schedule, now + timedelta(hours=2), slot))
        self.assertIsNone(due_slot(Schedule(times=("08:00",)), now, None))

    def test_off_label_answers_become_unknown(self):
        check = load_registry()["check_dog_bowl"]
        payload = {
            "choices": [
                {"message": {"content": json.dumps({"state": "overflowing", "confidence": 3})}}
            ]
        }
        self.assertEqual(parse_answer(payload, check)["state"], "unknown")
        self.assertEqual(parse_answer(payload, check)["confidence"], 1.0)
        self.assertEqual(parse_answer({}, check)["state"], "unknown")


class FakeVision:
    model = "grok-test"

    def __init__(self, answers):
        self.answers = list(answers)

    async def classify(self, jpeg, check):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def answer(state, confidence=0.9):
    return {"state": state, "confidence": confidence, "target_visible": True, "reason": "test"}


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        registry = load_registry()
        check = registry["check_dog_bowl"]
        registry["check_dog_bowl"] = type(check)(
            check.name,
            check.camera,
            check.prompt,
            check.labels,
            NotifyPolicy(True, "joe", ("empty",), 0.8, 1, True, "Bowl", "Empty"),
            check.schedule,
        )
        self.sent = []

        async def notify(check, result):
            self.sent.append(result)
            return 77

        async def capture(ha_url, token, camera, settings):
            return snapshot(camera, datetime.now(UTC))

        self.ledger = VisionLedger(str(Path(self.tmp.name) / "vision.sqlite3"))
        self.vision = FakeVision(
            [answer("full"), answer("empty"), answer("empty"), VisionError("vision_failed", "x")]
        )
        self.service = VisionService(
            ha_url="https://example.invalid",
            ha_token="t",
            store=SnapshotStore(str(Path(self.tmp.name) / "camera")),
            ledger=self.ledger,
            registry=registry,
            vision=self.vision,
            notify=notify,
            capture=capture,
        )

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_notifies_once_on_change_to_empty_and_logs_every_run(self):
        first = await self.service.run_check("check_dog_bowl")
        second = await self.service.run_check("check_dog_bowl")
        third = await self.service.run_check("check_dog_bowl", image_ref=second["image_ref"])
        with self.assertRaises(VisionError):
            await self.service.run_check("check_dog_bowl")
        self.assertEqual((first["notified"], first["notify_reason"]), (False, "state_not_alerting"))
        self.assertEqual((second["notified"], second["notification_id"]), (True, 77))
        self.assertEqual((third["notified"], third["notify_reason"]), (False, "unchanged"))
        self.assertEqual(len(self.sent), 1)
        rows = self.ledger.recent(10)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["error"], "vision_failed")
        self.assertTrue(rows[2]["notified"])

    async def test_unknown_check_is_404(self):
        with self.assertRaises(VisionError) as caught:
            await self.service.run_check("nope")
        self.assertEqual(caught.exception.status, 404)

    async def test_disabled_schedules_never_run(self):
        self.assertEqual(await self.service.run_due(datetime.now(UTC)), [])
        self.assertEqual(self.ledger.recent(10), [])


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)

        async def capture(ha_url, token, camera, settings):
            if camera == "camera.missing":
                raise CameraError("camera_not_found", "not found", status=404)
            return snapshot(camera, datetime.now(UTC))

        async def notify(check, result):
            return 1

        service = VisionService(
            ha_url="https://example.invalid",
            ha_token="t",
            store=SnapshotStore(str(root / "camera")),
            ledger=VisionLedger(str(root / "vision.sqlite3")),
            registry=load_registry(),
            vision=FakeVision([answer("partial", 0.7)]),
            notify=notify,
            capture=capture,
        )
        config = Config(
            ha_url="https://example.invalid",
            ha_long_lived_token="ha",
            ha_notify_joe_service="notify.joe",
            ha_notify_jess_service="notify.jess",
            homelab_functions_token=TOKEN,
            notification_ledger_path=str(root / "n.sqlite3"),
            pebble_ledger_path=str(root / "p.sqlite3"),
            pebble_audio_dir=str(root / "audio"),
            notification_action_recorder_enabled=False,
        )
        self.client = TestClient(TestServer(create_app(config, vision_service=service)))
        await self.client.start_server()
        self.auth = {"Authorization": f"Bearer {TOKEN}"}

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_snapshot_image_and_check_round_trip(self):
        response = await self.client.post(
            "/v1/cameras/snapshot",
            json={"camera": "camera.sun_room_camera", "include_image": True},
            headers=self.auth,
        )
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(base64.b64decode(body["jpeg_base64"]), JPEG)
        image = await self.client.get(f"/v1/cameras/images/{body['image_ref']}", headers=self.auth)
        self.assertEqual((await image.json())["camera"], "camera.sun_room_camera")
        check = await self.client.post(
            "/v1/vision/checks/run",
            json={"name": "check_dog_bowl", "image_ref": body["image_ref"]},
            headers=self.auth,
        )
        result = await check.json()
        self.assertEqual((result["state"], result["notify_reason"]), ("partial", "policy_disabled"))
        listed = await (
            await self.client.get("/v1/vision/checks?limit=5", headers=self.auth)
        ).json()
        self.assertEqual(listed["checks"][0]["name"], "check_dog_bowl")
        self.assertEqual(listed["results"][0]["state"], "partial")

    async def test_errors_map_to_documented_statuses(self):
        cases = [
            ("/v1/cameras/snapshot", {"camera": "light.kitchen"}, 400),
            ("/v1/cameras/snapshot", {"camera": "camera.missing"}, 404),
            ("/v1/vision/checks/run", {"name": "nope"}, 404),
            ("/v1/vision/checks/run", {}, 400),
        ]
        for path, payload, status in cases:
            response = await self.client.post(path, json=payload, headers=self.auth)
            self.assertEqual(response.status, status, (path, payload))
        missing = await self.client.get(
            "/v1/cameras/images/x-20261214T021328Z-0a1b2c3d", headers=self.auth
        )
        self.assertEqual(missing.status, 404)


if __name__ == "__main__":
    unittest.main()


class CropAndHardeningTests(unittest.TestCase):
    def test_crop_region_is_padded_even_and_upscaled(self):
        import io

        import av
        from homelab.camera import CropRegion, crop_and_upscale

        check = load_registry()["check_dog_bowl"]
        self.assertIsNotNone(check.crop)
        crop = CropRegion(0.469, 0.097, 0.113, 0.147, 0.008, 1024)
        left, top, right, bottom = crop.pixel_box(640, 360)
        for value in (left, top, right, bottom):
            self.assertEqual(value % 2, 0)
        self.assertLessEqual(left, int(0.469 * 640))
        self.assertGreaterEqual(right, int(0.58 * 640))
        out = crop_and_upscale(JPEG, crop)
        with av.open(io.BytesIO(out), mode="r") as container:
            frame = next(container.decode(video=0))
        self.assertGreaterEqual(min(frame.width, frame.height), 1024)

    def test_invalid_stamp_is_400_and_crop_ref_round_trips(self):
        with TemporaryDirectory() as tmp:
            store = SnapshotStore(tmp)
            with self.assertRaises(CameraError) as caught:
                store.load("sun_room_camera-20261340T021328Z-0a1b2c3d")
            self.assertEqual(caught.exception.status, 400)
            snap = snapshot()
            path = store.save(snap)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            crop_ref = store.save_crop(snap.image_ref, b"crop-bytes")
            self.assertEqual(crop_ref, snap.image_ref + "-crop")
            self.assertEqual(store.load(crop_ref)[0], b"crop-bytes")
            crop_path = path.parent / f"{crop_ref}.jpg"
            self.assertEqual(crop_path.stat().st_mode & 0o777, 0o600)

    def test_stray_file_does_not_abort_the_sweep(self):
        with TemporaryDirectory() as tmp:
            store = SnapshotStore(tmp, retention_days=30)
            old = snapshot(when=datetime(2026, 10, 1, tzinfo=UTC))
            older = snapshot(when=datetime(2026, 9, 1, tzinfo=UTC))
            store.save(old)
            store.save(older)
            stray = Path(tmp) / "2026-10-01" / "notes.txt"
            stray.write_text("keep", encoding="utf-8")
            self.assertEqual(store.sweep(datetime(2026, 12, 14, tzinfo=UTC)), 1)
            self.assertTrue(stray.exists())


class RateCapTests(unittest.TestCase):
    def test_api_calls_are_capped_per_hour_and_scheduled_runs_are_not(self):
        from homelab.vision_service import RateCap

        cap = RateCap(2)
        self.assertTrue(cap.take(0))
        self.assertTrue(cap.take(1))
        self.assertFalse(cap.take(2))
        self.assertTrue(cap.take(3602))
