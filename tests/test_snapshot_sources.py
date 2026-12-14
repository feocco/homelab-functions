import asyncio
import sqlite3
import unittest
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import web
from aiohttp.test_utils import TestServer
from homelab.camera import CameraError, Snapshot, SnapshotSettings, _read_frames
from homelab.snapshot_sources import (
    GoogleHomeWebSource,
    HaWebrtcSource,
    build_sources,
    capture_chain,
)
from homelab.vision import VisionLedger, load_registry
from homelab.vision_service import VisionService


def _frame(width, height, flat=False):
    import av

    frame = av.VideoFrame(width, height, "yuvj420p")
    luma = frame.planes[0]
    row = bytes(128 if flat else (x * 7) % 200 + 30 for x in range(luma.line_size))
    luma.update(row * height)
    for plane in frame.planes[1:]:
        plane.update(bytes([128]) * plane.buffer_size)
    return frame


def _jpeg(width, height, flat=False):
    import av

    codec = av.CodecContext.create("mjpeg", "w")
    codec.width, codec.height, codec.pix_fmt = width, height, "yuvj420p"
    codec.time_base = Fraction(1, 90000)
    frame = _frame(width, height, flat)
    frame.pts = 0
    return b"".join(bytes(p) for p in [*codec.encode(frame), *codec.encode(None)])


def _snap(source, width=640):
    when = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)
    return Snapshot(
        "camera.sun_room_camera",
        "sun_room_camera-20261214T030000Z-0000abcd",
        b"x",
        width,
        360,
        90.0,
        40.0,
        when,
        10,
        3,
        source=source,
    )


class FakeSource:
    def __init__(self, name: str, result: "Snapshot | CameraError") -> None:
        self.name = name
        self.result = result
        self.calls = 0

    async def capture(self, camera: str) -> Snapshot:
        self.calls += 1
        if isinstance(self.result, CameraError):
            raise self.result
        return self.result


class ChainTests(unittest.IsolatedAsyncioTestCase):
    async def test_falls_back_in_order_and_records_why(self):
        web_down = FakeSource(
            "google_home_web", CameraError("web_signed_out", "signed out", status=503)
        )
        hold = FakeSource("ha_webrtc_hold", _snap("ha_webrtc_hold", 1920))
        quick = FakeSource("sdm_quick", _snap("sdm_quick"))
        snap = await capture_chain([web_down, hold, quick], "camera.sun_room_camera")
        self.assertEqual((snap.source, snap.width), ("ha_webrtc_hold", 1920))
        self.assertEqual(snap.fallback, "google_home_web:web_signed_out")
        self.assertEqual(quick.calls, 0)
        self.assertEqual(snap.metadata()["source"], "ha_webrtc_hold")

    async def test_first_source_wins_without_fallback(self):
        web_ok = FakeSource("google_home_web", _snap("google_home_web", 1920))
        snap = await capture_chain(
            [web_ok, FakeSource("sdm_quick", _snap("sdm_quick"))], "camera.x"
        )
        self.assertEqual((snap.source, snap.fallback), ("google_home_web", ""))

    async def test_every_source_failing_raises_with_all_codes(self):
        sources = [
            FakeSource("google_home_web", CameraError("web_unreachable", "x")),
            FakeSource("sdm_quick", CameraError("snapshot_timeout", "y", status=504)),
        ]
        with self.assertRaises(CameraError) as caught:
            await capture_chain(sources, "camera.x")
        self.assertEqual(
            (caught.exception.code, caught.exception.status), ("snapshot_timeout", 504)
        )
        self.assertIn("google_home_web:web_unreachable", str(caught.exception))


class BuildTests(unittest.TestCase):
    def test_web_source_needs_url_and_token(self):
        names = [s.name for s in build_sources("", ha_url="http://ha", ha_token="t")]
        self.assertEqual(names, ["ha_webrtc_hold", "sdm_quick"])
        names = [
            s.name
            for s in build_sources("", ha_url="h", ha_token="t", web_url="http://w", web_token="k")
        ]
        self.assertEqual(names, ["google_home_web", "ha_webrtc_hold", "sdm_quick"])

    def test_hold_source_waits_for_full_width(self):
        hold = build_sources("ha_webrtc_hold", ha_url="h", ha_token="t", hold_seconds=75)[0]
        assert isinstance(hold, HaWebrtcSource)
        self.assertEqual((hold.settings.min_width, hold.settings.hold_seconds), (1920, 75))
        self.assertGreater(hold.settings.timeout_seconds, hold.settings.hold_seconds)

    def test_unknown_source_is_rejected(self):
        with self.assertRaises(ValueError):
            build_sources("sdm_quick,teleport", ha_url="h", ha_token="t")


class FakeTrack:
    def __init__(self, frames):
        self.frames = iter(frames)

    async def recv(self):
        await asyncio.sleep(0)
        return next(self.frames)


class HoldTests(unittest.IsolatedAsyncioTestCase):
    async def test_hold_skips_low_resolution_frames(self):
        frames = [_frame(640, 360)] * 3 + [_frame(1920, 1080)] * 3
        settings = SnapshotSettings(min_width=1920, settle_seconds=0.0)
        ready = asyncio.get_running_loop().create_future()
        widest = []
        await _read_frames(FakeTrack(frames), settings, ready, widest)
        frame, _mean, _spread, count = ready.result()
        self.assertEqual((frame.width, count), (1920, 4))
        self.assertEqual(widest[0][0].width, 1920)

    async def test_quick_capture_takes_the_first_real_frame(self):
        frames = [_frame(640, 360)] * 2
        ready = asyncio.get_running_loop().create_future()
        await _read_frames(FakeTrack(frames), SnapshotSettings(settle_seconds=0.0), ready, [])
        self.assertEqual(ready.result()[0].width, 640)


class WebSourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.replies = []
        self.seen = []

        async def snapshot(request):
            self.seen.append((request.match_info["camera"], request.headers.get("Authorization")))
            return self.replies.pop(0)

        app = web.Application()
        app.router.add_get("/snapshot/{camera}", snapshot)
        self.server = TestServer(app)
        await self.server.start_server()
        self.source = GoogleHomeWebSource(str(self.server.make_url("/")), "web-token")

    async def asyncTearDown(self):
        await self.server.close()

    async def test_full_resolution_frame(self):
        self.replies.append(
            web.Response(
                body=_jpeg(1920, 1080),
                content_type="image/jpeg",
                headers={"X-Snapshot-Captured-At": "2026-12-14T03:39:41+00:00"},
            )
        )
        snap = await self.source.capture("camera.sun_room_camera")
        self.assertEqual((snap.width, snap.height, snap.source), (1920, 1080, "google_home_web"))
        self.assertEqual(snap.captured_at, datetime(2026, 12, 14, 3, 39, 41, tzinfo=UTC))
        self.assertEqual(self.seen, [("sun_room_camera", "Bearer web-token")])

    async def test_signed_out_maps_to_code(self):
        self.replies.append(
            web.json_response({"error": {"code": "signed_out", "message": "x"}}, status=503)
        )
        with self.assertRaises(CameraError) as caught:
            await self.source.capture("camera.sun_room_camera")
        self.assertEqual(caught.exception.code, "web_signed_out")

    async def test_flat_frame_is_rejected(self):
        self.replies.append(
            web.Response(body=_jpeg(1920, 1080, flat=True), content_type="image/jpeg")
        )
        with self.assertRaises(CameraError) as caught:
            await self.source.capture("camera.sun_room_camera")
        self.assertEqual(caught.exception.code, "web_dark_frame")

    async def test_unreachable(self):
        source = GoogleHomeWebSource("http://127.0.0.1:9", "t", timeout_seconds=2)
        with self.assertRaises(CameraError) as caught:
            await source.capture("camera.sun_room_camera")
        self.assertEqual(caught.exception.code, "web_unreachable")


OLD_SCHEMA = """
CREATE TABLE vision_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT, check_name TEXT NOT NULL, camera TEXT NOT NULL,
    trigger TEXT NOT NULL, checked_at TEXT NOT NULL, state TEXT NOT NULL, confidence REAL NOT NULL,
    target_visible INTEGER NOT NULL, reason TEXT NOT NULL, image_ref TEXT, model TEXT NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0, notify_reason TEXT NOT NULL DEFAULT '',
    notification_id INTEGER, error TEXT NOT NULL DEFAULT '', crop_ref TEXT
);
INSERT INTO vision_results (check_name, camera, trigger, checked_at, state, confidence,
    target_visible, reason, model) VALUES ('check_dog_bowl', 'camera.sun_room_camera', 'api',
    '2026-12-13T02:00:00+00:00', 'full', 0.6, 1, 'kibble', 'grok-4.7');
"""


class LedgerMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_adds_source_columns_after_a_backup_and_keeps_rows(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "vision.sqlite3"
            with sqlite3.connect(path) as connection:
                connection.executescript(OLD_SCHEMA)
            ledger = VisionLedger(str(path))
            old = ledger.recent(5)
            self.assertEqual(
                (old[0]["source"], old[0]["fallback"], old[0]["width"]), ("", "", None)
            )
            backup = Path(f"{path}.pre-source")
            self.assertTrue(backup.exists())
            with sqlite3.connect(backup) as connection:
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(vision_results)")
                }
                self.assertNotIn("source", columns)
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM vision_results").fetchone()[0], 1
                )

    async def test_check_result_records_source_and_resolution(self):
        with TemporaryDirectory() as tmp:
            from homelab.camera import SnapshotStore

            class Vision:
                model = "fake"

                async def classify(self, jpeg, check):
                    return {
                        "state": "full",
                        "confidence": 0.9,
                        "target_visible": True,
                        "reason": "r",
                    }

            async def notify(check, result):
                return 1

            web_down = FakeSource("google_home_web", CameraError("web_signed_out", "x", status=503))
            hold = FakeSource(
                "ha_webrtc_hold",
                Snapshot(
                    "camera.sun_room_camera",
                    "sun_room_camera-20261214T030000Z-0000abcd",
                    _jpeg(1920, 1080),
                    1920,
                    1080,
                    90.0,
                    40.0,
                    datetime(2026, 12, 14, 3, 0, tzinfo=UTC),
                    45000,
                    900,
                    source="ha_webrtc_hold",
                ),
            )
            ledger = VisionLedger(str(Path(tmp) / "vision.sqlite3"))
            service = VisionService(
                ha_url="h",
                ha_token="t",
                store=SnapshotStore(str(Path(tmp) / "camera")),
                ledger=ledger,
                registry=load_registry(),
                vision=Vision(),
                notify=notify,
                sources=[web_down, hold],
            )
            result = await service.run_check("check_dog_bowl")
            self.assertEqual(
                (result["source"], result["width"], result["fallback"]),
                ("ha_webrtc_hold", 1920, "google_home_web:web_signed_out"),
            )
            row = ledger.recent(1)[0]
            self.assertEqual(
                (row["source"], row["width"], row["height"], row["fallback"]),
                ("ha_webrtc_hold", 1920, 1080, "google_home_web:web_signed_out"),
            )
