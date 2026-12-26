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
mod tests {
    use super::*;
    use crate::rune_panel::protocol::{self, PanelData, RunStatus, Theme};
    use std::os::unix::net::UnixListener;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Mutex;

    const OPEN: &str = "{\"cmd\":\"open\"}\n";
    const CLOSE: &str = "{\"cmd\":\"close\"}\n";

    /// Plays the helper's socket half: one line per connection, fixed reply.
    /// `received` records every line so tests assert on the exact bytes the
    /// shell put on the wire.
    struct FakeHelper {
        received: Arc<Mutex<Vec<String>>>,
    }

    impl FakeHelper {
        fn serve(socket: &Path, reply: &'static str) -> Self {
            let listener = UnixListener::bind(socket).unwrap();
            let received = Arc::new(Mutex::new(Vec::new()));
            let sink = Arc::clone(&received);
            thread::spawn(move || {
                for stream in listener.incoming() {
                    let Ok(mut stream) = stream else { break };
                    let mut line = String::new();
                    let Ok(clone) = stream.try_clone() else {
                        continue;
                    };
                    if BufReader::new(clone).read_line(&mut line).unwrap_or(0) > 0 {
                        sink.lock().unwrap().push(line);
                    }
                    let _ = writeln!(stream, "{reply}");
                }
            });
            Self { received }
        }

        /// Poll until `count` lines arrived (the shell writes from other
        /// threads) and return everything received so far.
        fn lines(&self, count: usize) -> Vec<String> {
            let deadline = Instant::now() + Duration::from_secs(3);
            loop {
                let got = self.received.lock().unwrap().clone();
                if got.len() >= count {
                    return got;
                }
                assert!(
                    Instant::now() < deadline,
                    "only {got:?} arrived, wanted {count}"
                );
                thread::sleep(Duration::from_millis(10));
            }
        }
    }

    /// Short socket paths (sun_path is 104 bytes on macOS).
    fn tempdir() -> tempfile::TempDir {
        tempfile::Builder::new()
            .prefix("ginno-rune-panel-")
            .tempdir_in("/tmp")
            .unwrap()
    }

    /// Hooks that record what the lifecycle hands out.
    struct Recording {
        hooks: Hooks,
        actions: Arc<Mutex<Vec<Action>>>,
        logs: Arc<Mutex<Vec<String>>>,
    }

    fn recording_hooks() -> Recording {
        let actions = Arc::new(Mutex::new(Vec::new()));
        let logs = Arc::new(Mutex::new(Vec::new()));
        let a = Arc::clone(&actions);
        let l = Arc::clone(&logs);
        Recording {
            hooks: Hooks {
                action: Arc::new(move |action| a.lock().unwrap().push(action)),
                log: Arc::new(move |line| l.lock().unwrap().push(line.to_owned())),
            },
            actions,
            logs,
        }
    }

    /// `/bin/sh` standing in for the Rune helper: never touches the socket,
    /// just stays alive so kill-on-stop has a real process to hit.
    /// `/bin/sh` standing in for the Rune helper: never touches the socket,
    /// just stays alive (and prints whatever the script says on stderr) so
    /// kill-on-stop and the stderr reader have a real process to exercise.
    /// Same stdio wiring as the real spawn.
    fn stand_in(script: &str) -> Spawner {
        let script = script.to_owned();
        Box::new(move |_| stand_in_spawn(&script))
    }

    fn stand_in_spawn(script: &str) -> std::io::Result<Child> {
        ProcessCommand::new("/bin/sh")
            .args(["-c", script])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
    }

    /// `ps` state of the pid. `Z` (exited, not yet reaped) counts as gone:
    /// `kill -0` still succeeds on a zombie, which is exactly the state a
    /// helper that died before `try_wait` reaped it is in.
    /// The parallel `instance::tests::first_claim_wins_and_second_is_secondary`
    /// holds an flock for the few microseconds of its run, and a fork() in
    /// this process (any Command::spawn, before the child execs and its
    /// CLOEXEC fds close) shares that lock for 1-2 ms, so its final re-claim
    /// fails with EWOULDBLOCK (reproduced 15/25 when a spawn fired at test
    /// start). Let that one-shot test finish before the first spawn.
    fn let_singleton_lock_test_finish() {
        thread::sleep(Duration::from_millis(50));
    }

