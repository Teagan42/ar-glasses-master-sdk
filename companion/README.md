# Rokid Air/Max ↔ Home Assistant — Bare-Metal Companion

A fully bare-metal companion that connects **Rokid Air/Max glasses** to
**Home Assistant** using only standard USB interfaces — no Rokid SDK, no
CXR-M, no BLE→Wi-Fi P2P, no cloud services.

```
Rokid Air/Max (USB-C)
  ├── HID endpoint 0x82 ──→ rokid-imu  (Rust daemon)  ──→ Unix socket
  ├── USB Display ────────→ hud.py     (pygame / framebuffer)
  └── USB Audio ──────────→ audio.py   (PyAudio / ALSA)
                                   │
                          ha_companion (Python)
                                   │
                          Home Assistant  (WebSocket API)
                            ├── Assist pipeline (STT → intent → TTS)
                            ├── state_changed events
                            └── Service calls
```

---

## Repository layout

```
companion/
├── imu-daemon/              # M1 — Rust USB HID IMU daemon
│   ├── Cargo.toml
│   └── src/
│       ├── main.rs          # Entry point, reconnect loop
│       ├── hid.rs           # USB HID decode (VID=0x04D2, packet_type=0x11/0x02)
│       ├── quaternion.rs    # EUS→NWU conversion, 5° pitch correction
│       └── server.rs        # Unix socket broadcast server
│
├── ha_companion/            # Python companion package
│   ├── __main__.py          # Entry point — asyncio task orchestration
│   ├── config.py            # TOML config + OS keyring token storage
│   ├── ha_client.py         # M3 — HA WebSocket session + exponential backoff
│   ├── hud.py               # M2 — pygame HUD compositor
│   ├── audio.py             # M4 — wake-word + HA Assist voice pipeline
│   ├── gestures.py          # M5 — temple ring gesture → HA service calls
│   └── security.py          # M6 — TLS context, input sanitisation
│
├── systemd/
│   ├── rokid-imu.service    # systemd unit for IMU daemon
│   └── rokid-ha.service     # systemd unit for companion app
│
├── udev/
│   └── 99-rokid-glasses.rules  # udev: grant hidraw access without root
│
├── config.example.toml      # Annotated example config
└── pyproject.toml           # Python package metadata
```

---

## What is NOT included (by design)

| Excluded component | Reason |
|--------------------|--------|
| Rokid CXR-M SDK (`com.rokid.cxr.client`) | Proprietary, requires Rokid credentials |
| `RokidGlassesClient` / `RokidDisplayController` | Replaced by standard HDMI framebuffer |
| BLE → Wi-Fi P2P transport | Not needed over USB-C |
| `CxrApi.sendGlobalTtsContent()` | Replaced by HA Assist TTS |
| Rokid cloud / authorization | No cloud dependency at all |

---

## M1 — IMU Daemon (Rust)

