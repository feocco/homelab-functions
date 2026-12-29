from __future__ import annotations

import asyncio
import json
import logging
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from aiohttp.test_utils import AioHTTPTestCase
from homelab.hue_signal import (
    DEFAULT_COLOR,
    PALETTE,
    SIGNAL_DURATION_MS,
    HouseSignaler,
    HouseSignalRejected,
    HouseSignalSettings,
    HueBridgeError,
    HueHttpResponse,
    palette_xy,
    parse_house_signal_payload,
    signaling_payload,
)
from homelab.server import Config, create_app

TOKEN = "house-signal-test-token"
APP_KEY = "hue-app-key-do-not-leak"
BRIDGE_HOST = "hue-bridge.example.test"
GROUP_DEFAULT = "11111111-1111-1111-1111-111111111111"
GROUP_NO_OFFICE = "22222222-2222-2222-2222-222222222222"


class FakeHueHttp:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.status = 200
        self.body_text = '{"data":[]}'

    async def put_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any],
    ) -> HueHttpResponse:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "json": json.loads(json.dumps(json_body)),
            }
        )
        return HueHttpResponse(status=self.status, body_text=self.body_text)


def settings(**overrides: Any) -> HouseSignalSettings:
    values = {
        "bridge_host": BRIDGE_HOST,
        "app_key": APP_KEY,
        "group_default": GROUP_DEFAULT,
        "group_no_office": GROUP_NO_OFFICE,
        "timeout_seconds": 5,
    }
    values.update(overrides)
    return HouseSignalSettings(**values)


def make_config(tmp: Path, **overrides: Any) -> Config:
    values = {
        "ha_url": "https://example.ui.nabu.casa",
        "ha_long_lived_token": "ha-long-lived-token",
        "ha_notify_joe_service": "notify.mobile_app_pixel",
        "ha_notify_jess_service": "notify.mobile_app_jess",
        "homelab_functions_token": TOKEN,
        "notification_ledger_path": str(tmp / "notifications.sqlite3"),
        "notification_action_recorder_enabled": False,
        "homelab_catalog_path": str(tmp / "catalog.json"),
        "homelab_smoke_signal_targets_path": str(tmp / "targets.json"),
        "hue_bridge_host": BRIDGE_HOST,
        "hue_app_key": APP_KEY,
        "hue_signal_group_default": GROUP_DEFAULT,
        "hue_signal_group_no_office": GROUP_NO_OFFICE,
    }
    values.update(overrides)
    for name in ("catalog.json", "targets.json"):
        path = tmp / name
        if not path.exists():
            path.write_text("{}", encoding="utf-8")
    return Config(**values)


class PaletteAndValidationTests(unittest.TestCase):
    def test_palette_lookup_returns_static_xy(self) -> None:
        self.assertEqual(palette_xy("blue"), (0.27, 0.29))
        self.assertEqual(palette_xy("rose"), (0.4983, 0.3758))
        self.assertEqual(palette_xy("amber"), (0.4921, 0.4506))
        self.assertEqual(palette_xy("green"), (0.4173, 0.4444))
        self.assertEqual(palette_xy("lavender"), (0.4235, 0.3696))
        self.assertEqual(set(PALETTE), {"blue", "rose", "amber", "green", "lavender"})

    def test_unknown_color_lists_valid_names(self) -> None:
        with self.assertRaises(HouseSignalRejected) as caught:
            palette_xy("cyan")
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("blue", str(caught.exception))
        self.assertIn("rose", str(caught.exception))
        self.assertIn("amber", str(caught.exception))
        self.assertIn("green", str(caught.exception))
        self.assertIn("lavender", str(caught.exception))

    def test_omitted_color_defaults_to_blue(self) -> None:
        color, exclude = parse_house_signal_payload({})
        self.assertEqual(color, DEFAULT_COLOR)
        self.assertIsNone(exclude)

    def test_unknown_exclude_is_rejected(self) -> None:
        with self.assertRaises(HouseSignalRejected) as caught:
            parse_house_signal_payload({"color": "blue", "exclude": "kitchen"})
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.field, "exclude")

    def test_payload_shape_is_one_static_signal_color(self) -> None:
        payload = signaling_payload((0.4921, 0.4506))
        self.assertEqual(
            payload,
            {
                "signaling": {
                    "signal": "alternating",
                    "duration": 1000,
                    "colors": [
                        {"xy": {"x": 0.4921, "y": 0.4506}},
                        {"xy": {"x": 0.4921, "y": 0.4506}},
                    ],
                }
            },
        )
        colors = payload["signaling"]["colors"]
        self.assertEqual(colors[0], colors[1])
        self.assertNotEqual(colors[0]["xy"], {"x": 0.4578, "y": 0.4101})


class SignalerTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_one_put_with_mocked_http(self) -> None:
        http = FakeHueHttp()
        result = await HouseSignaler(settings(), http=http).signal("amber", None)
        self.assertEqual(len(http.calls), 1)
        call = http.calls[0]
        self.assertEqual(
            call["url"],
            f"https://{BRIDGE_HOST}/clip/v2/resource/grouped_light/{GROUP_DEFAULT}",
        )
        self.assertEqual(call["headers"]["hue-application-key"], APP_KEY)
        self.assertEqual(call["json"], signaling_payload(PALETTE["amber"]))
        self.assertEqual(
            result,
            {
                "ok": True,
                "color": "amber",
                "xy": {"x": 0.4921, "y": 0.4506},
                "group": GROUP_DEFAULT,
                "bridge_status": 200,
            },
        )
        self.assertNotIn(APP_KEY, json.dumps(result))

    async def test_exclude_office_uses_no_office_group(self) -> None:
        http = FakeHueHttp()
        result = await HouseSignaler(settings(), http=http).signal("blue", "office")
        self.assertEqual(
            http.calls[0]["url"],
            f"https://{BRIDGE_HOST}/clip/v2/resource/grouped_light/{GROUP_NO_OFFICE}",
        )
        self.assertEqual(result["group"], GROUP_NO_OFFICE)

    async def test_missing_no_office_group_does_not_fall_back(self) -> None:
        http = FakeHueHttp()
        signaler = HouseSignaler(settings(group_no_office=""), http=http)
        with self.assertRaises(HouseSignalRejected) as caught:
            await signaler.signal("blue", "office")
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.code, "hue_no_office_group_not_configured")
        self.assertEqual(http.calls, [])

    async def test_bridge_error_omits_the_key(self) -> None:
        http = FakeHueHttp()
        http.status = 403
        http.body_text = json.dumps({"errors": [{"description": f"unauthorized {APP_KEY}"}]})
        with self.assertRaises(HueBridgeError) as caught:
            await HouseSignaler(settings(), http=http).signal("blue", None)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("unauthorized", str(caught.exception))
        self.assertNotIn(APP_KEY, str(caught.exception))

    async def test_overlapping_signal_waits_for_the_active_duration(self) -> None:
        http = FakeHueHttp()
        signaler = HouseSignaler(settings(), http=http)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await signaler.signal("blue", None)
        second = asyncio.create_task(signaler.signal("amber", None))
        await asyncio.sleep(0.05)
        self.assertEqual(len(http.calls), 1)
        self.assertFalse(second.done())
        result = await second
        elapsed = loop.time() - started
        self.assertEqual(len(http.calls), 2)
        self.assertGreaterEqual(elapsed, SIGNAL_DURATION_MS / 1000)
        self.assertEqual(http.calls[0]["json"], signaling_payload(PALETTE["blue"]))
        self.assertEqual(http.calls[1]["json"], signaling_payload(PALETTE["amber"]))
        self.assertEqual(result["color"], "amber")


class RouteTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = TemporaryDirectory()
        self.http = FakeHueHttp()
        return create_app(make_config(Path(self.tmp.name)), hue_http=self.http)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.tmp.cleanup()

    async def test_unauthenticated_request_is_rejected(self) -> None:
        response = await self.client.post("/v1/house-signal", json={"color": "blue"})
        self.assertEqual(response.status, 401)
        self.assertEqual(self.http.calls, [])

    async def test_success_response_shape(self) -> None:
        response = await self.client.post(
            "/v1/house-signal",
            json={"color": "green"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(
            payload,
            {
                "ok": True,
                "color": "green",
                "xy": {"x": 0.4173, "y": 0.4444},
                "group": GROUP_DEFAULT,
                "bridge_status": 200,
            },
        )
        self.assertEqual(len(self.http.calls), 1)
        self.assertNotIn(APP_KEY, json.dumps(payload))

    async def test_unknown_color_returns_400_with_valid_names(self) -> None:
        response = await self.client.post(
            "/v1/house-signal",
            json={"color": "cyan"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        body = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(body["error"]["detail"], "color")
        for name in PALETTE:
            self.assertIn(name, body["error"]["message"])
        self.assertEqual(self.http.calls, [])

    async def test_unknown_exclude_returns_400(self) -> None:
        response = await self.client.post(
            "/v1/house-signal",
            json={"color": "blue", "exclude": "garage"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        body = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(body["error"]["detail"], "exclude")
        self.assertEqual(self.http.calls, [])

    async def test_bridge_error_returns_502_without_key(self) -> None:
        self.http.status = 400
        self.http.body_text = json.dumps({"errors": [{"description": f"device offline {APP_KEY}"}]})
        response = await self.client.post(
            "/v1/house-signal",
            json={"color": "blue"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        body = await response.json()
        self.assertEqual(response.status, 502)
        self.assertIn("device offline", body["error"]["message"])
        self.assertNotIn(APP_KEY, json.dumps(body))

    async def test_missing_no_office_group_returns_503(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        with TemporaryDirectory() as tmp:
            app = create_app(
                make_config(Path(tmp), hue_signal_group_no_office=""),
                hue_http=self.http,
            )
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    "/v1/house-signal",
                    json={"color": "blue", "exclude": "office"},
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
                body = await response.json()
        self.assertEqual(response.status, 503)
        self.assertEqual(body["error"]["code"], "hue_no_office_group_not_configured")
        self.assertEqual(self.http.calls, [])

    async def test_logs_omit_the_application_key(self) -> None:
        logger = logging.getLogger("homelab-functions")
        with self.assertLogs(logger, level="INFO") as captured:
            response = await self.client.post(
                "/v1/house-signal",
                json={"color": "blue"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
        self.assertEqual(response.status, 200)
        joined = "\n".join(captured.output)
        self.assertNotIn(APP_KEY, joined)
        self.assertIn("house signal color=blue", joined)
