//! USB HID device access for Rokid Air/Max glasses.
//!
//! Protocol reverse-engineered from:
//!   - XRLinuxDriver/devices/rokid.c  (VID, PID list, HID interface)
//!   - headset-utils/src/rokid.rs     (packet layout, packet_type decoding)
//!   - docs/deep-reads/06-imu-sensors.md  (full field offsets, scaling)
//!
//! ## Packet layout (64-byte HID report, endpoint 0x82)
//!
//! ```text
//! Offset  Size  Field
//!  0       1    Report ID (always 0x01 on the interrupt endpoint)
//!  1       1    Packet type  (0x11 = 17 = combined IMU, 0x02 = button)
//!  2       2    Sequence counter (little-endian uint16)
//!  4       4    Timestamp µs (little-endian uint32)
//!  8      12    Accelerometer  [x,y,z] int32 × (1/1000 m/s²)
//! 20      12    Gyroscope      [x,y,z] int32 × (1/1000 rad/s)
//! 32      16    Quaternion     [w,x,y,z] int32 × (1/1000000) — EUS frame
//! 48       2    Temperature    int16 × 0.01 °C
//! 50       1    Button state   bitmask
//! 51      13    Reserved
//! ```
//!
//! Coordinate frame: East-Up-South (EUS). Must be converted to NWU before use.

use std::time::Instant;

use hidapi::{HidApi, HidDevice, HidError};
use serde::{Deserialize, Serialize};

use crate::quaternion::{Quaternion, Vec3};

// ─── Rokid USB identifiers ────────────────────────────────────────────────────

/// USB Vendor ID shared by all Rokid glasses (from XRLinuxDriver rokid.h).
pub const ROKID_VID: u16 = 0x04D2;

/// Known product IDs. The list covers Air and Max variants.
/// Source: XRLinuxDriver vid-pid table + headset-utils Cargo features.
const ROKID_PIDS: &[(u16, &str)] = &[
    (0x162B, "Rokid Air (early)"),
    (0x162F, "Rokid Air / Max"),
    (0x1630, "Rokid Max Pro"),
    (0x2180, "Rokid Station 2 glasses"),
];

// ─── HID packet constants ─────────────────────────────────────────────────────

const PACKET_TYPE_IMU: u8 = 0x11; // combined accelerometer + gyroscope + quaternion
const PACKET_TYPE_BUTTON: u8 = 0x02; // temple ring button / touch event
const HID_REPORT_SIZE: usize = 64;
const HID_READ_TIMEOUT_MS: i32 = 100;

// Scaling factors derived from headset-utils rokid.rs integer fields.
const ACC_SCALE: f32 = 1.0 / 1_000.0; // → m/s²
const GYRO_SCALE: f32 = 1.0 / 1_000.0; // → rad/s
const QUAT_SCALE: f32 = 1.0 / 1_000_000.0; // → unit quaternion component

// ─── Public types ─────────────────────────────────────────────────────────────

/// A decoded IMU sample, fully converted to NWU coordinates.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ImuSample {
    /// Monotonic timestamp of the sample from the device (µs).
    pub timestamp_us: u32,
    /// Accelerometer reading in m/s², NWU frame.
    pub accelerometer: Vec3,
    /// Gyroscope reading in rad/s, NWU frame.
    pub gyroscope: Vec3,
    /// Head orientation quaternion in NWU frame with 5° pitch correction.
    pub quaternion: Quaternion,
    /// Board temperature in °C.
    pub temperature_c: f32,
}

/// A button/touch event from the Rokid temple ring.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ButtonEvent {
    pub timestamp_us: u32,
    /// Raw bitmask: bit 0 = touch, bit 1 = single-tap, bit 2 = double-tap,
    ///              bit 3 = long-press, bit 4–7 = reserved.
    pub state: u8,
}

/// Decoded HID packet, one of two variants.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum RokidPacket {
    Imu(ImuSample),
    Button(ButtonEvent),
}

// ─── Device handle ────────────────────────────────────────────────────────────

pub struct RokidHid {
    device: HidDevice,
    vid: u16,
    pid: u16,
    model: &'static str,
    buf: [u8; HID_REPORT_SIZE],
    /// Track wall-clock time at first packet to derive absolute timestamps.
    _epoch: Instant,
}