    fn process_alive(pid: u32) -> bool {
        let state = ProcessCommand::new("ps")
            .args(["-o", "stat=", "-p", &pid.to_string()])
            .output()
            .ok()
            .map(|out| String::from_utf8_lossy(&out.stdout).trim().to_owned())
            .unwrap_or_default();
        !state.is_empty() && !state.starts_with('Z')
    }

    fn wait_until_exit(panel: &mut RunePanel) {
        let deadline = Instant::now() + Duration::from_secs(5);
        while !panel.child_has_exited() {
            assert!(Instant::now() < deadline, "helper never exited");
            thread::sleep(Duration::from_millis(20));
        }
    }

    /// Real-binary interop (opt-in: `--ignored`, spawns the actual Rune helper
    /// — a hidden accessory overlay, nothing appears on screen because no
    /// `open` is sent). Skips itself when the helper was not built.
    ///
    /// ```sh
    /// make tray-panel-helper
    /// cargo test --manifest-path apps/desktop/Cargo.toml --lib real_helper_interop -- --ignored --nocapture
    /// ```
    #[test]
    #[ignore = "spawns the real Rune helper binary (needs `make tray-panel-helper`)"]
    fn real_helper_interop_accepts_encoded_lines_without_open() {
        let binary = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../crates/tray-panel-helper/target/debug/ginno-tray-panel-helper");
        if !binary.is_file() {
            eprintln!("skip: {} not built", binary.display());
            return;
        }
        let dir = tempdir();
        let mut panel = RunePanel::new(dir.path().join("panel.sock"), binary);
        let rec = recording_hooks();
        panel
            .ensure_running(&rec.hooks)
            .expect("real helper starts");
        assert!(panel.send_if_running(&Command::Theme(Theme::Dark)).is_ok());
        assert!(panel
            .send_if_running(&Command::Lang(protocol::Locale::En))
            .is_ok());
        assert!(panel
            .send_if_running(&Command::Data(PanelData {
                status: RunStatus::Running,
                session: "sess-42".into(),
                tokens: protocol::Tokens {
                    input: 12_400,
                    output: 3_910,
                    calls: 27,
                    cache_hit_ratio: Some(0.62),
                    daily: Vec::new(),
                },
                ..PanelData::default()
            }))
            .is_ok());
        assert!(!panel.is_visible(), "nothing was opened");
        let pid = panel.stop().expect("helper was running");
        assert!(!process_alive(pid));
        let logs = rec.logs.lock().unwrap().join("\n");
        assert!(logs.contains("socket ready"), "{logs}");
    }

    #[test]
    fn socket_path_is_per_shell_process_under_ginno_home() {
        assert_eq!(
            socket_path(Path::new("/Users/x/.ginno"), 42),
            PathBuf::from("/Users/x/.ginno/run/tray-panel-42.sock")
        );
        assert_ne!(
            socket_path(Path::new("/h"), 1),
            socket_path(Path::new("/h"), 2)
        );
    }