**No Rokid SDK.** Reads raw USB HID packets via `hidapi` (the same crate
used by [headset-utils](https://github.com/nickel-org/headset-utils)):

- **VID** `0x04D2`, **PIDs** `0x162B / 0x162F / 0x1630 / 0x2180`
- **Endpoint** `0x82` interrupt IN
- **Packet type** `0x11` (17) = combined IMU (accelerometer + gyroscope + quaternion)
- **Packet type** `0x02` = button/touch event from temple ring
- **Coordinate conversion**: East-Up-South → North-West-Up + 5° pitch correction
  (source: `XRLinuxDriver/devices/rokid.c`, `docs/deep-reads/04-xr-drivers.md`)

Output: newline-delimited JSON on a Unix socket at `/run/rokid-imu/imu.sock`.

### Build

```bash
cd companion/imu-daemon
cargo build --release
sudo cp target/release/rokid-imu /usr/local/bin/
```

### Run standalone

```bash
rokid-imu --socket /run/rokid-imu/imu.sock
```

---

## M2 — HUD Compositor (Python / pygame)

The glasses appear as a standard **HDMI monitor** (1920×1080).  There is no
Rokid display API needed.  `hud.py` opens a pygame fullscreen window on that
display and renders entity state cards.

Design rules applied (from RayNeo waveguide docs, applicable to Rokid's
birdbath optic at 45° FoV):

- Background: pure black `(0,0,0)`
- Foreground: bright green `(0,255,128)` / cyan `(0,220,255)`
- Safety margin: **24 px** on all edges
- Minimum line weight: **2 px**
- Font size: 28 px body, 36 px headings

---

## M3 — Home Assistant WebSocket Bridge (Python)

`ha_client.py` connects to the HA WebSocket API:

```
ws://homeassistant.local:8123/api/websocket
```

- Authenticates with a long-lived access token (stored in OS keyring — **never in config files**)
- Subscribes to `state_changed` events
- Pushes entity state diffs to the HUD
- Buffers up to 64 pending service calls while disconnected
- Reconnects with exponential backoff (1 s → 60 s)

---

## M4 — Voice Pipeline (Python / PyAudio + openwakeword)

`audio.py` implements a full STT→intent→TTS roundtrip with **no Rokid ASR**:

1. Capture mic audio via **ALSA/PyAudio** from the Rokid USB Audio Class device
2. Run **openwakeword** locally (`.tflite` model) for on-device wake detection
3. On wake: open HA Assist pipeline WebSocket run (`assist_pipeline/run`)
4. Stream 16 kHz PCM chunks to HA until STT end
5. Receive intent response; display on HUD
6. Download TTS audio URL; play via ALSA

---

## M5 — Gesture Controls (Python)

`gestures.py` reads `ButtonEvent` frames from the IMU daemon Unix socket.

Temple ring button bitmask (from `imu-daemon/src/hid.rs`):

| Bit | Gesture |
|-----|---------|
| 0 | Touch (finger present) |
| 1 | Single tap |
| 2 | Double tap |
| 3 | Long press |

Gesture → HA service mapping is configured in `config.toml`.  Actions listed
in `confirm_required` require the gesture to be repeated within 3 seconds
(two-step confirmation for destructive actions like lock/disarm).

---

## M6 — Security & Hardening

| Measure | Implementation |
|---------|---------------|
| Token storage | OS keyring (`keyring` library — never in config files) |
| TLS | `ssl.create_default_context()` with full cert validation |
| Custom CA | `ha.ssl_ca_file` in config for self-signed HA certs |
| Input sanitisation | `security.py` validates entity IDs, service names, hostnames |
| Process isolation | systemd `NoNewPrivileges`, `PrivateTmp`, `RestrictAddressFamilies` |
| HID access | udev group `rokid` (mode 0660) — not root, not world-readable |
| Network | Only outbound to configured HA host; no other external traffic |

---

## Installation

### 1. udev rule (HID access without root)

```bash
sudo cp companion/udev/99-rokid-glasses.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger

sudo groupadd -r rokid
sudo usermod -aG rokid $USER   # log out and back in
```

### 2. Build and install the IMU daemon

```bash
cd companion/imu-daemon
cargo build --release
sudo install -m 755 target/release/rokid-imu /usr/local/bin/
```

### 3. Install the Python companion

```bash
cd companion
pip install .          # or: pip install -e . for development
```

### 4. Configure

```bash
sudo mkdir -p /etc/rokid-ha
sudo cp companion/config.example.toml /etc/rokid-ha/config.toml
$EDITOR /etc/rokid-ha/config.toml

# Store your HA long-lived access token in the OS keyring:
rokid-ha --set-token eyJ0eXAiOiJKV1QiLCJhbGci...
```

Generate a token in HA under **Profile → Long-Lived Access Tokens**.

### 5. Install systemd services

```bash
sudo cp companion/systemd/rokid-imu.service /etc/systemd/system/
sudo cp companion/systemd/rokid-ha.service  /etc/systemd/system/

# Create service users
sudo useradd -r -G rokid -s /sbin/nologin rokid-imu
sudo useradd -r -G rokid,audio,video -s /sbin/nologin rokid-ha

sudo systemctl daemon-reload
sudo systemctl enable --now rokid-imu
sudo systemctl enable --now rokid-ha
```

### 6. Verify

```bash
systemctl status rokid-imu
systemctl status rokid-ha
journalctl -f -u rokid-imu -u rokid-ha
```

---

## Protocol references

| Source | What it provides |
|--------|-----------------|
| `XRLinuxDriver/devices/rokid.c` | VID/PID list, HID interface, feature reports |
| `headset-utils/src/rokid.rs` | IMU packet layout, packet_type=17, EUS→NWU |
| `docs/deep-reads/04-xr-drivers.md` | 5° pitch correction, coordinate frame details |
| `docs/deep-reads/06-imu-sensors.md` | Full field offsets, scaling factors |
| `docs/reference/vid-pid-registry.md` | All known Rokid PIDs |
| HA WebSocket API docs | `assist_pipeline/run`, `subscribe_events` |
