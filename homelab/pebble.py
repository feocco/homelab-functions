"""Pebble Index ring relay.

The phone posts multipart audio or JSON. This module turns that into a JSON
event, archives the audio permanently on the private data volume (see
``homelab.pebble_archive``), and forwards only the JSON. The ring id comes from the
device id the phone app puts in each recording's delivery id
(``ring_<12 hex>-<collection index>-<uuid>``). Deliveries without one fall back
to the ring that the bearer token belongs to. single-click-hold goes to the personal Grok
webhook. double-click-hold goes to the work Grok webhook, on every ring. It
never logs ring tokens, ring ids, transcripts, webhook keys, or the xAI key.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, FormData

from .catchup import is_catchup_request
from .pebble_archive import ClipLocation, PebbleAudioArchive, validate_ring_id


LOGGER = logging.getLogger("homelab-functions")

DEFAULT_GROK_PEBBLE_WEBHOOK_URL = (
    "https://api2.cursor.sh/automations/webhook/e3f09362-8a64-5de6-989c-c5d4b75e6238"
)
DEFAULT_RING_ID = "ring-1"
DEFAULT_STT_URL = "https://api.x.ai/v1/stt"
DEFAULT_STT_MODEL = "grok-voice-transcribe-2.0"
MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_PEBBLE_BODY_BYTES = 9 * 1024 * 1024
MAX_TEXT_FIELD_BYTES = 64 * 1024
MAX_TEXT_FIELDS = 32
MAX_EVENT_ID_LENGTH = 200
EVENT_FRESHNESS_WINDOW = timedelta(minutes=5)

_DEVICE_DELIVERY_RE = re.compile(
    r"^ring_(?P<device>[0-9A-Fa-f]{12})-\d+-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_AUTHORIZATION_RE = re.compile(r"(?i)(authorization:\s*bearer\s+)\S+")
_CATCHUP_AUDIO_LINK_RE = re.compile(r"(/listen/)[A-Za-z0-9_-]+")
_BEARER_PREFIX = "Bearer "
_FORWARDED_SOURCE_FIELDS = frozenset(
    {
        "audio_duration_seconds",
        "client",
        "event_id",
        "event_type",
        "recordedAt",
        "test",
        "timestamp",
        "transcript",
        "transcription",
        "trigger",
    }
)


class PebbleRequestError(Exception):
    def __init__(
        self,
        status: HTTPStatus,
        code: str,
        message: str,
        *,
        detail: str | None = None,
        upstream_status: int | None = None,
        upstream_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.detail = detail
        self.upstream_status = upstream_status
        self.upstream_body = upstream_body


class WebhookError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"webhook status {status}")
        self.status = status


@dataclass(frozen=True)
class Transcript:
    text: str
    duration_seconds: float | None


class PressCount(enum.IntEnum):
    SINGLE = 1
    DOUBLE = 2


@dataclass(frozen=True)
class PressRoute:
    """Canonical gesture and the env pair that receives it."""

    trigger: str
    press_count: PressCount
    destination: str
    url_env: str
    key_env: str
    missing_code: str


PRESS_ROUTES: tuple[PressRoute, ...] = (
    PressRoute(
        "single-click-hold",
        PressCount.SINGLE,
        "personal",
        "GROK_PEBBLE_WEBHOOK_URL",
        "GROK_PEBBLE_WEBHOOK_KEY",
        "webhook_not_configured",
    ),
    PressRoute(
        "double-click-hold",
        PressCount.DOUBLE,
        "work",
        "GROK_PEBBLE_WORK_WEBHOOK_URL",
        "GROK_PEBBLE_WORK_WEBHOOK_KEY",
        "work_webhook_not_configured",
    ),
)
_PRESS_ROUTES_BY_TRIGGER = {route.trigger: route for route in PRESS_ROUTES}


@dataclass(frozen=True)
class RingToken:
    """One ring's bearer token and the id its clips are archived under."""

    ring_id: str
    token: str