    /// Happy path through a real Unix socket: open → close → theme → data
    /// put exactly the helper's wire lines on the socket; `stop` kills the
    /// stand-in child and removes the socket; a second `stop` is a no-op.
    #[test]
    fn toggle_sends_helper_lines_then_stop_kills_the_child() {
        let_singleton_lock_test_finish();
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let fake = FakeHelper::serve(&socket, "ok");
        let mut panel = RunePanel::new(socket.clone(), PathBuf::from("/bin/sh"))
            .with_spawner(stand_in("exec sleep 30"));
        let rec = recording_hooks();

        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: true });
        assert!(panel.is_visible());
        assert_eq!(fake.lines(1), vec![OPEN]);

        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: false });
        assert!(!panel.is_visible());
        assert_eq!(fake.lines(2), vec![OPEN, CLOSE]);

        // Button actions hide from the shell side: one `close`, mirror updated,
        // so the next click opens again (and a hidden panel sends nothing).
        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: true });
        panel.close().unwrap();
        assert!(!panel.is_visible());
        panel.close().unwrap();
        assert_eq!(fake.lines(4), vec![OPEN, CLOSE, OPEN, CLOSE]);

        panel.send_if_running(&Command::Theme(Theme::Dark)).unwrap();
        panel
            .send_if_running(&Command::Data(PanelData {
                status: RunStatus::Running,
                ..PanelData::default()
            }))
            .unwrap();
        let lines = fake.lines(6);
        assert_eq!(lines[4], "{\"cmd\":\"theme\",\"theme\":\"dark\"}\n");
        let data: serde_json::Value = serde_json::from_str(lines[5].trim_end()).unwrap();
        assert_eq!(data["cmd"], "data");
        assert_eq!(data["status"], "running");
        assert!(data["tokens"].is_object());

        let pid = panel.stop().expect("a child was running");
        assert!(!process_alive(pid), "stop must kill and reap the helper");
        assert!(!socket.exists(), "stop removes the socket file");
        assert!(!panel.is_visible());
        assert_eq!(panel.stop(), None, "stop is idempotent");
    }

    /// Startup failure, case 1: no binary. Every click falls back, nothing is
    /// spawned, no socket file appears, and the (missing) helper is never
    /// confused with a running one.
    #[test]
    fn missing_binary_falls_back_without_spawning() {
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let binary = dir.path().join("nowhere/ginno-tray-panel-helper");
        let attempts = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&attempts);
        let mut panel =
            RunePanel::new(socket.clone(), binary.clone()).with_spawner(Box::new(move |_| {
                counter.fetch_add(1, Ordering::SeqCst);
                unreachable!("must not spawn without a binary")
            }));
        let rec = recording_hooks();
        for _ in 0..3 {
            assert_eq!(
                panel.toggle(&rec.hooks),
                Outcome::Fallback(HelperError::NotFound {
                    binary: binary.clone()
                })
            );
        }
        assert_eq!(attempts.load(Ordering::SeqCst), 0);
        assert!(!socket.exists());
        assert!(!panel.is_visible());
        assert_eq!(panel.stop(), None);
        assert_eq!(
            rec.logs.lock().unwrap().len(),
            0,
            "a missing binary needs no lifecycle log noise: {:?}",
            rec.logs.lock().unwrap()
        );
    }

    /// Startup failure, case 2: the process starts but the socket never comes
    /// up (Rune hanging on a GPU-less machine). The budget expires, the
    /// half-started child is killed, and clicks inside the cooldown fall back
    /// at once instead of paying the budget again.
    #[test]
    fn startup_timeout_kills_the_half_started_child_and_cools_down() {
        let_singleton_lock_test_finish();
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let spawned_pid = Arc::new(Mutex::new(None));
        let pid_slot = Arc::clone(&spawned_pid);
        let attempts = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&attempts);
        let spawner: Spawner = Box::new(move |_| {
            counter.fetch_add(1, Ordering::SeqCst);
            let child = stand_in_spawn("exec sleep 30")?;
            *pid_slot.lock().unwrap() = Some(child.id());
            Ok(child)
        });
        let mut panel = RunePanel::new(socket.clone(), PathBuf::from("/bin/sh"))
            .with_spawner(spawner)
            .with_startup_timeout(Duration::from_millis(200));
        let rec = recording_hooks();

        let started = Instant::now();
        assert_eq!(
            panel.toggle(&rec.hooks),
            Outcome::Fallback(HelperError::StartupTimeout {
                socket: socket.clone()
            })
        );
        assert!(
            started.elapsed() >= Duration::from_millis(200),
            "waited out the budget"
        );

        let pid = spawned_pid.lock().unwrap().expect("child was spawned");
        assert!(!process_alive(pid), "half-started helper must not linger");
        assert!(!panel.is_visible());
        assert!(!socket.exists());

        let again = Instant::now();
        assert_eq!(
            panel.toggle(&rec.hooks),
            Outcome::Fallback(HelperError::StartupTimeout {
                socket: socket.clone()
            }),
            "within the cooldown the click falls back immediately"
        );
        assert!(again.elapsed() < Duration::from_millis(100));
        assert_eq!(
            attempts.load(Ordering::SeqCst),
            1,
            "no respawn during cooldown"
        );
        let logs = rec.logs.lock().unwrap();
        assert!(
            !logs.iter().any(|l| l.contains("socket ready")),
            "socket never came up: {logs:?}"
        );
        assert!(logs.iter().any(|l| l.contains("spawned")), "{logs:?}");
    }

    /// A helper that dies mid-session is reaped on the next click, which
    /// restarts it (fresh overlay = hidden, so the click opens rather than
    /// closes) — exactly one respawn, no zombie.
    #[test]
    fn exited_helper_is_reaped_and_restarted_on_the_next_toggle() {
        let_singleton_lock_test_finish();
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let fake = FakeHelper::serve(&socket, "ok");
        let spawned = Arc::new(Mutex::new(Vec::new()));
        let slot = Arc::clone(&spawned);
        let spawner: Spawner = Box::new(move |_| {
            // First helper exits as soon as the socket is up; its replacement sleeps.
            let script = if slot.lock().unwrap().is_empty() {
                "sleep 0.3; exit 3"
            } else {
                "exec sleep 30"
            };
            let child = stand_in_spawn(script)?;
            slot.lock().unwrap().push(child.id());
            Ok(child)
        });
        let mut panel = RunePanel::new(socket, PathBuf::from("/bin/sh")).with_spawner(spawner);
        let rec = recording_hooks();

        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: true });
        assert_eq!(fake.lines(1), vec![OPEN]);
        wait_until_exit(&mut panel);

        // The shell still believes the panel is visible; the dead helper is
        // reaped first, the fresh one starts hidden → this click opens.
        assert!(panel.is_visible());
        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: true });
        assert_eq!(spawned.lock().unwrap().len(), 2, "exactly one respawn");
        assert_eq!(fake.lines(2), vec![OPEN, OPEN]);
        assert!(
            rec.logs
                .lock()
                .unwrap()
                .iter()
                .any(|l| l.contains("helper exited (status=exit status: 3)")),
            "{:?}",
            rec.logs.lock().unwrap()
        );
        let second = panel.stop().unwrap();
        assert!(!process_alive(second));
    }

    /// A helper that dies while starting up (crash on launch) is reported
    /// with its exit status and falls back long before the budget ends.
    #[test]
    fn helper_dying_during_startup_falls_back_fast_with_its_status() {
        let_singleton_lock_test_finish();
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let mut panel = RunePanel::new(socket, PathBuf::from("/bin/sh"))
            .with_spawner(stand_in("exit 7"))
            .with_startup_timeout(Duration::from_secs(5));
        let rec = recording_hooks();
        let started = Instant::now();
        match panel.toggle(&rec.hooks) {
            Outcome::Fallback(HelperError::Spawn { binary, message }) => {
                assert_eq!(binary, PathBuf::from("/bin/sh"));
                assert!(
                    message.contains("exited during startup with exit status: 7"),
                    "{message}"
                );
            }
            other => panic!("{other:?}"),
        }
        assert!(started.elapsed() < Duration::from_secs(3), "no full budget");
        assert!(!panel.is_visible());
        assert_eq!(panel.stop(), None, "already reaped");
    }

    /// The helper's `err …` reply (or a vanished helper) is a fallback, and
    /// the shell forgets the panel was visible.
    #[test]
    fn err_reply_is_a_fallback_and_resets_visibility() {
        let_singleton_lock_test_finish();
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let _fake = FakeHelper::serve(&socket, "err UnknownCmd(\"open\")");
        let mut panel = RunePanel::new(socket, PathBuf::from("/bin/sh"))
            .with_spawner(stand_in("exec sleep 30"));
        let rec = recording_hooks();
        assert_eq!(
            panel.toggle(&rec.hooks),
            Outcome::Fallback(HelperError::Send {
                command: "open",
                message: "err UnknownCmd(\"open\")".into(),
            })
        );
        assert!(!panel.is_visible());
        assert!(panel.stop().is_some());
    }

    /// The overlay hid itself (Escape → `helper: action dismiss`): the shell
    /// only follows the screen — no `close` on the wire, mirror reset, and the
    /// next click opens. Without a helper there is nothing to mirror.
    #[test]
    fn mark_hidden_follows_the_overlay_without_a_round_trip() {
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let fake = FakeHelper::serve(&socket, "ok");
        let mut panel = RunePanel::new(socket, PathBuf::from("/bin/sh"))
            .with_spawner(stand_in("exec sleep 30"));
        let rec = recording_hooks();
        panel.mark_hidden();
        assert!(!panel.is_visible());
        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: true });
        assert_eq!(
            panel.toggle(&rec.hooks),
            Outcome::Rune { visible: false },
            "second click closes"
        );
        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: true });
        assert_eq!(fake.lines(3), vec![OPEN, CLOSE, OPEN]);
        panel.mark_hidden();
        assert!(!panel.is_visible());
        assert_eq!(
            panel.toggle(&rec.hooks),
            Outcome::Rune { visible: true },
            "opens again, no redundant close"
        );
        assert_eq!(fake.lines(4), vec![OPEN, CLOSE, OPEN, OPEN]);
        panel.stop().unwrap();
    }

    /// Button routing: the stderr reader hands exactly the three
    /// `helper: action …` lines to the sink, in press order, and nothing
    /// else — the `listening on` line and a parse-error report are diagnostics.
    #[test]
    fn stderr_action_lines_reach_the_sink_in_order() {
        let_singleton_lock_test_finish();
        let dir = tempdir();
        let socket = dir.path().join("panel.sock");
        let _fake = FakeHelper::serve(&socket, "ok");
        let script = format!(
            // Actions go to stderr, like the real helper's eprintln! (stdout is null).
            "printf 'helper: listening on {p}\\nhelper: action tasks\\nhelper: action main-window\\nhelper: action quit\\nhelper: UnknownCmd(\"zz\")\\n' >&2; exec sleep 30",
            p = socket.display()
        );
        let mut panel =
            RunePanel::new(socket, PathBuf::from("/bin/sh")).with_spawner(stand_in(&script));
        let rec = recording_hooks();
        assert_eq!(panel.toggle(&rec.hooks), Outcome::Rune { visible: true });

        let deadline = Instant::now() + Duration::from_secs(3);
        while rec.actions.lock().unwrap().len() < 3 {
            assert!(
                Instant::now() < deadline,
                "actions never arrived: {:?} (logs: {:?})",
                rec.actions.lock().unwrap(),
                rec.logs.lock().unwrap()
            );
            thread::sleep(Duration::from_millis(10));
        }
        // Let the reader drain whatever follows the third action.
        thread::sleep(Duration::from_millis(100));
        assert_eq!(
            *rec.actions.lock().unwrap(),
            vec![Action::Tasks, Action::MainWindow, Action::Quit]
        );
        let logs = rec.logs.lock().unwrap().clone();
        assert!(
            logs.iter().any(|l| l.contains("helper: listening on")),
            "{logs:?}"
        );
        assert!(
            logs.iter().any(|l| l.contains("helper: UnknownCmd")),
            "{logs:?}"
        );
        panel.stop().unwrap();
        // EOF on stderr is reported too.
        let deadline = Instant::now() + Duration::from_secs(3);
        while !rec
            .logs
            .lock()
            .unwrap()
            .iter()
            .any(|l| l.contains("stderr closed"))
        {
            assert!(
                Instant::now() < deadline,
                "no EOF log: {:?}",
                rec.logs.lock().unwrap()
            );
            thread::sleep(Duration::from_millis(10));
        }
    }
}
