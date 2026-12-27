//! Helper process + Unix-socket lifecycle, free of Tauri types so the
//! lifecycle is unit-tested with a stand-in child (`/bin/sh`) and a fake
//! socket server instead of Rune.
//!
//! Ownership: the shell spawns the helper on the first tray click and keeps
//! it for the rest of the session (`--socket <path>`); every command is one
//! connection, one JSON line, one `ok` / `err …` reply. The helper never
//! exits on its own — `stop` kills it when the app quits. Button presses come
//! back on the helper's stderr and are handed to `Hooks::action` from a
//! reader thread.
//!
//! Two processes, two event loops: Rune's AppKit loop lives inside the
//! helper, tao's in the shell. Nothing here touches AppKit.

use std::fmt;
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command as ProcessCommand, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use super::protocol::{parse_action, Action, Command};

/// `sockaddr_un.sun_path` is 104 bytes on macOS including the NUL; keep a
/// margin for the helper, which may prefix its own logging.
pub(crate) const SUN_PATH_LIMIT: usize = 100;

/// `<GINNO_HOME>/run/tray-panel-<shell pid>.sock` — one path per shell
/// process. A leftover helper from a crashed shell is never reused (its
/// stderr is gone, so its buttons could not reach us), and two shells sharing
/// a home never fight over one path.
pub(crate) fn socket_path(home: &Path, pid: u32) -> PathBuf {
    home.join("run").join(format!("tray-panel-{pid}.sock"))
}

pub(crate) type ActionSink = Arc<dyn Fn(Action) + Send + Sync>;
pub(crate) type LogSink = Arc<dyn Fn(&str) + Send + Sync>;

/// Callbacks the lifecycle needs from the host. Both are invoked from the
/// stderr reader thread; the glue hops to the main thread where AppKit/Tauri
/// requires it.
pub(crate) struct Hooks {
    pub action: ActionSink,
    pub log: LogSink,
}

impl Hooks {
    fn log(&self, line: &str) {
        (self.log)(line);
    }
}

/// What a tray click did.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Outcome {
    /// The helper took the command; `visible` is the panel's new state.
    Rune { visible: bool },
    /// No helper / failed start / dead helper: the glue opens the main window
    /// instead (there is no in-process panel fallback).
    Fallback(HelperError),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum HelperError {
    /// No helper binary at any discovery location (bare checkout, no bundle).
    NotFound {
        binary: PathBuf,
    },
    Spawn {
        binary: PathBuf,
        message: String,
    },
    /// Started, but the socket never answered within the startup budget.
    StartupTimeout {
        socket: PathBuf,
    },
    /// Running, but the command did not get `ok` (`err …` reply, or the
    /// helper went away between `open` and the write).
    Send {
        command: &'static str,
        message: String,
    },
}

impl fmt::Display for HelperError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotFound { binary } => {
                write!(f, "helper binary not found at {}", binary.display())
            }
            Self::Spawn { binary, message } => {
                write!(f, "spawn {} failed: {message}", binary.display())
            }
            Self::StartupTimeout { socket } => {
                write!(f, "helper never opened {}", socket.display())
            }
            Self::Send { command, message } => {
                write!(f, "{command} rejected: {message}")
            }
        }
    }
}

/// How the helper process is created. Production spawns the real binary;
/// tests substitute a stand-in so kill-on-stop / respawn / timeout run
/// without Rune or a GPU.
pub(crate) type Spawner = Box<dyn FnMut(ProcessCommand) -> std::io::Result<Child> + Send>;

fn spawn_real(mut command: ProcessCommand) -> std::io::Result<Child> {
    command.spawn()
}

/// Startup budget. Rune initialises Metal and its first frame on a cold
/// start; the toggle runs on a background thread, so a slow start only
/// delays the panel, never the UI. Tests shrink it.
const STARTUP_TIMEOUT: Duration = Duration::from_secs(4);
const STARTUP_POLL: Duration = Duration::from_millis(25);
/// After a failed start, toggles fall straight through to the main-window
/// fallback instead of paying the startup budget again on every click.
const RETRY_COOLDOWN: Duration = Duration::from_secs(30);
/// Per-command reply wait (the helper answers from its event loop).
const REPLY_TIMEOUT: Duration = Duration::from_secs(2);

