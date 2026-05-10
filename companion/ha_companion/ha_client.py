"""
M3 — Home Assistant WebSocket session.

Responsibilities
----------------
- Authenticate with the HA WebSocket API using the keyring token (M6).
- Subscribe to state_changed events for the configured entity list.
- Push entity state diffs to a registered HUD callback.
- Call HA services on behalf of gesture / voice actions.
- Maintain an exponential-backoff reconnect loop; buffer pending service
  calls while disconnected and flush them on reconnect.

Protocol reference: https://developers.home-assistant.io/docs/api/websocket
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from collections import deque
from collections.abc import Callable, Coroutine
from typing import Any, Optional

import websockets
from websockets.exceptions import ConnectionClosedError, WebSocketException

from .config import AppConfig, get_ha_token
from .security import build_ssl_context

log = logging.getLogger(__name__)

# Maximum service calls to buffer while disconnected.
_PENDING_QUEUE_MAX = 64
# Backoff: initial 1 s, doubles each attempt, capped at 60 s.
_BACKOFF_INITIAL = 1.0
_BACKOFF_MAX = 60.0


StateCallback = Callable[[str, str, dict[str, Any]], Coroutine[Any, Any, None]]
"""Async callback(entity_id, new_state, attributes) invoked on state changes."""


class HaClient:
    """Asynchronous Home Assistant WebSocket client.

    Usage::

        client = HaClient(config)
        client.on_state_change(my_callback)
        await client.run()   # never returns unless cancelled
    """

    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        self._token: Optional[str] = None  # loaded lazily so errors surface at runtime
        self._state_callbacks: list[StateCallback] = []
        self._pending: deque[dict[str, Any]] = deque(maxlen=_PENDING_QUEUE_MAX)
        self._msg_id = 0
        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._connected = asyncio.Event()

    # ── Public API ────────────────────────────────────────────────────────────

    def on_state_change(self, callback: StateCallback) -> None:
        """Register a coroutine to be called whenever a watched entity changes."""
        self._state_callbacks.append(callback)

    async def call_service(
        self,
        domain: str,
        service: str,
        service_data: Optional[dict[str, Any]] = None,
    ) -> None:
        """Fire a HA service call, buffering it if not currently connected."""
        msg: dict[str, Any] = {
            "type": "call_service",
            "domain": domain,
            "service": service,
        }
        if service_data:
            msg["service_data"] = service_data

        if self._ws is not None:
            try:
                await self._send(msg)
                return
            except WebSocketException:
                pass  # fall through to buffering

        log.warning("HA not connected — buffering service call %s.%s", domain, service)
        self._pending.append(msg)

    async def run(self) -> None:
        """Connect and reconnect forever (call from asyncio.run or as a task)."""
        backoff = _BACKOFF_INITIAL
        while True:
            try:
                await self._connect_and_loop()
                backoff = _BACKOFF_INITIAL  # reset on clean exit
            except (ConnectionClosedError, WebSocketException, OSError) as exc:
                log.warning("HA connection lost (%s) — reconnecting in %.0f s", exc, backoff)
            except asyncio.CancelledError:
                log.info("HA client cancelled — stopping.")
                raise
            except Exception as exc:  # noqa: BLE001
                log.error("Unexpected HA error: %s — reconnecting in %.0f s", exc, backoff)

            self._connected.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX)

    # ── Internal helpers ──────────────────────────────────────────────────────

    async def _connect_and_loop(self) -> None:
        """Open a WebSocket connection, authenticate, subscribe, and process messages."""
        if self._token is None:
            self._token = get_ha_token()

        ssl_ctx = build_ssl_context(self._cfg.ha) if self._cfg.ha.ssl else None

        url = self._cfg.ha.ws_url
        log.info("Connecting to HA at %s", url)

        async with websockets.connect(
            url,
            ssl=ssl_ctx,
            ping_interval=30,
            ping_timeout=10,
            close_timeout=5,
        ) as ws:
            self._ws = ws
            self._msg_id = 0

            # Step 1: receive auth_required
            raw = await ws.recv()
            msg = json.loads(raw)
            if msg.get("type") != "auth_required":
                raise RuntimeError(f"Expected auth_required, got: {msg}")

            # Step 2: send auth
            await ws.send(json.dumps({"type": "auth", "access_token": self._token}))

            raw = await ws.recv()
            msg = json.loads(raw)
            if msg.get("type") == "auth_invalid":
                raise RuntimeError("HA authentication failed — check keyring token.")
            if msg.get("type") != "auth_ok":
                raise RuntimeError(f"Unexpected auth response: {msg}")

            log.info("HA authenticated (HA version %s)", msg.get("ha_version", "?"))

            # Step 3: subscribe to state_changed events
            await self._send({"type": "subscribe_events", "event_type": "state_changed"})

            # Step 4: flush any buffered service calls
            while self._pending:
                await self._send(self._pending.popleft())

            self._connected.set()
            log.info("HA event subscription active — watching %d entities",
                     len(self._cfg.hud.watch_entities))

            # Step 5: message loop
            async for raw in ws:
                await self._handle_message(json.loads(raw))

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        """Dispatch an incoming HA WebSocket message."""
        msg_type = msg.get("type")

        if msg_type == "event":
            event = msg.get("event", {})
            if event.get("event_type") == "state_changed":
                await self._dispatch_state_change(event.get("data", {}))

        elif msg_type == "result":
            if not msg.get("success"):
                log.warning("HA command failed: %s", msg.get("error"))

        elif msg_type == "pong":
            pass  # heartbeat response — no action needed

        else:
            log.debug("Unhandled HA message type: %s", msg_type)

    async def _dispatch_state_change(self, data: dict[str, Any]) -> None:
        """Filter by watched entities and invoke registered state callbacks."""
        entity_id: str = data.get("entity_id", "")
        watch = self._cfg.hud.watch_entities
        if watch and entity_id not in watch:
            return

        new_state_obj = data.get("new_state") or {}
        new_state: str = new_state_obj.get("state", "unavailable")
        attributes: dict[str, Any] = new_state_obj.get("attributes", {})

        log.debug("State change: %s → %s", entity_id, new_state)

        for cb in self._state_callbacks:
            try:
                await cb(entity_id, new_state, attributes)
            except Exception as exc:  # noqa: BLE001
                log.error("State callback error: %s", exc)

    async def _send(self, msg: dict[str, Any]) -> None:
        """Assign a message ID and send over the WebSocket."""
        self._msg_id += 1
        msg = {"id": self._msg_id, **msg}
        assert self._ws is not None
        await self._ws.send(json.dumps(msg))
