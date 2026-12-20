//! `ginno-tray-panel-helper` — a Rune-rendered tray panel driven over stdin or a
//! local Unix socket.
//!
//! ```sh
//! cargo run --manifest-path crates/tray-panel-helper/Cargo.toml --            # stdin commands
//! cargo run -- ... --                                                            # macOS: no Dock icon
//! cargo run -- ... --socket ~/.ginno/run/tray-panel.sock                       # also listen on a socket
//! cargo run -- ... -- --snap target/panel.png --window panel                   # headless still
//! cargo run -- ... -- --tree --window panel                                     # headless element tree
//! cargo run -- ... -- --script crates/tray-panel-helper/scripts/press.json --window panel
//! ```
//!
//! Headless runs never open a native window and skip the socket/stdin readers.

#![forbid(unsafe_code)]

use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::sync::Arc;

use ginno_tray_panel_helper::panel::{self, Panel};
use ginno_tray_panel_helper::protocol::{self, Command};
use rune::{App, OverlaySpec};

const HEADLESS_FLAGS: &[&str] = &[
    "--snap",
    "--tree",
    "--script",
    "--list-scenes",
    "--list-windows",
    "--trace",
    "--strip",
    "--video",
    "--html",
    "--desktop",
    "--tree-at",
    "--window",
];

fn is_headless() -> bool {
    let args: Vec<String> = std::env::args().skip(1).collect();
    args.iter().any(|a| HEADLESS_FLAGS.contains(&a.as_str()))
}

fn socket_path() -> Option<PathBuf> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if a == "--socket" {
            return it.next().map(PathBuf::from);
        }
        if let Some(rest) = a.strip_prefix("--socket=") {
            return Some(PathBuf::from(rest));
        }
    }
    None
}

fn main() {
    let headless = is_headless();
    let scene = std::env::var("GINNO_TRAY_PANEL_SCENE").unwrap_or_default();
    let initial = if scene.is_empty() {
        Panel::default()
    } else {
        Panel::scene(&scene).unwrap_or_else(|| {
            eprintln!(
                "helper: unknown GINNO_TRAY_PANEL_SCENE {scene:?} (idle | running | light | tasks)"
            );
            std::process::exit(2);
        })
    };
    let mut app = App::new(rune::AppSpec::new(
        "Ginno tray panel",
        panel::SIZE,
        Panel::default,
        panel::view,
    ))
    .keep_running();

    if !headless {
        // Tray panel: no Dock icon, and the host owns the main window.
        app = app.windowless().accessory();
    }

    let overlay = app.overlay(
        OverlaySpec::new("panel", panel::SIZE, panel::view)
            .margin(16.0)
            .align(rune::Align::End)
            .inset(12.0)
            .interactive(true),
        initial,
    );
    if !headless {
        spawn_readers(overlay.clone());
    }
    app.run();
}

/// Both readers feed the same command sink: stdin (line-delimited JSON) and an
/// optional Unix socket (one JSON line per connection, reply `ok`/`err`).
fn spawn_readers(overlay: rune::OverlayHandle<Panel>) {
    let sink = Arc::new(move |line: String| -> Result<(), String> {
        match protocol::parse_line(&line) {
            Ok(Command::Open) => overlay.show(),
            Ok(Command::Close) => overlay.hide(),
            Ok(Command::Theme(t)) => overlay.update(move |p, _| p.theme = t),
            Ok(Command::Data(d)) => overlay.update(move |p, _| p.data = d),
            Err(e) => return Err(format!("{e:?}")),
        }
        Ok(())
    });
    let stdin_sink = sink.clone();
    std::thread::spawn(move || {
        for line in std::io::stdin().lock().lines() {
            let Ok(line) = line else { break };
            if let Err(e) = stdin_sink(line) {
                eprintln!("helper: {e}");
            }
        }
    });
    if let Some(path) = socket_path() {
        let sink = sink.clone();
        std::thread::spawn(move || serve_socket(&path, sink));
    }
}

fn serve_socket(
    path: &std::path::Path,
    sink: Arc<dyn Fn(String) -> Result<(), String> + Send + Sync>,
) {
    let _ = std::fs::remove_file(path);
    let listener = match UnixListener::bind(path) {
        Ok(l) => l,
        Err(e) => return eprintln!("helper: socket bind {}: {e}", path.display()),
    };
    eprintln!("helper: listening on {}", path.display());
    for stream in listener.incoming() {
        let Ok(stream) = stream else { break };
        let sink = sink.clone();
        std::thread::spawn(move || {
            let _ = handle_conn(stream, sink.as_ref());
        });
    }
}

fn handle_conn(
    stream: UnixStream,
    sink: &dyn Fn(String) -> Result<(), String>,
) -> std::io::Result<()> {
    let mut reader = BufReader::new(stream.try_clone()?);
    let mut line = String::new();
    if reader.read_line(&mut line)? == 0 {
        return Ok(());
    }
    let reply = sink(line)
        .map(|_| "ok".to_owned())
        .unwrap_or_else(|e| format!("err {e}"));
    let mut w = stream;
    writeln!(w, "{reply}")
}