def ring_tokens_from_env(primary_token: str, primary_ring_id: str, extra: str) -> tuple[RingToken, ...]:
    """Build the ring table from ``PEBBLE_RING_TOKEN``/``PEBBLE_RING_ID`` plus ``PEBBLE_RING_TOKENS``.

    ``extra`` is comma-separated ``ring_id=token`` pairs, for example
    ``ring-2=<token>``. Raises ValueError on a malformed entry, a bad ring id,
    or a repeated ring id or token, without echoing any token.
    """

    rings: list[RingToken] = []
    if primary_token:
        rings.append(RingToken(validate_ring_id(primary_ring_id or DEFAULT_RING_ID), primary_token))
    for index, entry in enumerate(part.strip() for part in extra.split(",")):
        if not entry:
            continue
        ring_id, separator, token = entry.partition("=")
        if not separator or not token.strip():
            raise ValueError(f"PEBBLE_RING_TOKENS entry {index} must be ring_id=token")
        rings.append(RingToken(validate_ring_id(ring_id.strip()), token.strip()))
    if len({ring.ring_id for ring in rings}) != len(rings):
        raise ValueError("pebble ring ids must be unique")
    if len({ring.token for ring in rings}) != len(rings):
        raise ValueError("pebble ring tokens must be unique")
    return tuple(rings)


def ring_id_for_event(event_id: str, token_ring_id: str) -> tuple[str, str]:
    """Return ``(ring_id, source)`` for one event.

    The Index app builds a recording's delivery id as
    ``ring_<device id>-<collection index>-<uuid>`` (coredevices/mobileapp
    ``RingSync.kt``). The lowercased device id is the ring id. Text-only
    deliveries (``text-<n>``) and derived ids carry no device, so they use the
    ring whose token signed the request.
    """

    match = _DEVICE_DELIVERY_RE.fullmatch(event_id)
    if match is None:
        return token_ring_id, "token"
    return match["device"].lower(), "delivery-id"


def ring_for_authorization(authorization: str, rings: tuple[RingToken, ...]) -> str | None:
    """Return the ring id whose token matches, checking every ring in constant time."""

    matched = None
    for ring in rings:
        if bearer_token_matches(authorization, ring.token):
            matched = ring.ring_id
    return matched


@dataclass(frozen=True)
class PebbleSettings:
    rings: tuple[RingToken, ...]
    webhook_url: str
    webhook_key: str
    work_webhook_url: str
    work_webhook_key: str
    xai_api_key: str
    xai_stt_model: str
    timeout_seconds: float

    @classmethod
    def from_config(cls, config: Any) -> "PebbleSettings":
        return cls(
            rings=ring_tokens_from_env(
                config.pebble_ring_token,
                config.pebble_ring_id,
                config.pebble_ring_tokens,
            ),
            webhook_url=config.grok_pebble_webhook_url,
            webhook_key=config.grok_pebble_webhook_key,
            work_webhook_url=config.grok_pebble_work_webhook_url,
            work_webhook_key=config.grok_pebble_work_webhook_key,
            xai_api_key=config.xai_api_key,
            xai_stt_model=config.xai_stt_model,
            timeout_seconds=config.request_timeout_seconds,
        )

    def credentials_for(self, route: PressRoute) -> tuple[str, str]:
        return {
            "personal": (self.webhook_url, self.webhook_key),
            "work": (self.work_webhook_url, self.work_webhook_key),
        }[route.destination]


def press_route_for(event_type: str) -> PressRoute:
    """Map a Pebble trigger to a press count. Unknown gestures raise."""

    route = _PRESS_ROUTES_BY_TRIGGER.get(event_type.strip().casefold())
    if route is None:
        LOGGER.warning(
            "pebble relay rejected code=unknown_press_count event_type=%s",
            _escaped_log_value(event_type.strip()),
        )
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "unknown_press_count",
            "event type is not a single or double press-and-hold",
            detail="event_type",
        )
    return route