impl RokidHid {
    /// Open the first Rokid glasses found on the system.
    ///
    /// Iterates through [`ROKID_PIDS`] and returns the first device that
    /// can be opened. Requires the udev rule granting `MODE="0666"` or
    /// that the caller runs with appropriate privileges.
    pub fn open() -> Result<Self, HidError> {
        let api = HidApi::new()?;
        for &(pid, model) in ROKID_PIDS {
            if let Ok(device) = api.open(ROKID_VID, pid) {
                return Ok(Self {
                    device,
                    vid: ROKID_VID,
                    pid,
                    model,
                    buf: [0u8; HID_REPORT_SIZE],
                    _epoch: Instant::now(),
                });
            }
        }
        Err(HidError::HidApiError {
            message: format!(
                "No Rokid device found (VID={:#06x}). Check USB connection and udev rule.",
                ROKID_VID
            ),
        })
    }

    pub fn vendor_id(&self) -> u16 {
        self.vid
    }
    pub fn product_id(&self) -> u16 {
        self.pid
    }
    pub fn model_name(&self) -> &'static str {
        self.model
    }

    /// Blocking read of one HID report with a 100 ms timeout.
    ///
    /// Returns:
    /// - `Ok(Some(packet))` — a decoded packet is ready
    /// - `Ok(None)` — timeout or unsupported packet type (caller should loop)
    /// - `Err(_)` — USB error; caller should attempt reconnection
    pub fn read_packet(&mut self) -> Result<Option<RokidPacket>, HidError> {
        let n = self
            .device
            .read_timeout(&mut self.buf, HID_READ_TIMEOUT_MS)?;

        if n == 0 {
            return Ok(None); // timeout
        }
        if n < 4 {
            return Ok(None); // too short to be a valid packet
        }

        // Byte 1 is the packet type (byte 0 is the report ID on Linux hidraw).
        let packet_type = self.buf[1];

        match packet_type {
            PACKET_TYPE_IMU => Ok(Some(RokidPacket::Imu(self.decode_imu(n)))),
            PACKET_TYPE_BUTTON => Ok(Some(RokidPacket::Button(self.decode_button()))),
            _ => Ok(None),
        }
    }

    // ── Packet decoders ───────────────────────────────────────────────────────

    fn decode_imu(&self, _n: usize) -> ImuSample {
        let buf = &self.buf;

        let timestamp_us = read_u32_le(buf, 4);

        // Accelerometer: 3 × int32 at offset 8
        let acc_raw = Vec3 {
            x: read_i32_le(buf, 8) as f32 * ACC_SCALE,
            y: read_i32_le(buf, 12) as f32 * ACC_SCALE,
            z: read_i32_le(buf, 16) as f32 * ACC_SCALE,
        };

        // Gyroscope: 3 × int32 at offset 20
        let gyro_raw = Vec3 {
            x: read_i32_le(buf, 20) as f32 * GYRO_SCALE,
            y: read_i32_le(buf, 24) as f32 * GYRO_SCALE,
            z: read_i32_le(buf, 28) as f32 * GYRO_SCALE,
        };

        // Quaternion (EUS frame): 4 × int32 at offset 32
        let q_eus = Quaternion {
            w: read_i32_le(buf, 32) as f32 * QUAT_SCALE,
            x: read_i32_le(buf, 36) as f32 * QUAT_SCALE,
            y: read_i32_le(buf, 40) as f32 * QUAT_SCALE,
            z: read_i32_le(buf, 44) as f32 * QUAT_SCALE,
        };

        let temperature_c = read_i16_le(buf, 48) as f32 * 0.01;

        // Convert EUS → NWU and apply 5° pitch correction.
        // Source: XRLinuxDriver rokid.c and docs/deep-reads/13-drivers-tools.md.
        let q_nwu = crate::quaternion::eus_to_nwu(q_eus);
        let q_corrected = crate::quaternion::apply_pitch_offset_deg(q_nwu, 5.0);

        // Rotate sensor vectors into NWU frame as well.
        // EUS→NWU permutation: x_nwu = -z_eus, y_nwu = -x_eus, z_nwu = y_eus
        let acc = Vec3 {
            x: -acc_raw.z,
            y: -acc_raw.x,
            z: acc_raw.y,
        };
        let gyro = Vec3 {
            x: -gyro_raw.z,
            y: -gyro_raw.x,
            z: gyro_raw.y,
        };

        ImuSample {
            timestamp_us,
            accelerometer: acc,
            gyroscope: gyro,
            quaternion: q_corrected,
            temperature_c,
        }
    }

    fn decode_button(&self) -> ButtonEvent {
        let buf = &self.buf;
        ButtonEvent {
            timestamp_us: read_u32_le(buf, 4),
            state: buf[50],
        }
    }
}

