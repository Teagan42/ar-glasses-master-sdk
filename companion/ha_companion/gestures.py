"""
M5 — Gesture controller: Rokid temple ring → Home Assistant service calls.

The Rokid Air/Max expose a capacitive touch ring on the right temple.  When
the glasses are connected over USB, button/touch events arrive on the same
HID interrupt endpoint as IMU data (packet_type=0x02, decoded by the Rust
IMU daemon into JSON ButtonEvent messages).

This module reads those events from the IMU daemon's Unix socket and maps
them to HA service calls according to the gesture configuration.

Destructive actions (unlock, disarm, door open) require a two-step
confirmation: the user must repeat the same gesture within CONFIRM_WINDOW_S
seconds to execute.

Button state bitmask (from imu-daemon/src/hid.rs):
    bit 0  touch (finger present)
    bit 1  single-tap
    bit 2  double-tap
    bit 3  long-press
    bit 4–7 reserved
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from enum import IntFlag
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .config import AppConfig
    from .ha_client import HaClient
    from .hud import Hud

log = logging.getLogger(__name__)

CONFIRM_WINDOW_S = 3.0  # seconds to re-trigger for 2-step confirm


class ButtonBits(IntFlag):
    TOUCH = 1 << 0
    SINGLE_TAP = 1 << 1
    DOUBLE_TAP = 1 << 2
    LONG_PRESS = 1 << 3


class GestureController:
    """Read temple ring events and dispatch HA service calls.

    Connects to the Rust IMU daemon's Unix socket and processes
    ButtonEvent JSON frames.
    """

    def __init__(
        self,
        config: "AppConfig",
        ha_client: "HaClient",
        hud: "Hud",
    ) -> None:
        self._cfg = config
        self._ha = ha_client
        self._hud = hud
        self._pending_confirm: Optional[str] = None  # gesture name awaiting confirmation
        self._confirm_deadline: float = 0.0

    async def run(self) -> None:
        """Connect to IMU daemon socket and process button events forever."""
        sock_path = self._cfg.imu_socket
        log.info("Gesture controller connecting to IMU socket: %s", sock_path)

        while True:
            try:
                await self._socket_loop(sock_path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("IMU socket error (%s) — retrying in 2 s", exc)
                await asyncio.sleep(2)

    async def _socket_loop(self, path: str) -> None:
        """Open Unix socket and iterate over newline-delimited JSON frames."""
        reader, _ = await asyncio.open_unix_connection(path)
        log.info("Gesture controller connected to IMU daemon.")

        async for line in reader:
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                continue

            if frame.get("type") == "button":
                await self._handle_button(frame)

    # ── Button event handling ─────────────────────────────────────────────────

    async def _handle_button(self, frame: dict) -> None:
        """Decode a ButtonEvent JSON frame and dispatch the appropriate gesture."""
        state: int = frame.get("state", 0)

        if state & ButtonBits.DOUBLE_TAP:
            await self._dispatch("double_tap")
        elif state & ButtonBits.LONG_PRESS:
            await self._dispatch("long_press")
        elif state & ButtonBits.SINGLE_TAP:
            await self._dispatch("tap")
        # TOUCH alone (no tap) → ignored (finger resting, not a gesture).

    async def _dispatch(self, gesture_name: str) -> None:
        """Map a gesture to a HA service call, honouring two-step confirmation."""
        gcfg = self._cfg.gestures
        service_str: str = getattr(gcfg, gesture_name, "")
        if not service_str:
            log.debug("No action mapped for gesture: %s", gesture_name)
            return

        needs_confirm = gesture_name in gcfg.confirm_required

        if needs_confirm:
            now = time.monotonic()
            if self._pending_confirm == gesture_name and now < self._confirm_deadline:
                # Second trigger — execute.
                self._pending_confirm = None
                await self._hud.clear_overlay()
                await self._fire_service(service_str)
            else:
                # First trigger — ask for confirmation.
                self._pending_confirm = gesture_name
                self._confirm_deadline = now + CONFIRM_WINDOW_S
                await self._hud.show_overlay(
                    f"⚠ Confirm: {gesture_name.replace('_', ' ')} → {service_str} (repeat within {CONFIRM_WINDOW_S:.0f}s)",
                    colour=(255, 220, 0),
                )
                # Auto-cancel confirmation after the window expires.
                asyncio.get_event_loop().call_later(
                    CONFIRM_WINDOW_S, asyncio.create_task, self._cancel_confirm(gesture_name)
                )
        else:
            await self._fire_service(service_str)

    async def _cancel_confirm(self, gesture_name: str) -> None:
        if self._pending_confirm == gesture_name:
            self._pending_confirm = None
            await self._hud.clear_overlay()
            log.debug("Confirmation window expired for gesture: %s", gesture_name)

    async def _fire_service(self, service_str: str) -> None:
        """Parse 'domain.service [entity_id]' and call HA."""
        parts = service_str.strip().split()
        if not parts:
            return
        domain_service = parts[0]
        if "." not in domain_service:
            log.warning("Invalid service format (expected 'domain.service'): %s", service_str)
            return
        domain, service = domain_service.split(".", 1)
        service_data: Optional[dict] = None
        if len(parts) >= 2:
            service_data = {"entity_id": parts[1]}

        log.info("Gesture → %s.%s %s", domain, service, service_data or "")
        await self._ha.call_service(domain, service, service_data)