def require_webhook(settings: PebbleSettings, route: PressRoute) -> tuple[str, str]:
    """Return the route's URL and key, or raise when either is unset."""

    url, key = settings.credentials_for(route)
    missing = [env for env, value in ((route.url_env, url), (route.key_env, key)) if not value]
    if not missing:
        return url, key
    LOGGER.error(
        "pebble relay destination unavailable code=%s press_count=%s destination=%s missing=%s",
        route.missing_code,
        int(route.press_count),
        route.destination,
        ",".join(missing),
    )
    raise PebbleRequestError(
        HTTPStatus.SERVICE_UNAVAILABLE,
        route.missing_code,
        _missing_env_message(missing),
    )


def _missing_env_message(names: list[str]) -> str:
    if len(names) == 1:
        return f"{names[0]} is not configured"
    return f"{' and '.join(names)} are not configured"


class SecretRedactingFilter(logging.Filter):
    """Drop configured secrets and bearer values from log records."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self.secrets = tuple(secret for secret in secrets if len(secret) >= 12)

    def filter(self, record: logging.LogRecord) -> bool:
        rendered = self._redact(record.getMessage())
        record.msg = rendered
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self._redact(record.exc_text)
        if record.stack_info:
            record.stack_info = self._redact(record.stack_info)
        return True

    def _redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        text = _CATCHUP_AUDIO_LINK_RE.sub(r"\1[redacted]", text)
        return _AUTHORIZATION_RE.sub(r"\1[redacted]", text)


def install_secret_redaction(*secrets: str) -> None:
    redactor = SecretRedactingFilter(tuple(secrets))
    for name in ("homelab-functions", "aiohttp.access", "aiohttp.server", "aiohttp.web"):
        logger = logging.getLogger(name)
        logger.addFilter(redactor)
    # Handler filters also see records from every other logger, including tracebacks.
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)


def bearer_token_matches(authorization: str, expected: str) -> bool:
    """Compare a bearer token in constant time, including when lengths differ."""

    presented = authorization[len(_BEARER_PREFIX) :] if authorization.startswith(_BEARER_PREFIX) else ""
    presented_digest = hashlib.sha256(presented.encode()).digest()
    expected_digest = hashlib.sha256(expected.encode()).digest()
    digest_matches = hmac.compare_digest(presented_digest, expected_digest)
    prefix_matches = authorization.startswith(_BEARER_PREFIX)
    return bool(expected) and prefix_matches and digest_matches


def timestamp_from_recorded_at(value: str) -> str:
    try:
        milliseconds = int(value)
    except ValueError as exc:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "recordedAt must be unix milliseconds",
            detail="recordedAt",
        ) from exc
    if milliseconds < 0:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "recordedAt must be unix milliseconds",
            detail="recordedAt",
        )
    try:
        moment = datetime.fromtimestamp(milliseconds / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "recordedAt must be unix milliseconds",
            detail="recordedAt",
        ) from exc
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def normalize_timestamp(value: str) -> str:
    text = value.strip()
    if text.isdigit():
        return timestamp_from_recorded_at(text)
    parsed = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        moment = datetime.fromisoformat(parsed)
    except ValueError as exc:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "timestamp must be an ISO-8601 time",
            detail="timestamp",
        ) from exc
    if moment.tzinfo is None:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "timestamp must include a timezone",
            detail="timestamp",
        )
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_duration(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "audio_duration_seconds must be a number",
            detail="audio_duration_seconds",
        ) from exc
    if parsed < 0 or parsed > 24 * 60 * 60:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "audio_duration_seconds is out of range",
            detail="audio_duration_seconds",
        )
    return parsed


def _require_text(value: str, field: str, *, limit: int) -> str:
    text = value.strip()
    if not text:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            f"{field} must be a non-empty string",
            detail=field,
        )
    if len(text) > limit:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            f"{field} is too long",
            detail=field,
        )
    return text


class PebbleLedger:
    """Event-id dedupe. Audio lives in ``PebbleAudioArchive``, not here."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        database = Path(path)
        database.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            connection.commit()
        finally:
            connection.close()

    def claim(self, event_id: str) -> str:
        """Return ``new``, ``in_progress``, or ``duplicate``.

        Pending rows are cleared on process startup, so an existing pending
        row always belongs to a live request and must not be stolen.
        """

        stamp = _utc_now()
        with self._transaction() as connection:
            inserted = connection.execute(
                """
                INSERT INTO events (event_id, status, created_at, updated_at)
                VALUES (?, 'pending', ?, ?)
                ON CONFLICT(event_id) DO NOTHING
                """,
                (event_id, stamp, stamp),
            )
            if inserted.rowcount == 1:
                return "new"
            row = connection.execute(
                "SELECT status FROM events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("event claim disappeared")
            if row["status"] in {"forwarded", "accepted"}:
                return "duplicate"
            return "in_progress"

    def mark_forwarded(self, event_id: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "UPDATE events SET status = 'forwarded', updated_at = ? WHERE event_id = ?",
                (_utc_now(), event_id),
            )

    def mark_accepted(self, event_id: str) -> None:
        """Mark the event done without forwarding, so retries are duplicates."""

        with self._transaction() as connection:
            connection.execute(
                "UPDATE events SET status = 'accepted', updated_at = ? WHERE event_id = ?",
                (_utc_now(), event_id),
            )

    def release(self, event_id: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM events WHERE event_id = ? AND status = 'pending'",
                (event_id,),
            )

    def release_pending(self) -> None:
        with self._transaction() as connection:
            connection.execute("DELETE FROM events WHERE status = 'pending'")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connect()
            try:
                with connection:
                    yield connection
            finally:
                connection.close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection


class AiohttpJsonForwarder:
    """POST a JSON object. The body is the caller's object and nothing else."""

    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds

    async def post_json(self, url: str, key: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        timeout = ClientTimeout(total=self.timeout_seconds)
        headers = {
            "Authorization": f"{_BEARER_PREFIX}{key}",
            "Content-Type": "application/json",
        }
        try:
            async with ClientSession(timeout=timeout) as session:
                async with session.post(url, data=body, headers=headers, allow_redirects=False) as response:
                    await response.read()
                    if response.status >= 400 or 300 <= response.status < 400:
                        raise WebhookError(response.status)
        except asyncio.TimeoutError as exc:
            raise PebbleRequestError(
                HTTPStatus.GATEWAY_TIMEOUT,
                "webhook_timeout",
                "Timed out forwarding the pebble event",
            ) from exc
        except ClientError as exc:
            raise PebbleRequestError(
                HTTPStatus.BAD_GATEWAY,
                "webhook_failed",
                "Grok webhook request failed",
            ) from exc
        except WebhookError as exc:
            raise PebbleRequestError(
                HTTPStatus.BAD_GATEWAY,
                "webhook_failed",
                "Grok webhook rejected the pebble event",
            ) from exc


class XaiSpeechTranscriber:
    """Transcribe one audio file with xAI. The API key stays in the header."""

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_seconds: float,
        *,
        url: str = DEFAULT_STT_URL,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.url = url

    async def transcribe(self, audio: bytes, *, filename: str, content_type: str) -> Transcript:
        form = FormData()
        form.add_field("model", self.model)
        safe_name = Path(filename).name or "recording.m4a"
        form.add_field(
            "file",
            audio,
            filename=safe_name,
            content_type=content_type or "audio/mp4",
        )
        timeout = ClientTimeout(total=self.timeout_seconds)
        headers = {"Authorization": f"{_BEARER_PREFIX}{self.api_key}"}
        started = time.perf_counter()
        try:
            async with ClientSession(timeout=timeout) as session:
                async with session.post(
                    self.url,
                    data=form,
                    headers=headers,
                    allow_redirects=False,
                ) as response:
                    raw = await response.read()
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    if response.status != 200:
                        LOGGER.warning(
                            "pebble stt failed status=%s elapsed_ms=%s body_len=%s",
                            response.status,
                            elapsed_ms,
                            len(raw),
                        )
                        raise PebbleRequestError(
                            HTTPStatus.BAD_GATEWAY,
                            "transcription_failed",
                            "Speech-to-text request failed",
                            upstream_status=response.status,
                            upstream_body=raw.decode("utf-8", errors="replace")[:500],
                        )
        except PebbleRequestError:
            raise
        except asyncio.TimeoutError as exc:
            LOGGER.warning(
                "pebble stt timeout elapsed_ms=%s",
                int((time.perf_counter() - started) * 1000),
            )
            raise PebbleRequestError(
                HTTPStatus.GATEWAY_TIMEOUT,
                "transcription_timeout",
                "Timed out transcribing audio",
            ) from exc
        except ClientError as exc:
            LOGGER.warning(
                "pebble stt client_error type=%s elapsed_ms=%s",
                type(exc).__name__,
                int((time.perf_counter() - started) * 1000),
            )
            raise PebbleRequestError(
                HTTPStatus.BAD_GATEWAY,
                "transcription_failed",
                "Speech-to-text request failed",
            ) from exc
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            LOGGER.warning("pebble stt invalid_json elapsed_ms=%s body_len=%s", elapsed_ms, len(raw))
            raise PebbleRequestError(
                HTTPStatus.BAD_GATEWAY,
                "transcription_failed",
                "Speech-to-text returned invalid JSON",
            ) from exc
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            LOGGER.warning("pebble stt invalid_payload elapsed_ms=%s", elapsed_ms)
            raise PebbleRequestError(
                HTTPStatus.BAD_GATEWAY,
                "transcription_failed",
                "Speech-to-text returned invalid JSON",
            )
        duration = payload.get("duration") if isinstance(payload, dict) else None
        duration_seconds = float(duration) if isinstance(duration, (int, float)) else None
        LOGGER.info(
            "pebble stt status=200 elapsed_ms=%s text_empty=%s",
            elapsed_ms,
            not bool(text.strip()),
        )
        return Transcript(text=text.strip(), duration_seconds=duration_seconds)


def prepare_pebble_storage(ledger_path: str) -> None:
    """Recover interrupted claims on process startup."""

    if Path(ledger_path).exists():
        PebbleLedger(ledger_path).release_pending()


async def read_pebble_request(request: Any) -> tuple[dict[str, Any], bytes | None, str, str]:
    _ensure_request_body_within_limit(request)
    content_type = request.content_type
    if content_type == "application/json":
        return await _read_json(request)
    if content_type == "multipart/form-data":
        return await _read_multipart(request)
    raise PebbleRequestError(
        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
        "unsupported_media_type",
        "Content-Type must be multipart/form-data or application/json",
    )


async def relay_event(
    request: Any,
    *,
    settings: PebbleSettings,
    ledger: PebbleLedger,
    archive: PebbleAudioArchive,
    forwarder: Any,
    transcriber: Any | None,
    catchup: Any | None = None,
    on_transcript: Any | None = None,
) -> dict[str, Any]:
    """Archive, transcribe, and forward one ring event.

    ``catchup`` (``homelab.server.Catchup``) takes over a personal-gesture
    "catch me up" instead of forwarding it, and otherwise adds ``reply_to``
    when the event answers the question in the last catch-up.
    """

    if not settings.rings:
        raise PebbleRequestError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "pebble_not_configured",
            "PEBBLE_RING_TOKEN is not configured",
        )
    token_ring_id = ring_for_authorization(request.headers.get("Authorization", ""), settings.rings)
    if token_ring_id is None:
        raise PebbleRequestError(
            HTTPStatus.UNAUTHORIZED,
            "unauthorized",
            "Invalid or missing pebble bearer token",
        )

    fields, audio, filename, content_type = await read_pebble_request(request)
    now = datetime.now(timezone.utc)
    event = _normalize(fields, audio, request.headers, now=now)
    route = press_route_for(event["event_type"])
    ring_id, ring_id_source = ring_id_for_event(event["event_id"], token_ring_id)
    needs_transcript = event["transcript"] is None
    if needs_transcript and audio is None:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "transcription is required when no audio is attached",
            detail="transcription",
        )
    if needs_transcript and transcriber is None and not settings.xai_api_key:
        raise PebbleRequestError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "transcription_not_configured",
            "XAI_API_KEY is not configured",
        )
    duration = None if needs_transcript else _parse_duration(fields.get("audio_duration_seconds"))
    claim = ledger.claim(event["event_id"])
    if claim == "duplicate":
        LOGGER.info("pebble relay duplicate event=%s", event_log_id(event["event_id"]))
        return {"status": "duplicate", "event_id": event["event_id"], "duplicate": True}
    if claim == "in_progress":
        raise PebbleRequestError(
            HTTPStatus.CONFLICT,
            "event_in_progress",
            "A Pebble event with this id is already being processed",
            detail="event_id",
        )
    try:
        clip = _archive_clip(archive, ring_id, ring_id_source, event, audio, filename, content_type, fields, request.headers, now)
        transcript_text = event["transcript"]
        if needs_transcript:
            active = transcriber or XaiSpeechTranscriber(
                settings.xai_api_key,
                settings.xai_stt_model,
                settings.timeout_seconds,
            )
            transcribed = await active.transcribe(audio or b"", filename=filename, content_type=content_type)
            transcript_text = transcribed.text
            duration = transcribed.duration_seconds
            if on_transcript is not None and transcript_text:
                await on_transcript()
            if clip is not None:
                archive.set_transcript(clip, transcript_text, "xai-stt")
            if not transcript_text:
                return _accepted_result(ledger, event["event_id"], "empty_transcript")
        try:
            webhook_url, webhook_key = require_webhook(settings, route)
        except PebbleRequestError as exc:
            if exc.code == route.missing_code:
                return _accepted_result(ledger, event["event_id"], exc.code)
            raise
        personal = catchup is not None and route.destination == "personal"
        if personal and is_catchup_request(transcript_text or ""):
            delivered = await catchup.on_ring_request(ring_id=ring_id, event_id=event["event_id"])
        else:
            delivered = None
            payload = _forward_payload(event, ring_id, transcript_text or "", duration, fields)
            reply_to = catchup.link_reply(event["event_id"]) if personal else None
            if reply_to is not None:
                payload["reply_to"] = reply_to
            await forwarder.post_json(webhook_url, webhook_key, payload)
    except BaseException:
        ledger.release(event["event_id"])
        raise
    ledger.mark_forwarded(event["event_id"])
    if delivered is not None:
        LOGGER.info("pebble relay catch-up event=%s", event_log_id(event["event_id"]))
        return {
            "status": "catchup",
            "event_id": event["event_id"],
            "duplicate": False,
            "notification_id": delivered["notification_id"],
        }
    LOGGER.info(
        "pebble relay forwarded event=%s press_count=%s destination=%s",
        event_log_id(event["event_id"]),
        int(route.press_count),
        route.destination,
    )
    return {"status": "forwarded", "event_id": event["event_id"], "duplicate": False}