// ─── Little-endian helpers ────────────────────────────────────────────────────

#[inline]
fn read_i32_le(buf: &[u8], offset: usize) -> i32 {
    i32::from_le_bytes(buf[offset..offset + 4].try_into().unwrap())
}

#[inline]
fn read_u32_le(buf: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(buf[offset..offset + 4].try_into().unwrap())
}

#[inline]
fn read_i16_le(buf: &[u8], offset: usize) -> i16 {
    i16::from_le_bytes(buf[offset..offset + 2].try_into().unwrap())
}

// ─── Tests ────────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::quaternion::{Quaternion, Vec3};

    /// Build a fake 64-byte HID report with known values and verify decoding.
    #[test]
    fn test_decode_imu_identity_quaternion() {
        // Construct a minimal packet: packet_type=0x11, identity quaternion.
        let mut buf = [0u8; HID_REPORT_SIZE];
        buf[1] = PACKET_TYPE_IMU;
        // timestamp = 1_000_000 µs
        buf[4..8].copy_from_slice(&1_000_000u32.to_le_bytes());
        // Accelerometer = (0, 0, 9.81 m/s²) in EUS → stored as (0, 0, 9810)
        buf[16..20].copy_from_slice(&9810i32.to_le_bytes()); // z_eus
        // Quaternion = identity (w=1, x=0, y=0, z=0) scaled by 1_000_000
        buf[32..36].copy_from_slice(&1_000_000i32.to_le_bytes()); // w
        // temperature = 2500 × 0.01 = 25.00 °C
        buf[48..50].copy_from_slice(&2500i16.to_le_bytes());

        // Manually invoke decode through a fake struct.
        let device = FakeDecoder { buf };
        let sample = device.decode_imu_pub();

        assert!((sample.temperature_c - 25.0).abs() < 0.01);
        assert_eq!(sample.timestamp_us, 1_000_000);
        let len = (sample.quaternion.w * sample.quaternion.w
            + sample.quaternion.x * sample.quaternion.x
            + sample.quaternion.y * sample.quaternion.y
            + sample.quaternion.z * sample.quaternion.z)
            .sqrt();
        // The EUS→NWU conversion always produces a unit quaternion.
        assert!((len - 1.0).abs() < 0.01, "not unit length: {}", len);
    }

    struct FakeDecoder {
        buf: [u8; HID_REPORT_SIZE],
    }
    impl FakeDecoder {
        fn decode_imu_pub(&self) -> ImuSample {
            // Replicate the logic without requiring a real HID device.
            let buf = &self.buf;
            let timestamp_us = read_u32_le(buf, 4);
            let acc_raw = Vec3 {
                x: read_i32_le(buf, 8) as f32 * ACC_SCALE,
                y: read_i32_le(buf, 12) as f32 * ACC_SCALE,
                z: read_i32_le(buf, 16) as f32 * ACC_SCALE,
            };
            let gyro_raw = Vec3 {
                x: read_i32_le(buf, 20) as f32 * GYRO_SCALE,
                y: read_i32_le(buf, 24) as f32 * GYRO_SCALE,
                z: read_i32_le(buf, 28) as f32 * GYRO_SCALE,
            };
            let q_eus = Quaternion {
                w: read_i32_le(buf, 32) as f32 * QUAT_SCALE,
                x: read_i32_le(buf, 36) as f32 * QUAT_SCALE,
                y: read_i32_le(buf, 40) as f32 * QUAT_SCALE,
                z: read_i32_le(buf, 44) as f32 * QUAT_SCALE,
            };
            let temperature_c = read_i16_le(buf, 48) as f32 * 0.01;
            let q_nwu = crate::quaternion::eus_to_nwu(q_eus);
            let q_corrected = crate::quaternion::apply_pitch_offset_deg(q_nwu, 5.0);
            let acc = Vec3 {
                x: -acc_raw.z,
                y: -acc_raw.x,
                z: acc_raw.y,
            };
            let gyro = Vec3 {
                x: -gyro_raw.z,
                y: -gyro_raw.x,
                z: gyro_raw.y,
            };
            ImuSample {
                timestamp_us,
                accelerometer: acc,
                gyroscope: gyro,
                quaternion: q_corrected,
                temperature_c,
            }
        }
    }
}
