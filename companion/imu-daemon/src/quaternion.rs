//! Quaternion math: East-Up-South → North-West-Up conversion.
//!
//! Source: XRLinuxDriver rokid.c and docs/deep-reads/13-drivers-tools.md
//!
//! The Rokid glasses IMU reports orientation in EUS (East-Up-South) frame.
//! AR applications expect NWU (North-West-Up):
//!
//!   x_nwu = -x_eus  (East → West)
//!   y_nwu =  y_eus  (Up   → Up)   … wait, see note below
//!   z_nwu = -z_eus  (South → North)
//!
//! The XRLinuxDriver applies a fixed "adjustment quaternion" that simultaneously
//! corrects the axis permutation and a hardware misalignment.  The net transform
//! for the *quaternion* (not the vector) is:
//!
//!   q_nwu = q_adj ⊗ q_eus
//!
//! where q_adj = Quat::from_axis_angle(Y_AXIS, 180°) = (0, 0, 1, 0)  (w,x,y,z)
//! which flips the X and Z components while leaving Y intact.
//!
//! Additionally, a 5° pitch correction is applied because the glasses sit on the
//! face at a slight downward angle (from docs/deep-reads/04-xr-drivers.md §Rokid).

use serde::{Deserialize, Serialize};

/// 3-component floating point vector.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Vec3 {
    pub x: f32,
    pub y: f32,
    pub z: f32,
}

/// Hamilton quaternion (w, x, y, z) representing a rotation.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Quaternion {
    pub w: f32,
    pub x: f32,
    pub y: f32,
    pub z: f32,
}

impl Quaternion {
    /// Hamilton product: `self ⊗ rhs`.
    #[inline]
    pub fn mul(self, rhs: Quaternion) -> Quaternion {
        Quaternion {
            w: self.w * rhs.w - self.x * rhs.x - self.y * rhs.y - self.z * rhs.z,
            x: self.w * rhs.x + self.x * rhs.w + self.y * rhs.z - self.z * rhs.y,
            y: self.w * rhs.y - self.x * rhs.z + self.y * rhs.w + self.z * rhs.x,
            z: self.w * rhs.z + self.x * rhs.y - self.y * rhs.x + self.z * rhs.w,
        }
    }

    /// Normalise to unit length.
    #[inline]
    pub fn normalise(self) -> Quaternion {
        let len = (self.w * self.w + self.x * self.x + self.y * self.y + self.z * self.z).sqrt();
        if len < f32::EPSILON {
            return Quaternion {
                w: 1.0,
                x: 0.0,
                y: 0.0,
                z: 0.0,
            };
        }
        Quaternion {
            w: self.w / len,
            x: self.x / len,
            y: self.y / len,
            z: self.z / len,
        }
    }

    /// Build a rotation quaternion from an axis (unit vector) and angle in radians.
    pub fn from_axis_angle(ax: f32, ay: f32, az: f32, angle_rad: f32) -> Quaternion {
        let half = angle_rad * 0.5;
        let s = half.sin();
        Quaternion {
            w: half.cos(),
            x: ax * s,
            y: ay * s,
            z: az * s,
        }
    }

    /// Convert to Euler angles (roll, pitch, yaw) in degrees — NWU convention.
    #[allow(dead_code)] // exposed for debugging / logging by callers
    pub fn to_euler_degrees(self) -> (f32, f32, f32) {
        let sinr_cosp = 2.0 * (self.w * self.x + self.y * self.z);
        let cosr_cosp = 1.0 - 2.0 * (self.x * self.x + self.y * self.y);
        let roll = sinr_cosp.atan2(cosr_cosp).to_degrees();

        let sinp = 2.0 * (self.w * self.y - self.z * self.x);
        let pitch = if sinp.abs() >= 1.0 {
            sinp.signum() * 90.0
        } else {
            sinp.asin().to_degrees()
        };

        let siny_cosp = 2.0 * (self.w * self.z + self.x * self.y);
        let cosy_cosp = 1.0 - 2.0 * (self.y * self.y + self.z * self.z);
        let yaw = siny_cosp.atan2(cosy_cosp).to_degrees();

        (roll, pitch, yaw)
    }
}

/// Convert a quaternion expressed in East-Up-South (EUS) frame to NWU frame.
///
/// The adjustment quaternion is a 180° rotation around the Y axis:
///   q_adj = (w=0, x=0, y=1, z=0)
///
/// This maps:  E → -E (west), U → U, S → -S (north).
///
/// Source: XRLinuxDriver rokid.c `rokid_imu_callback` axis correction.
pub fn eus_to_nwu(q: Quaternion) -> Quaternion {
    // q_adj = rotation of 180° around Y-axis
    let q_adj = Quaternion {
        w: 0.0,
        x: 0.0,
        y: 1.0,
        z: 0.0,
    };
    q_adj.mul(q).normalise()
}

/// Apply a fixed pitch offset (in degrees) around the Y-axis (left/right axis in NWU).
///
/// The Rokid glasses sit on the face with a slight downward tilt that the
/// hardware IMU does not compensate for.  XRLinuxDriver applies 5° to make the
/// reported "level" orientation match the user's perceived horizon.
///
/// In NWU: X=North, Y=West, Z=Up.  A nodding motion (head tilting up/down)
/// rotates around the Y axis → this is the pitch axis.
///
/// Source: docs/deep-reads/04-xr-drivers.md §Rokid "5° pitch offset".
pub fn apply_pitch_offset_deg(q: Quaternion, degrees: f32) -> Quaternion {
    // Rotate around Y-axis (West in NWU = left-right axis = pitch).
    let pitch_correction = Quaternion::from_axis_angle(0.0, 1.0, 0.0, degrees.to_radians());
    pitch_correction.mul(q).normalise()
}

// ─── Tests ────────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identity_normalise() {
        let q = Quaternion {
            w: 1.0,
            x: 0.0,
            y: 0.0,
            z: 0.0,
        };
        let n = q.normalise();
        assert!((n.w - 1.0).abs() < 1e-6);
    }

    #[test]
    fn eus_to_nwu_identity_has_unit_length() {
        let q = Quaternion {
            w: 1.0,
            x: 0.0,
            y: 0.0,
            z: 0.0,
        };
        let nwu = eus_to_nwu(q);
        let len = (nwu.w * nwu.w + nwu.x * nwu.x + nwu.y * nwu.y + nwu.z * nwu.z).sqrt();
        assert!((len - 1.0).abs() < 1e-5, "not unit: len={}", len);
    }

    #[test]
    fn pitch_offset_preserves_unit_length() {
        let q = Quaternion {
            w: 1.0,
            x: 0.0,
            y: 0.0,
            z: 0.0,
        };
        let corrected = apply_pitch_offset_deg(q, 5.0);
        let len = (corrected.w * corrected.w
            + corrected.x * corrected.x
            + corrected.y * corrected.y
            + corrected.z * corrected.z)
            .sqrt();
        assert!((len - 1.0).abs() < 1e-5);
    }

    #[test]
    fn pitch_offset_adds_5_degrees_to_identity() {
        // Starting from the NWU identity (no EUS conversion), applying a 5°
        // pitch correction should yield roll≈0° and pitch≈5°.
        let q = Quaternion {
            w: 1.0,
            x: 0.0,
            y: 0.0,
            z: 0.0,
        };
        let corrected = apply_pitch_offset_deg(q, 5.0);
        let (roll, pitch, _yaw) = corrected.to_euler_degrees();
        assert!(roll.abs() < 1.0, "roll={}", roll);
        assert!((pitch - 5.0).abs() < 1.0, "pitch={}", pitch);
    }
}