def _accepted_result(ledger: PebbleLedger, event_id: str, code: str) -> dict[str, Any]:
    """Record a kept event that will not be forwarded, and stop phone retries."""

    ledger.mark_accepted(event_id)
    LOGGER.info(
        "pebble relay accepted event=%s code=%s",
        event_log_id(event_id),
        code,
    )
    return {"status": "accepted", "event_id": event_id, "duplicate": False, "code": code}


def _archive_clip(
    archive: PebbleAudioArchive,
    ring_id: str,
    ring_id_source: str,
    event: dict[str, Any],
    audio: bytes | None,
    filename: str,
    content_type: str,
    fields: dict[str, Any],
    headers: Any,
    now: datetime,
) -> ClipLocation | None:
    if audio is None:
        return None
    return archive.store(
        ring_id=ring_id,
        ring_id_source=ring_id_source,
        event_id=event["event_id"],
        gesture=event["event_type"],
        recorded_at=event["timestamp"],
        received_at=now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        audio=audio,
        content_type=content_type,
        original_filename=filename,
        transcript=event["transcript"],
        transcript_source=None if event["transcript"] is None else "ring",
        fields={key: value for key, value in fields.items() if isinstance(value, (str, int, float))},
        headers=headers,
    )


def _normalize(
    fields: dict[str, Any],
    audio: bytes | None,
    headers: Any,
    *,
    now: datetime,
) -> dict[str, Any]:
    event_type = fields.get("event_type") or fields.get("trigger") or headers.get("X-Index-Trigger")
    if not isinstance(event_type, str):
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "event type is required",
            detail="event_type",
        )
    event_type = _require_text(event_type, "event_type", limit=80)
    recorded_at = fields.get("recordedAt")
    timestamp_field = fields.get("timestamp")
    if recorded_at is None and timestamp_field is None:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "recordedAt or timestamp is required",
            detail="recordedAt",
        )
    if recorded_at is not None and not isinstance(recorded_at, str):
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "recordedAt must be a string",
            detail="recordedAt",
        )
    if timestamp_field is not None and not isinstance(timestamp_field, str):
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "timestamp must be a string",
            detail="timestamp",
        )
    timestamp = (
        timestamp_from_recorded_at(recorded_at)
        if isinstance(recorded_at, str)
        else normalize_timestamp(timestamp_field or "")
    )
    _validate_event_freshness(
        timestamp,
        now=now,
        detail="recordedAt" if recorded_at is not None else "timestamp",
    )
    explicit_id = fields.get("event_id") or headers.get("X-Index-Delivery")
    if explicit_id is not None:
        if not isinstance(explicit_id, str):
            raise PebbleRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "event_id must be a string",
                detail="event_id",
            )
        event_id = _require_text(explicit_id, "event_id", limit=MAX_EVENT_ID_LENGTH)
    else:
        transcript_hint = fields.get("transcription") if isinstance(fields.get("transcription"), str) else ""
        material = transcript_hint or hashlib.sha256(audio or b"").hexdigest()
        client = fields.get("client") if isinstance(fields.get("client"), str) else ""
        identity = "\n".join((event_type, recorded_at or timestamp, client, material))
        event_id = hashlib.sha256(identity.encode()).hexdigest()
    transcript = fields.get("transcript") if isinstance(fields.get("transcript"), str) else None
    transcription = fields.get("transcription") if isinstance(fields.get("transcription"), str) else None
    chosen = transcript if transcript and transcript.strip() else transcription
    if chosen is not None and not chosen.strip():
        chosen = None
    return {
        "event_id": event_id,
        "event_type": event_type,
        "timestamp": timestamp,
        "transcript": None if chosen is None else chosen.strip(),
    }


