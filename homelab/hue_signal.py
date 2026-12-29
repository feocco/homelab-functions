"""Signal house lights through one Hue CLIP v2 grouped-light PUT.

The broker looks up a static xy palette, picks a configured grouped-light id,
and sends one signaling PUT that holds that color. The Hue application key
stays in process config and is never written to logs or responses. TLS
verification is skipped only for the configured Hue bridge host, which
presents a self-signed cert.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Protocol
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector

LOGGER = logging.getLogger("homelab-functions")

BRIDGE_HOST_ENV = "HUE_BRIDGE_HOST"
APP_KEY_ENV = "HUE_APP_KEY"
GROUP_DEFAULT_ENV = "HUE_SIGNAL_GROUP_DEFAULT"
GROUP_NO_OFFICE_ENV = "HUE_SIGNAL_GROUP_NO_OFFICE"

DEFAULT_COLOR = "blue"
SIGNAL_DURATION_MS = 1000
EXCLUDE_OFFICE = "office"

# Static CIE xy pairs. Lookup only; no conversion math.
PALETTE: dict[str, tuple[float, float]] = {
    "blue": (0.27, 0.29),
    "rose": (0.4983, 0.3758),
    "amber": (0.4921, 0.4506),
    "green": (0.4173, 0.4444),
    "lavender": (0.4235, 0.3696),
}
PALETTE_NAMES = tuple(PALETTE)


class HouseSignalRejected(ValueError):
    """A house-signal request that should not be sent to the Hue bridge."""

    def __init__(
        self,
        message: str,
        *,
        status: HTTPStatus,
        code: str,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.field = field


class HueBridgeError(RuntimeError):
    """The Hue bridge rejected the request or could not be reached."""

    def __init__(
        self,
        message: str,
        *,
        status: HTTPStatus = HTTPStatus.BAD_GATEWAY,
        code: str = "hue_bridge_error",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class HueHttpResponse:
    status: int
    body_text: str


class HueHttp(Protocol):
    async def put_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any],
    ) -> HueHttpResponse:
        """PUT JSON to the Hue bridge. Implementations must not log headers."""
        ...


@dataclass(frozen=True)
class HouseSignalSettings:
    bridge_host: str = ""
    app_key: str = ""
    group_default: str = ""
    group_no_office: str = ""
    timeout_seconds: float = 10

    @classmethod
    def from_config(cls, config: Any) -> HouseSignalSettings:
        return cls(
            bridge_host=normalize_bridge_host(str(getattr(config, "hue_bridge_host", "") or "")),
            app_key=str(getattr(config, "hue_app_key", "") or "").strip(),
            group_default=str(getattr(config, "hue_signal_group_default", "") or "").strip(),
            group_no_office=str(getattr(config, "hue_signal_group_no_office", "") or "").strip(),
            timeout_seconds=float(getattr(config, "request_timeout_seconds", 10)),
        )

    def is_configured(self) -> bool:
        return bool(self.bridge_host and self.app_key and self.group_default)


def normalize_bridge_host(value: str) -> str:
    host = value.strip()
    if host.lower().startswith("https://"):
        host = host[8:]
    return host.strip().strip("/")


def palette_xy(color: str) -> tuple[float, float]:
    try:
        return PALETTE[color]
    except KeyError:
        names = ", ".join(PALETTE_NAMES)
        raise HouseSignalRejected(
            f"Unknown color. Valid names: {names}",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field="color",
        ) from None


def signaling_payload(xy: tuple[float, float]) -> dict[str, Any]:
    x, y = xy
    color = {"xy": {"x": x, "y": y}}
    return {
        "signaling": {
            "signal": "alternating",
            "duration": SIGNAL_DURATION_MS,
            "colors": [color, {"xy": {"x": x, "y": y}}],
        }
    }


def parse_house_signal_payload(payload: Any) -> tuple[str, str | None]:
    if not isinstance(payload, dict):
        raise HouseSignalRejected(
            "Request body must be a JSON object",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
        )
    raw_color = payload.get("color", DEFAULT_COLOR)
    if raw_color is None:
        raw_color = DEFAULT_COLOR
    if not isinstance(raw_color, str) or not raw_color.strip():
        raise HouseSignalRejected(
            f"Unknown color. Valid names: {', '.join(PALETTE_NAMES)}",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field="color",
        )
    color = raw_color.strip().lower()
    palette_xy(color)

    raw_exclude = payload.get("exclude")
    if raw_exclude is None or raw_exclude == "":
        return color, None
    if not isinstance(raw_exclude, str):
        raise HouseSignalRejected(
            "exclude must be office when set",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field="exclude",
        )
    exclude = raw_exclude.strip().lower()
    if exclude != EXCLUDE_OFFICE:
        raise HouseSignalRejected(
            "Unknown exclude. Valid value: office",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field="exclude",
        )
    return color, exclude


def resolve_group(settings: HouseSignalSettings, exclude: str | None) -> str:
    if exclude == EXCLUDE_OFFICE:
        if not settings.group_no_office:
            raise HouseSignalRejected(
                "Hue no-office grouped light is not configured",
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                code="hue_no_office_group_not_configured",
                field="exclude",
            )
        return settings.group_no_office
    return settings.group_default


def bridge_error_text(body_text: str, *, app_key: str) -> str:
    text = body_text.strip() or "Hue bridge request failed"
    if app_key:
        text = text.replace(app_key, "")
    try:
        parsed = json.loads(body_text)
    except json.JSONDecodeError:
        return text
    extracted = _clip_error_text(parsed)
    if extracted:
        if app_key:
            extracted = extracted.replace(app_key, "")
        return extracted
    return text


def _clip_error_text(parsed: Any) -> str:
    if isinstance(parsed, dict):
        errors = parsed.get("errors")
        if isinstance(errors, list):
            parts = [
                str(item.get("description") or item.get("error") or "").strip()
                for item in errors
                if isinstance(item, dict)
            ]
            joined = "; ".join(part for part in parts if part)
            if joined:
                return joined
        description = parsed.get("description") or parsed.get("error")
        if isinstance(description, str) and description.strip():
            return description.strip()
    if isinstance(parsed, list):
        parts = []
        for item in parsed:
            if isinstance(item, dict) and isinstance(item.get("error"), dict):
                description = item["error"].get("description")
                if isinstance(description, str) and description.strip():
                    parts.append(description.strip())
        if parts:
            return "; ".join(parts)
    return ""


class AiohttpHueHttp:
    """PUT to one Hue bridge host with TLS verification skipped for that host."""

    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds

    async def put_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any],
    ) -> HueHttpResponse:
        timeout = ClientTimeout(total=self.timeout_seconds)
        connector = TCPConnector(ssl=False)
        try:
            async with (
                ClientSession(timeout=timeout, connector=connector) as session,
                session.put(url, headers=headers, json=json_body, ssl=False) as response,
            ):
                body_text = await response.text()
                return HueHttpResponse(status=response.status, body_text=body_text)
        except TimeoutError as exc:
            raise HueBridgeError(
                "Timed out calling Hue bridge",
                status=HTTPStatus.GATEWAY_TIMEOUT,
                code="hue_timeout",
            ) from exc
        except ClientError as exc:
            raise HueBridgeError("Hue bridge request failed") from exc


class HouseSignaler:
    """Send one grouped-light signal to the configured Hue bridge."""

    def __init__(
        self,
        settings: HouseSignalSettings,
        *,
        http: HueHttp | None = None,
    ) -> None:
        self.settings = settings
        self.http = http or AiohttpHueHttp(settings.timeout_seconds)
        self._gate = asyncio.Lock()
        self._active_until = 0.0

    @classmethod
    def from_config(cls, config: Any, *, http: HueHttp | None = None) -> HouseSignaler:
        return cls(HouseSignalSettings.from_config(config), http=http)

    async def signal(self, color: str, exclude: str | None) -> dict[str, Any]:
        if not self.settings.is_configured():
            raise HouseSignalRejected(
                "Hue bridge is not configured",
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                code="hue_not_configured",
            )
        xy = palette_xy(color)
        group = resolve_group(self.settings, exclude)
        url = (
            f"https://{self.settings.bridge_host}/clip/v2/resource/grouped_light/"
            f"{quote(group, safe='')}"
        )
        headers = {
            "hue-application-key": self.settings.app_key,
            "Content-Type": "application/json",
        }
        async with self._gate:
            loop = asyncio.get_running_loop()
            wait = self._active_until - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            response = await self.http.put_json(
                url, headers=headers, json_body=signaling_payload(xy)
            )
            if response.status >= 400:
                raise HueBridgeError(
                    bridge_error_text(response.body_text, app_key=self.settings.app_key)
                )
            self._active_until = loop.time() + (SIGNAL_DURATION_MS / 1000)
        LOGGER.info(
            "house signal color=%s group=%s bridge_status=%s", color, group, response.status
        )
        return {
            "ok": True,
            "color": color,
            "xy": {"x": xy[0], "y": xy[1]},
            "group": group,
            "bridge_status": response.status,
        }