/// A handle the shell's exit path can use to kill the helper immediately,
/// without waiting for an in-flight start or IPC command to finish. Once
/// `stopping` is set the worker never spawns another helper.
#[derive(Clone)]
pub(crate) struct StopHandle {
    pub(crate) socket: PathBuf,
    pub(crate) child: Arc<Mutex<Option<Child>>>,
    pub(crate) stopping: Arc<AtomicBool>,
}

impl StopHandle {
    /// SIGKILL + reap + remove socket. Idempotent and never waits for a
    /// worker: this is the app-exit path.
    pub(crate) fn stop(&self) -> Option<u32> {
        self.stopping.store(true, Ordering::SeqCst);
        let mut slot = self.child.lock().unwrap_or_else(|p| p.into_inner());
        let pid = slot.take().map(|mut child| {
            let pid = child.id();
            let _ = child.kill();
            let _ = child.wait();
            pid
        });
        let _ = std::fs::remove_file(&self.socket);
        pid
    }
}

pub(crate) struct RunePanel {
    socket: PathBuf,
    binary: PathBuf,
    child: Arc<Mutex<Option<Child>>>,
    stopping: Arc<AtomicBool>,
    spawner: Spawner,
    startup_timeout: Duration,
    /// Shell-side mirror of the overlay's visibility (the protocol has no
    /// query). Reset whenever the helper (re)starts: a fresh overlay is
    /// hidden until `open`.
    visible: bool,
    /// Last start failure, honoured as "fall back" until this instant.
    failed: Option<(HelperError, Instant)>,
}

impl RunePanel {
    pub(crate) fn new(socket: PathBuf, binary: PathBuf) -> Self {
        Self {
            socket,
            binary,
            child: Arc::new(Mutex::new(None)),
            stopping: Arc::new(AtomicBool::new(false)),
            spawner: Box::new(spawn_real),
            startup_timeout: STARTUP_TIMEOUT,
            visible: false,
            failed: None,
        }
    }

    /// Test seam: stand in for the real binary (see the tests below).
    #[cfg(test)]
    pub(crate) fn with_spawner(mut self, spawner: Spawner) -> Self {
        self.spawner = spawner;
        self
    }

    /// Test seam: shrink the startup budget so the timeout path is fast.
    #[cfg(test)]
    pub(crate) fn with_startup_timeout(mut self, timeout: Duration) -> Self {
        self.startup_timeout = timeout;
        self
    }

    /// Test seam: has the tracked helper exited? `try_wait` caches the
    /// status, so the later `reap` still sees it.
    #[cfg(test)]
    pub(crate) fn child_has_exited(&mut self) -> bool {
        self.child
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .as_mut()
            .and_then(|child| child.try_wait().ok())
            .flatten()
            .is_some()
    }

    fn child_is_some(&self) -> bool {
        self.child
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .is_some()
    }

    pub(crate) fn stop_handle(&self) -> StopHandle {
        StopHandle {
            socket: self.socket.clone(),
            child: Arc::clone(&self.child),
            stopping: Arc::clone(&self.stopping),
        }
    }

    fn is_stopping(&self) -> bool {
        self.stopping.load(Ordering::SeqCst)
    }

    fn stopped_error(&self, command: &'static str) -> HelperError {
        HelperError::Send {
            command,
            message: "shell is exiting".into(),
        }
    }

    /// Shell-side visibility mirror: `mod.rs` reads it to decide whether a
    /// badge tick should refresh the open panel.
    pub(crate) fn is_visible(&self) -> bool {
        self.visible
    }

    /// The overlay hid itself (Escape): follow the screen without a round
    /// trip, so the next tray click opens instead of sending a redundant
    /// `close`. Hidden or no helper → nothing to do.
    pub(crate) fn mark_hidden(&mut self) {
        self.visible = false;
    }

    /// Tray click: open when hidden, close when shown. Any failure to reach
    /// the helper — before or after a (re)start — is a `Fallback`, which the
    /// glue turns into "open the main window".
    pub(crate) fn toggle(&mut self, hooks: &Hooks) -> Outcome {
        if self.is_stopping() {
            return Outcome::Fallback(self.stopped_error("toggle"));
        }
        if let Err(error) = self.ensure_running(hooks) {
            return Outcome::Fallback(error);
        }
        let command = if self.visible {
            Command::Close
        } else {
            Command::Open
        };
        match self.write(&command) {
            Ok(()) => {
                self.visible = matches!(command, Command::Open);
                Outcome::Rune {
                    visible: self.visible,
                }
            }
            Err(error) => {
                self.visible = false;
                Outcome::Fallback(error)
            }
        }
    }

