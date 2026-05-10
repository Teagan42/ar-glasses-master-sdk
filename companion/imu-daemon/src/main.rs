//! Bare-metal Rokid Air/Max USB HID IMU daemon.
//!
//! Reads raw IMU packets from the Rokid glasses over USB HID (endpoint 0x82),
//! decodes the quaternion and raw sensor vectors, applies the East-Up-South → NWU
//! coordinate conversion documented by XRLinuxDriver, and publishes the fused pose
//! as JSON frames on a Unix domain socket at `/run/rokid-imu/imu.sock`.
//!
//! No Rokid SDK, CXR-M, BLE, or Wi-Fi P2P involved — pure USB HID.
//!
//! Usage:
//!   rokid-imu [--socket /run/rokid-imu/imu.sock]
//!
//! Protocol sources:
//!   - XRLinuxDriver/devices/rokid.c  (VID/PID, HID feature reports)
//!   - headset-utils/src/rokid.rs     (packet layout, packet_type=17, EUS→NWU)
//!   - docs/deep-reads/06-imu-sensors.md (quaternion fix, 5° pitch offset)

mod hid;
mod quaternion;
mod server;

use std::path::PathBuf;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};

use log::{error, info, warn};

const DEFAULT_SOCKET: &str = "/run/rokid-imu/imu.sock";

fn main() {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();

    let socket_path: PathBuf = std::env::args()
        .skip_while(|a| a != "--socket")
        .nth(1)
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(DEFAULT_SOCKET));

    // Ensure socket directory exists.
    if let Some(parent) = socket_path.parent() {
        if let Err(e) = std::fs::create_dir_all(parent) {
            error!("Cannot create socket directory {}: {}", parent.display(), e);
            std::process::exit(1);
        }
    }

    let running = Arc::new(AtomicBool::new(true));
    {
        let r = running.clone();
        ctrlc::set_handler(move || {
            info!("Caught shutdown signal — stopping IMU daemon");
            r.store(false, Ordering::SeqCst);
        })
        .expect("Error setting Ctrl-C handler");
    }

    // Connect to Rokid glasses over USB HID.
    let mut device = match hid::RokidHid::open() {
        Ok(d) => {
            info!(
                "Connected to Rokid glasses: {} (VID={:#06x} PID={:#06x})",
                d.model_name(),
                d.vendor_id(),
                d.product_id()
            );
            d
        }
        Err(e) => {
            error!("Could not open Rokid HID device: {}", e);
            error!("Check udev rule: SUBSYSTEM==\"hidraw\", ATTRS{{idVendor}}==\"04d2\", MODE=\"0666\"");
            std::process::exit(1);
        }
    };

    // Start Unix socket server in a background thread.
    let (tx, rx) = std::sync::mpsc::channel::<String>();
    let sock = socket_path.clone();
    std::thread::spawn(move || {
        if let Err(e) = server::run_unix_server(&sock, rx) {
            error!("IPC server error: {}", e);
        }
    });

    info!("IMU daemon running — publishing to {}", socket_path.display());

    while running.load(Ordering::SeqCst) {
        match device.read_packet() {
            Ok(Some(sample)) => {
                match serde_json::to_string(&sample) {
                    Ok(json) => {
                        // Best-effort send; no connected clients means the channel
                        // may be empty on the receiver side — that is fine.
                        let _ = tx.send(json);
                    }
                    Err(e) => warn!("JSON serialisation error: {}", e),
                }
            }
            Ok(None) => {
                // Non-IMU packet type; skip.
            }
            Err(e) => {
                error!("HID read error: {} — retrying in 500 ms", e);
                std::thread::sleep(std::time::Duration::from_millis(500));
                // Attempt reconnection.
                match hid::RokidHid::open() {
                    Ok(d) => {
                        info!("Reconnected to Rokid glasses");
                        device = d;
                    }
                    Err(_) => {
                        warn!("Reconnection failed — waiting for device");
                    }
                }
            }
        }
    }

    info!("IMU daemon stopped.");
}