def _forward_payload(
    event: dict[str, Any],
    ring_id: str,
    transcript: str,
    duration: float | None,
    fields: dict[str, Any],
) -> dict[str, Any]:
    original = {key: value for key, value in fields.items() if key in _FORWARDED_SOURCE_FIELDS}
    payload: dict[str, Any] = {
        "event_id": event["event_id"],
        "event_type": event["event_type"],
        "timestamp": event["timestamp"],
        "transcript": transcript,
        "audio_duration_seconds": duration,
        "ring_id": ring_id,
    }
    for key, value in original.items():
        if key not in payload:
            payload[key] = value
    payload["original"] = original
    return payload


def _validate_event_freshness(timestamp: str, *, now: datetime, detail: str) -> None:
    moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if moment < now - EVENT_FRESHNESS_WINDOW or moment > now + EVENT_FRESHNESS_WINDOW:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "event timestamp is outside the freshness window",
            detail=detail,
        )


def event_log_id(event_id: str) -> str:
    """The id logs use for an event. Raw ids embed the ring's device id, so logs never carry them.

    It matches the hash suffix of the event's archived file name.
    """

    return hashlib.sha256(event_id.encode()).hexdigest()[:16]


def _escaped_log_value(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


async def _read_json(request: Any) -> tuple[dict[str, Any], None, str, str]:
    try:
        payload = await request.json()
    except json.JSONDecodeError as exc:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Request body must be a JSON object",
        ) from exc
    _ensure_request_body_within_limit(request)
    if not isinstance(payload, dict):
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Request body must be a JSON object",
        )
    if "audio" in payload:
        raise PebbleRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Send audio as multipart/form-data",
            detail="audio",
        )
    fields: dict[str, Any] = {}
    for key, value in payload.items():
        if not isinstance(key, str):
            raise PebbleRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "JSON keys must be strings",
            )
        if value is None or isinstance(value, (dict, list)):
            raise PebbleRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                f"{key} must be a string or number",
                detail=key,
            )
        if isinstance(value, bool):
            fields[key] = "true" if value else "false"
            continue
        if isinstance(value, (int, float)) and key == "audio_duration_seconds":
            fields[key] = value
            continue
        if isinstance(value, (int, float)):
            fields[key] = str(value)
            continue
        if not isinstance(value, str):
            raise PebbleRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                f"{key} must be a string or number",
                detail=key,
            )
        fields[key] = value
    return fields, None, "", ""