    /// Open the overlay (tray click when hidden). Starts the helper when
    /// needed; every failure is a `Fallback`, same as `toggle`.
    pub(crate) fn open(&mut self, hooks: &Hooks) -> Outcome {
        if self.is_stopping() {
            return Outcome::Fallback(self.stopped_error("open"));
        }
        if let Err(error) = self.ensure_running(hooks) {
            return Outcome::Fallback(error);
        }
        match self.write(&Command::Open) {
            Ok(()) if self.is_stopping() => {
                self.visible = false;
                Outcome::Fallback(self.stopped_error("open"))
            }
            Ok(()) => {
                self.visible = true;
                Outcome::Rune { visible: true }
            }
            Err(error) => {
                self.visible = false;
                Outcome::Fallback(error)
            }
        }
    }

    /// Hide the panel from the shell side (a button action brought the main
    /// window up). Running helper only; updates the visibility mirror so the
    /// next tray click reopens instead of sending a redundant `close`.
    pub(crate) fn close(&mut self) -> Result<(), HelperError> {
        if !self.visible || !self.child_is_some() {
            return Ok(());
        }
        self.write(&Command::Close)?;
        self.visible = false;
        Ok(())
    }

    /// Send to a running helper; never spawns one. Theme/data updates arrive
    /// before the first click and after a helper crash — starting Rune just
    /// to recolour a hidden panel would be wrong, and the next `toggle`
    /// restarts it anyway. `Ok(())` when there is nothing to talk to.
    pub(crate) fn send_if_running(&mut self, command: &Command) -> Result<(), HelperError> {
        if !self.child_is_some() {
            return Ok(());
        }
        self.write(command)
    }

    /// Kill the helper and remove the socket. Returns the pid that was
    /// killed, `None` when no helper was running. Idempotent.
    pub(crate) fn stop(&mut self) -> Option<u32> {
        self.visible = false;
        let pid = self.stop_handle().stop();
        pid
    }

    /// Start (or reuse) the helper without showing anything. `toggle` calls
    /// this first; the real-binary interop test below uses it to exercise the
    /// wire without putting a panel on screen.
    pub(crate) fn ensure_running(&mut self, hooks: &Hooks) -> Result<(), HelperError> {
        if self.is_stopping() {
            return Err(self.stopped_error("start"));
        }
        if let Some((error, until)) = &self.failed {
            if Instant::now() < *until {
                return Err(error.clone());
            }
            self.failed = None;
        }
        self.reap(hooks);
        if self.child_is_some() {
            return Ok(());
        }
        self.start(hooks)
    }

    /// A helper that exited (crash, GPU loss) is reaped here; the next
    /// toggle restarts it and the fresh overlay starts hidden.
    fn reap(&mut self, hooks: &Hooks) {
        let mut slot = self.child.lock().unwrap_or_else(|p| p.into_inner());
        let Some(child) = slot.as_mut() else {
            return;
        };
        let gone = match child.try_wait() {
            Ok(Some(status)) => Some(format!("status={status}")),
            Err(error) => Some(format!("try_wait failed: {error}")),
            Ok(None) => None,
        };
        if let Some(why) = gone {
            hooks.log(&format!(
                "helper exited ({why}) — restarting on next toggle"
            ));
            *slot = None;
            self.visible = false;
        }
    }

    fn start(&mut self, hooks: &Hooks) -> Result<(), HelperError> {
        if !self.binary.is_file() {
            return Err(self.fail(HelperError::NotFound {
                binary: self.binary.clone(),
            }));
        }
        let mut command = ProcessCommand::new(&self.binary);
        command
            .arg("--socket")
            .arg(&self.socket)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());
        if self.is_stopping() {
            return Err(self.stopped_error("start"));
        }
        let mut child = match (self.spawner)(command) {
            Ok(child) => child,
            Err(error) => {
                return Err(self.fail(HelperError::Spawn {
                    binary: self.binary.clone(),
                    message: error.to_string(),
                }));
            }
        };
        if self.is_stopping() {
            // Exit raced the spawn: never leave the fresh helper behind.
            let _ = child.kill();
            let _ = child.wait();
            return Err(self.stopped_error("start"));
        }
        self.visible = false;
        if let Some(stderr) = child.stderr.take() {
            let reader = Hooks {
                action: hooks.action.clone(),
                log: hooks.log.clone(),
            };
            if let Err(error) = thread::Builder::new()
                .name("ginno-rune-panel-stderr".into())
                .spawn(move || consume_stderr(stderr, &reader))
            {
                // Without a reader, button presses would be lost: treat it as
                // a failed start rather than a mute panel.
                let _ = child.kill();
                let _ = child.wait();
                return Err(self.fail(HelperError::Spawn {
                    binary: self.binary.clone(),
                    message: format!("stderr reader thread: {error}"),
                }));
            }
        }
        let pid = child.id();
        *self.child.lock().unwrap_or_else(|p| p.into_inner()) = Some(child);
        hooks.log(&format!(
            "helper pid={pid} spawned, waiting for {}",
            self.socket.display()
        ));

