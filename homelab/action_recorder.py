from __future__ import annotations

"""Background recorder for Home Assistant mobile notification actions."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import ClientConnectionError, ClientError

from .feedback import notification_id_from_action
from .home_assistant import HomeAssistantConfig, HomeAssistantError, HomeAssistantWebSocketClient
from .notification_ledger import NotificationLedger

LOGGER = logging.getLogger(__name__)
MOBILE_ACTION_EVENT = "mobile_app_notification_action"
RECONNECT_INITIAL_DELAY_SECONDS = 1.0
RECONNECT_MAX_DELAY_SECONDS = 60.0

Sleep = Callable[[float], Awaitable[object]]


def record_notification_action_event(
    ledger: NotificationLedger,
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """Record one Home Assistant mobile notification action event."""

    if event.get("event_type") != MOBILE_ACTION_EVENT:
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    action = data.get("action")
    if not isinstance(action, str) or not action.strip():
        return None

    action_event: dict[str, Any] = {"action": action.strip(), "event": data}
    parsed_id = notification_id_from_action(action_event["action"])
    if parsed_id is not None:
        action_event["notification_id"] = parsed_id
    for field in ("tag", "group", "reply_text"):
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            action_event[field] = value.strip()

    return ledger.record_action(action_event)


def _failure_reason(exc: BaseException) -> str:
    """Stable reason code. Connector messages include the Home Assistant host."""

    if isinstance(exc, (TimeoutError, OSError, ClientConnectionError)):
        return "connect_failed"
    if isinstance(exc, ClientError):
        return "client_error"
    if isinstance(exc, HomeAssistantError):
        return "home_assistant_unavailable"
    return "unavailable"


async def _default_sleep(delay: float) -> None:
    await asyncio.sleep(delay)


class NotificationActionRecorder:
    """Listen to Home Assistant action events and persist them to the ledger.

    A connect failure is retried with exponential backoff capped at
    ``reconnect_max_delay_seconds``. The handshake runs on its own task, so a
    connect that hangs or is cancelled cannot stop this loop. Each disconnect
    episode logs one warning; later retries in that episode stay at debug
    until the socket is listening again.
    """

    def __init__(
        self,
        ledger: NotificationLedger,
        config: HomeAssistantConfig,
        *,
        client_factory: Callable[
            [HomeAssistantConfig], HomeAssistantWebSocketClient
        ] = HomeAssistantWebSocketClient,
        reconnect_delay_seconds: float = RECONNECT_INITIAL_DELAY_SECONDS,
        reconnect_max_delay_seconds: float = RECONNECT_MAX_DELAY_SECONDS,
        sleep: Sleep | None = None,
        on_recorded: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    ) -> None:
        self.ledger = ledger
        self.config = config
        self.client_factory = client_factory
        self.reconnect_delay_seconds = reconnect_delay_seconds
        self.reconnect_max_delay_seconds = reconnect_max_delay_seconds
        self._sleep = sleep if sleep is not None else _default_sleep
        self.on_recorded = on_recorded
        self.connected = False
        self.last_error = ""
        self.last_action_id: int | None = None
        self._delay = reconnect_delay_seconds
        self._episode_warned = False

    async def run_forever(self) -> None:
        while True:
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._note_failure(exc)
                await self._sleep(self._next_delay())

    async def _run_once(self) -> None:
        client = self.client_factory(self.config)
        # The handshake has its own task. aiohttp cancels the task inside
        # ws_connect when the connect timer fires, and that cancellation must
        # not tear down this loop.
        establish = asyncio.create_task(
            self._establish(client),
            name="homelab-action-recorder-connect",
        )
        try:
            done, _pending = await asyncio.wait(
                {establish},
                timeout=self.config.request_timeout_seconds,
            )
        except asyncio.CancelledError:
            await self._stop_establish(establish)
            raise
        if establish not in done:
            await self._stop_establish(establish)
            # A connect that finished in the gap is kept. A failure or
            # cancellation is one attempt, and the result is already consumed
            # so asyncio does not log it.
            if establish.cancelled() or establish.exception() is not None:
                raise TimeoutError
        try:
            establish.result()
        except asyncio.CancelledError:
            # The handshake task was cancelled without this loop being cancelled.
            raise TimeoutError from None
        try:
            self._mark_connected()
            await client.wait_closed()
        finally:
            self.connected = False
            await client.__aexit__(None, None, None)

    async def _establish(self, client: HomeAssistantWebSocketClient) -> None:
        await client.__aenter__()
        try:
            client.add_event_handler(self.handle_event)
            await client.subscribe_events(MOBILE_ACTION_EVENT)
        except BaseException:
            await client.__aexit__(None, None, None)
            raise

    async def _stop_establish(self, establish: asyncio.Task[None]) -> None:
        if not establish.done():
            establish.cancel()
        await asyncio.gather(establish, return_exceptions=True)

    def _mark_connected(self) -> None:
        self.connected = True
        self.last_error = ""
        self._episode_warned = False
        self._delay = self.reconnect_delay_seconds
        LOGGER.info("Recording Home Assistant mobile notification action events")

    def _note_failure(self, exc: BaseException) -> None:
        self.connected = False
        # /health publishes last_error and this logger is scraped. Connector
        # errors embed the Home Assistant host, so the stored reason is a code.
        self.last_error = _failure_reason(exc)
        if self._episode_warned:
            LOGGER.debug(
                "Home Assistant notification action recorder reconnect failed (%s)",
                self.last_error,
            )
            return
        self._episode_warned = True
        LOGGER.warning(
            "Home Assistant notification action recorder disconnected (%s)",
            self.last_error,
        )

    def _next_delay(self) -> float:
        cap = max(0.0, self.reconnect_max_delay_seconds)
        pause = min(max(0.0, self._delay), cap)
        self._delay = min(pause * 2, cap)
        return pause

    async def handle_event(self, event: dict[str, Any]) -> None:
        result = record_notification_action_event(self.ledger, event)
        if result is not None:
            self.last_action_id = result["action_id"]
            if self.on_recorded is not None:
                await self.on_recorded(event, result)