async def _read_multipart(request: Any) -> tuple[dict[str, Any], bytes | None, str, str]:
    fields: dict[str, Any] = {}
    audio: bytes | None = None
    filename = "recording.m4a"
    content_type = "audio/mp4"
    reader = await request.multipart()
    while True:
        _ensure_request_body_within_limit(request)
        part = await reader.next()
        if part is None:
            break
        name = part.name or ""
        if len(fields) + (1 if audio is not None else 0) >= MAX_TEXT_FIELDS and name != "audio":
            raise PebbleRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "Too many form fields",
            )
        if name == "audio" or part.filename:
            if name != "audio":
                raise PebbleRequestError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_request",
                    "Only the audio file part is accepted",
                    detail=name or "file",
                )
            audio = await _read_limited(part, MAX_AUDIO_BYTES, "audio", request=request)
            filename = Path(part.filename or "recording.m4a").name or "recording.m4a"
            content_type = part.headers.get("Content-Type", "audio/mp4").split(";", 1)[0].strip()
            continue
        raw = await _read_limited(part, MAX_TEXT_FIELD_BYTES, name or "field", request=request)
        _ensure_request_body_within_limit(request)
        try:
            fields[name] = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PebbleRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "Form fields must be UTF-8 text",
                detail=name or "field",
            ) from exc
    if audio == b"":
        audio = None
    return fields, audio, filename, content_type or "audio/mp4"


async def _read_limited(part: Any, limit: int, field: str, *, request: Any) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await part.read_chunk(64 * 1024)
        if not chunk:
            break
        _ensure_request_body_within_limit(request)
        size += len(chunk)
        if size > limit:
            code_status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE if field == "audio" else HTTPStatus.BAD_REQUEST
            raise PebbleRequestError(
                code_status,
                "audio_too_large" if field == "audio" else "invalid_request",
                "Audio payload is too large" if field == "audio" else f"{field} is too long",
                detail=field,
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _ensure_request_body_within_limit(request: Any) -> None:
    content_length = request.content_length
    received = getattr(request.content, "total_bytes", 0)
    if (content_length is not None and content_length > MAX_PEBBLE_BODY_BYTES) or (
        received > MAX_PEBBLE_BODY_BYTES
    ):
        raise PebbleRequestError(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            "request_too_large",
            "Pebble request body is too large",
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
