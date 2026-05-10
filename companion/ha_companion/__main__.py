"""
Entry point for the Rokid HA companion.

Wires together all components and runs them as concurrent asyncio tasks:

    Task 1: HaClient.run()          — WebSocket session + state stream
    Task 2: Hud.run()               — HUD compositor (pygame)
    Task 3: AudioPipeline.run()     — Wake-word + HA Assist voice pipeline
    Task 4: GestureController.run() — Temple ring → HA service calls

Usage:
    python -m ha_companion [--config /path/to/config.toml]
    rokid-ha [--config /path/to/config.toml]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from .config import AppConfig, load_config
from .ha_client import HaClient
from .hud import Hud
from .audio import AudioPipeline
from .gestures import GestureController
from .security import validate_hostname


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )


async def _run(config: AppConfig) -> None:
    """Assemble and run all companion components."""
    # Validate the HA hostname before opening any connections (M6).
    validate_hostname(config.ha.host)

    ha_client = HaClient(config)
    hud = Hud(config)
    audio = AudioPipeline(config, hud)
    gestures = GestureController(config, ha_client, hud)

    # Wire HA state changes → HUD updates.
    ha_client.on_state_change(hud.update_entity)

    log = logging.getLogger(__name__)
    log.info("Starting Rokid HA companion (HA: %s)", config.ha.ws_url)

    tasks = [
        asyncio.create_task(ha_client.run(), name="ha-client"),
        asyncio.create_task(hud.run(), name="hud"),
        asyncio.create_task(audio.run(), name="audio"),
        asyncio.create_task(gestures.run(), name="gestures"),
    ]

    # Handle SIGTERM gracefully.
    loop = asyncio.get_running_loop()

    def _shutdown() -> None:
        log.info("Received shutdown signal — cancelling tasks.")
        for t in tasks:
            t.cancel()

    loop.add_signal_handler(signal.SIGTERM, _shutdown)
    loop.add_signal_handler(signal.SIGINT, _shutdown)

    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.CancelledError:
        pass
    finally:
        log.info("Rokid HA companion stopped.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bare-metal Rokid Air/Max ↔ Home Assistant companion."
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        type=Path,
        default=None,
        help="Path to TOML config file (default: searches /etc/rokid-ha/ and ~/.config/rokid-ha/).",
    )
    parser.add_argument(
        "--set-token",
        metavar="TOKEN",
        default=None,
        help="Store a HA long-lived access token in the OS keyring and exit.",
    )
    args = parser.parse_args()

    if args.set_token:
        from .config import set_ha_token

        set_ha_token(args.set_token)
        print("HA token stored securely in OS keyring.")
        sys.exit(0)

    config = load_config(args.config)
    _setup_logging(config.log_level)

    try:
        asyncio.run(_run(config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