        let deadline = Instant::now() + self.startup_timeout;
        loop {
            // The probe connection carries no line; the helper's handler
            // reads EOF and closes it without a reply.
            if self.is_stopping() {
                self.kill_child();
                let _ = std::fs::remove_file(&self.socket);
                return Err(self.stopped_error("start"));
            }
            if UnixStream::connect(&self.socket).is_ok() {
                hooks.log(&format!("helper pid={pid} socket ready"));
                return Ok(());
            }
            // A helper that died during startup (missing dylib, bad
            // arguments) must not cost the whole budget.
            let exited = self
                .child
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .as_mut()
                .and_then(|child| child.try_wait().ok())
                .flatten();
            if let Some(status) = exited {
                self.kill_child();
                return Err(self.fail(HelperError::Spawn {
                    binary: self.binary.clone(),
                    message: format!("pid {pid} exited during startup with {status}"),
                }));
            }
            if Instant::now() >= deadline {
                break;
            }
            thread::sleep(STARTUP_POLL);
        }
        // Budget spent: tear the half-started helper down so it never
        // lingers as an orphan with a panel we cannot drive.
        self.kill_child();
        let _ = std::fs::remove_file(&self.socket);
        Err(self.fail(HelperError::StartupTimeout {
            socket: self.socket.clone(),
        }))
    }

    /// One connection: write the line, read the one-line reply.
    fn write(&mut self, command: &Command) -> Result<(), HelperError> {
        let error = |message: String| HelperError::Send {
            command: command.name(),
            message,
        };
        if self.is_stopping() {
            return Err(error("shell is exiting".into()));
        }
        let mut stream = UnixStream::connect(&self.socket)
            .map_err(|e| error(format!("connect {}: {e}", self.socket.display())))?;
        stream
            .set_read_timeout(Some(REPLY_TIMEOUT))
            .map_err(|e| error(format!("set read timeout: {e}")))?;
        if self.is_stopping() {
            return Err(error("shell is exiting".into()));
        }
        stream
            .write_all(command.to_line().as_bytes())
            .map_err(|e| error(format!("write: {e}")))?;
        let mut reply = String::new();
        BufReader::new(stream)
            .read_line(&mut reply)
            .map_err(|e| error(format!("read reply: {e}")))?;
        match reply.trim() {
            "ok" => Ok(()),
            "" => Err(error("helper closed the connection without a reply".into())),
            other => Err(error(other.to_owned())),
        }
    }

    fn fail(&mut self, error: HelperError) -> HelperError {
        self.failed = Some((error.clone(), Instant::now() + RETRY_COOLDOWN));
        error
    }

    /// SIGKILL + reap. The helper has no shutdown work (it only removes its
    /// socket file at startup, which `stop` does here).
    fn kill_child(&mut self) -> Option<u32> {
        let mut child = self
            .child
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .take()?;
        let pid = child.id();
        let _ = child.kill();
        let _ = child.wait();
        Some(pid)
    }
}

/// Button presses and `helper: …` diagnostics arrive line by line. Anything
/// else (Rune/Metal warnings) is still logged, truncated, so a misbehaving
/// helper is diagnosable from shell.log.
fn consume_stderr<R: Read>(stderr: R, hooks: &Hooks) {
    for line in BufReader::new(stderr).lines().map_while(Result::ok) {
        if let Some(action) = parse_action(&line) {
            (hooks.action)(action);
        } else if line.starts_with("helper:") {
            hooks.log(&line);
        } else if !line.trim().is_empty() {
            let cut: String = line.chars().take(240).collect();
            hooks.log(&format!("stderr: {cut}"));
        }
    }
    hooks.log("helper stderr closed");
}

#[cfg(test)]
mod tests;
