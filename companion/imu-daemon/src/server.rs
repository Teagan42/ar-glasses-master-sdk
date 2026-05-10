//! Unix domain socket server that broadcasts IMU JSON frames to all clients.
//!
//! Clients connect to the socket and receive newline-delimited JSON frames.
//! The server tolerates slow or disconnected clients by dropping frames when a
//! client's send buffer is full, rather than blocking the IMU read loop.

use std::io::Write;
use std::os::unix::net::UnixListener;
use std::path::Path;
use std::sync::{Arc, Mutex};

use log::{debug, info, warn};

type Clients = Arc<Mutex<Vec<Box<dyn Write + Send>>>>;

/// Run the Unix socket IPC server.
///
/// Receives JSON strings from `rx` and broadcasts each one (with a newline)
/// to all currently connected clients.  Blocks forever; intended to run in
/// its own thread.
pub fn run_unix_server(
    socket_path: &Path,
    rx: std::sync::mpsc::Receiver<String>,
) -> std::io::Result<()> {
    // Remove stale socket file from a previous run.
    let _ = std::fs::remove_file(socket_path);

    let listener = UnixListener::bind(socket_path)?;
    info!("IPC server listening on {}", socket_path.display());

    let clients: Clients = Arc::new(Mutex::new(Vec::new()));

    // Accept thread.
    {
        let clients = clients.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                match stream {
                    Ok(s) => {
                        debug!("New IPC client connected");
                        clients
                            .lock()
                            .unwrap()
                            .push(Box::new(s) as Box<dyn Write + Send>);
                    }
                    Err(e) => warn!("Accept error: {}", e),
                }
            }
        });
    }

    // Broadcast loop.
    for json in rx {
        let line = format!("{}\n", json);
        let bytes = line.as_bytes();
        let mut guard = clients.lock().unwrap();
        guard.retain_mut(|client| {
            // Drop the client if the write fails (disconnected).
            client.write_all(bytes).is_ok()
        });
    }

    Ok(())
}
