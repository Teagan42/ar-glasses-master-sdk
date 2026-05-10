"""
rokid-ha-companion — bare-metal Rokid Air/Max ↔ Home Assistant companion.

Package layout
--------------
config.py        Configuration loading + keyring token storage
ha_client.py     M3: Home Assistant WebSocket session (state stream + service calls)
hud.py           M2: HUD compositor (pygame framebuffer on Rokid display)
audio.py         M4: Voice pipeline (ALSA mic, wake-word, HA Assist, TTS)
gestures.py      M5: Gesture controller (HID temple ring → HA actions)
security.py      M6: Security helpers (TLS, keyring, input sanitisation)
__main__.py      Entry point: wires all components together
"""
