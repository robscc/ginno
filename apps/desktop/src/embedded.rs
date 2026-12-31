//! macOS browser host. Native callbacks and the private sidecar channel share
//! no page-supplied transport IDs. Every newly spawned runtime gets a new peer.
use crate::sidecar::sidecar_port;
use std::{
    os::unix::io::OwnedFd,
    process::{Command, Stdio},
};

include!("../browser/host.rs");

fn trusted_origin(url: &tauri::Url) -> bool {
    url.scheme() == "http"
        && url.host_str() == Some("127.0.0.1")
        && url.port() == Some(sidecar_port())
        && url.username().is_empty()
        && url.password().is_none()
}
fn can_navigate(url: &tauri::Url) -> bool {
    url.scheme() == "https"
}
fn finish_test(_: &WebviewWindow) -> bool {
    false
}

fn headless() -> bool {
    false
}
fn disconnected(_: AppHandle) {} // The shell's existing watcher restarts the sidecar.

pub(crate) fn connect(handle: AppHandle, cmd: &mut Command) -> std::io::Result<()> {
    let (local, child) = UnixStream::pair()?;
    cmd.stdin(Stdio::from(OwnedFd::from(child)))
        .env("GINNO_EMBEDDED_CHANNEL", "stdin-v1");
    serve_peer(handle, local)
}

pub(crate) fn drain(handle: AppHandle) {
    drain_then(handle, |app, complete| {
        if !complete {
            eprintln!("browser: timed out draining native views");
        }
        app.exit(0);
    });
}
