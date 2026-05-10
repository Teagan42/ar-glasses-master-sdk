"""
Configuration for the Rokid HA companion.

Reads a TOML config file (default: /etc/rokid-ha/config.toml or
~/.config/rokid-ha/config.toml) and exposes typed settings via Pydantic.

The Home Assistant long-lived access token is NEVER stored in the config
file — it is always loaded from the OS keyring (M6 security requirement).
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Optional

import keyring
from pydantic import BaseModel, field_validator, model_validator


# ─── keyring service name ─────────────────────────────────────────────────────

_KEYRING_SERVICE = "rokid-ha-companion"
_KEYRING_TOKEN_KEY = "ha_token"


# ─── Config models ────────────────────────────────────────────────────────────


class HaConfig(BaseModel):
    """Home Assistant connection settings."""

    host: str = "homeassistant.local"
    port: int = 8123
    ssl: bool = False
    ssl_verify: bool = True
    # Path to a custom CA bundle when ssl_verify=True and HA uses a private CA.
    ssl_ca_file: Optional[str] = None

    @field_validator("port")
    @classmethod
    def _port_range(cls, v: int) -> int:
        if not (1 <= v <= 65535):
            raise ValueError("port must be 1–65535")
        return v

    @property
    def ws_url(self) -> str:
        scheme = "wss" if self.ssl else "ws"
        return f"{scheme}://{self.host}:{self.port}/api/websocket"

    @property
    def http_base(self) -> str:
        scheme = "https" if self.ssl else "http"
        return f"{scheme}://{self.host}:{self.port}"


class AudioConfig(BaseModel):
    """Audio pipeline settings."""

    # ALSA device for microphone input (e.g. "hw:CARD=RokidGlasses,DEV=0")
    mic_device: str = "default"
    # ALSA device for speaker output
    speaker_device: str = "default"
    sample_rate: int = 16_000
    channels: int = 1
    chunk_ms: int = 30  # audio chunk size in ms

    # Wake-word model file path (openwakeword .tflite)
    wakeword_model: str = "/usr/share/rokid-ha/hey_jarvis.tflite"
    wakeword_threshold: float = 0.5


class HudConfig(BaseModel):
    """HUD display settings."""

    # Display name as seen in /sys/class/drm (e.g. "HDMI-A-1") or :display_index
    display: str = ":0"
    fullscreen: bool = True
    # Rokid Air/Max resolution (3840×1080 split over two eyes → 1920 per eye).
    width: int = 1920
    height: int = 1080
    # Safety margin in pixels (RayNeo design rules: 16–30 px, applies here too).
    margin_px: int = 24
    font_size: int = 28
    # Entities to watch and display on the HUD (space-separated domain.entity_id).
    watch_entities: list[str] = []


class GestureConfig(BaseModel):
    """Temple ring gesture → HA action mapping."""

    # HA service call for each gesture.  Format: "domain.service entity_id"
    # or "domain.service" for entity-less calls.
    tap: str = ""
    double_tap: str = ""
    long_press: str = ""
    swipe_forward: str = ""
    swipe_backward: str = ""

    # Gestures that require a two-step confirmation (comma-separated gesture names).
    confirm_required: list[str] = ["long_press"]


class AppConfig(BaseModel):
    """Root configuration."""

    ha: HaConfig = HaConfig()
    audio: AudioConfig = AudioConfig()
    hud: HudConfig = HudConfig()
    gestures: GestureConfig = GestureConfig()

    # IMU daemon Unix socket path.
    imu_socket: str = "/run/rokid-imu/imu.sock"

    # Log level: DEBUG, INFO, WARNING, ERROR.
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _check_ssl(self) -> "AppConfig":
        if self.ha.ssl and not self.ha.ssl_verify:
            import warnings

            warnings.warn(
                "HA TLS verification is disabled — man-in-the-middle attacks are possible.",
                stacklevel=2,
            )
        return self


# ─── Loaders ─────────────────────────────────────────────────────────────────


_CONFIG_SEARCH_PATHS = [
    Path("/etc/rokid-ha/config.toml"),
    Path.home() / ".config" / "rokid-ha" / "config.toml",
]


def load_config(path: Optional[Path] = None) -> AppConfig:
    """Load AppConfig from a TOML file.

    If *path* is None the function searches the default locations in order and
    returns defaults if no file is found (useful for first-run).
    """
    if path is None:
        for candidate in _CONFIG_SEARCH_PATHS:
            if candidate.exists():
                path = candidate
                break

    if path is None:
        return AppConfig()

    with open(path, "rb") as fh:
        raw = tomllib.load(fh)

    return AppConfig.model_validate(raw)


# ─── Token keyring helpers ────────────────────────────────────────────────────


def get_ha_token() -> str:
    """Retrieve the HA long-lived access token from the OS keyring.

    Raises RuntimeError if no token has been stored.
    """
    token = keyring.get_password(_KEYRING_SERVICE, _KEYRING_TOKEN_KEY)
    if not token:
        raise RuntimeError(
            "No Home Assistant token found in keyring.\n"
            "Store one with:\n"
            "  python -m ha_companion.config --set-token YOUR_TOKEN"
        )
    return token


def set_ha_token(token: str) -> None:
    """Store a HA long-lived access token securely in the OS keyring."""
    if not token or not token.strip():
        raise ValueError("Token must not be empty.")
    keyring.set_password(_KEYRING_SERVICE, _KEYRING_TOKEN_KEY, token.strip())


def delete_ha_token() -> None:
    """Remove the stored HA token from the keyring."""
    keyring.delete_password(_KEYRING_SERVICE, _KEYRING_TOKEN_KEY)


# ─── CLI helper for token management ─────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    import getpass

    parser = argparse.ArgumentParser(
        description="Manage the Rokid HA companion configuration and keyring token."
    )
    parser.add_argument("--set-token", metavar="TOKEN", help="Store a HA token in the OS keyring.")
    parser.add_argument(
        "--set-token-interactive",
        action="store_true",
        help="Prompt for a HA token without echo.",
    )
    parser.add_argument(
        "--delete-token", action="store_true", help="Remove the stored HA token."
    )
    args = parser.parse_args()

    if args.set_token:
        set_ha_token(args.set_token)
        print("Token stored.")
    elif args.set_token_interactive:
        tok = getpass.getpass("Enter HA long-lived access token: ")
        set_ha_token(tok)
        print("Token stored.")
    elif args.delete_token:
        delete_ha_token()
        print("Token deleted.")
    else:
        parser.print_help()
