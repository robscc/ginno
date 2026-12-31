//! Sidecar (Python runtime) process management: spawn / wait / restart /
//! stale-port reclaim, plus the in-process mods broker endpoint handed to the
//! sidecar via env at spawn.

use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::Manager;

use crate::common::{ginno_home_path, shell_log};

/// Runtime port: default 8787, overridable via $GINNO_RUNTIME_PORT — the
/// same env the packaged runtime reads (server.py::main / write_port_file),
/// so one variable steers both ends. Pair it with $GINNO_HOME to run a
/// second app instance side-by-side (own port + own data dir).
pub(crate) fn sidecar_port() -> u16 {
    std::env::var("GINNO_RUNTIME_PORT")
        .ok()
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(8787)
}

/// A freshly spawned runtime plus the byte offset in `sidecar-stdio.log`
/// where its stdout/stderr begins. The offset lets the watcher quote only
/// *this* child's stderr tail when it exits early (e.g. exit 3 from the
/// single-instance home guard).
pub(crate) struct SpawnedRuntime {
    pub(crate) child: Child,
    pub(crate) log_offset: u64,
}

/// Result of non-blocking poll of the tracked runtime child.
pub(crate) enum TrackedPoll {
    Alive,
    /// Slot is empty (never spawned yet, or a restart is mid-flight).
    NoChild,
    Exited(ExitedRuntime),
}

/// A tracked runtime child that already exited (or could not be waited on).
pub(crate) struct ExitedRuntime {
    pub(crate) pid: u32,
    pub(crate) status: Option<std::process::ExitStatus>,
    pub(crate) wait_error: Option<String>,
    pub(crate) log_offset: u64,
}

/// Handle to the spawned runtime process, so `RunEvent::Exit` / Debug → Restart
/// can terminate it. Present in both release (bundled ginno-runtime) and dev
/// (`uv run uvicorn`) so the menu can restart the backend without quitting.
pub(crate) struct RuntimeProcess {
    pub(crate) child: Mutex<Option<SpawnedRuntime>>,
    quitting: Arc<AtomicBool>,
}

impl RuntimeProcess {
    pub(crate) fn new(quitting: Arc<AtomicBool>) -> Self {
        Self {
            child: Mutex::new(None),
            quitting,
        }
    }

    fn stopping(&self) -> bool {
        self.quitting.load(Ordering::SeqCst)
    }

    pub(crate) fn track(&self, spawned: SpawnedRuntime) {
        let mut slot = self.child.lock().unwrap_or_else(|e| e.into_inner());
        *slot = Some(spawned);
    }

    /// Non-blocking ownership check. An exited child is removed from the slot
    /// and returned so the watcher can log its exit code / stderr tail and
    /// decide whether to respawn — even during a cold start (`seen_up=false`).
    pub(crate) fn poll_tracked(&self) -> TrackedPoll {
        let mut slot = self.child.lock().unwrap_or_else(|e| e.into_inner());
        let Some(rt) = slot.as_mut() else {
            return TrackedPoll::NoChild;
        };
        let pid = rt.child.id();
        let log_offset = rt.log_offset;
        match rt.child.try_wait() {
            Ok(None) => TrackedPoll::Alive,
            Ok(Some(status)) => {
                slot.take();
                TrackedPoll::Exited(ExitedRuntime {
                    pid,
                    status: Some(status),
                    wait_error: None,
                    log_offset,
                })
            }
            Err(e) => {
                slot.take();
                TrackedPoll::Exited(ExitedRuntime {
                    pid,
                    status: None,
                    wait_error: Some(e.to_string()),
                    log_offset,
                })
            }
        }
    }

    // Serialize only process ownership with Exit, not the subsequent 60s
    // readiness wait or WebView operations (which can need the UI thread).
    // Returns the stop report of the replaced child so the caller can log its
    // pid/exit status into shell.log.
    fn replace(
        &self,
        reclaim: impl FnOnce(),
        spawn: impl FnOnce() -> Result<SpawnedRuntime, String>,
    ) -> Result<Option<String>, String> {
        let mut slot = self.child.lock().unwrap_or_else(|e| e.into_inner());
        if self.stopping() {
            return Ok(None);
        }
        let stop_report = match slot.take() {
            Some(mut rt) => stop_child_gracefully(&mut rt.child),
            None => "runtime_stop result=no_tracked_child".to_string(),
        };
        if self.stopping() {
            return Ok(None);
        }
        reclaim();
        if self.stopping() {
            return Ok(None);
        }
        *slot = Some(spawn()?);
        Ok(Some(stop_report))
    }

    pub(crate) fn shutdown(&self) -> String {
        self.quitting.store(true, Ordering::SeqCst);
        let mut slot = self.child.lock().unwrap_or_else(|e| e.into_inner());
        match slot.take() {
            Some(mut rt) => stop_child_gracefully(&mut rt.child),
            None => "runtime_stop result=no_tracked_child".to_string(),
        }
    }
}

/// Serialize Debug → Restart Runtime so a double-click cannot spawn two sidecars.
pub(crate) struct RestartLock(pub(crate) Mutex<()>);

/// Sidecar stdio capture → `sidecar-stdio.log`. This is the raw-stdout/stderr
/// safety net (crash tracebacks, PyInstaller bootloader output, stray prints)
/// — NOT the primary log. Structured logging, including uvicorn access lines,
/// goes to `sidecar.log` from inside Python, which owns that file's rotation.
/// We must not append stdio to sidecar.log itself: this fd never rotates, so
/// after Python's first rotation it would keep writing into the renamed
/// archive (observed: sidecar.log.3 at 12MB vs the 5MB cap, timestamps out of
/// order). Truncate at spawn when past 5MB so one runaway session cannot grow
/// the file unboundedly; the previous session's tail survives normal restarts.
fn open_log_file_for<M: tauri::Manager<tauri::Wry>>(app: &M) -> Option<(std::fs::File, u64)> {
    let logs = ginno_home_path(app).join("logs");
    std::fs::create_dir_all(&logs).ok()?;
    let path = logs.join("sidecar-stdio.log");
    let existing = std::fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
    let oversized = existing > 5_000_000;
    let mut opts = std::fs::OpenOptions::new();
    opts.create(true).write(true);
    if oversized {
        opts.truncate(true);
    } else {
        opts.append(true);
    }
    let file = opts.open(&path).ok()?;
    // Offset where this child's output starts in the shared stdio log.
    let offset = if oversized { 0 } else { existing };
    Some((file, offset))
}

/// Read `built_at` from a PyInstaller onedir bundle's build-info.json
/// (`_internal/build-info.json`, written by `make runtime`). Missing file or
/// unparsable value → None (treated as "cannot judge staleness").
fn builtin_built_at<M: tauri::Manager<tauri::Wry>>(
    _app: &M,
    bundle_dir: &std::path::Path,
) -> Option<String> {
    let raw = std::fs::read_to_string(bundle_dir.join("_internal").join("build-info.json")).ok()?;
    let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
    v.get("built_at")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string)
}

pub(crate) fn sidecar_listening() -> bool {
    let addr: SocketAddr = ([127, 0, 0, 1], sidecar_port()).into();
    TcpStream::connect_timeout(&addr, Duration::from_millis(150)).is_ok()
}

/// True if this pid looks like a Ginno runtime we are allowed to kill:
/// the packaged `ginno-runtime` binary, or a `uvicorn` serving
/// `ginno_runtime.server` (the `pnpm dev:runtime` / Debug-menu spawn).
fn is_ours_sidecar(pid: &str) -> bool {
    let comm = Command::new("ps")
        .args(["-p", pid, "-o", "comm="])
        .output()
        .map(|o| String::from_utf8_lossy(&o.stdout).to_string())
        .unwrap_or_default();
    if comm.contains("ginno-runtime") {
        return true;
    }
    let args = Command::new("ps")
        .args(["-p", pid, "-o", "args="])
        .output()
        .map(|o| String::from_utf8_lossy(&o.stdout).to_string())
        .unwrap_or_default();
    args.contains("ginno_runtime.server") || args.contains("ginno-runtime")
}

/// Kill a listener pid and, if its parent is also a Ginno sidecar (uvicorn
/// --reload supervisor / `uv run` wrapper), kill the parent first so it
/// cannot immediately respawn the worker we just stopped.
fn kill_ours(pid: &str, signal: &str) {
    if let Ok(out) = Command::new("ps").args(["-p", pid, "-o", "ppid="]).output() {
        let ppid = String::from_utf8_lossy(&out.stdout);
        let ppid = ppid.trim();
        if !ppid.is_empty() && ppid != "1" && is_ours_sidecar(ppid) {
            let mut k = Command::new("kill");
            if signal == "-9" {
                k.arg("-9");
            }
            let _ = k.arg(ppid).status();
        }
    }
    let mut k = Command::new("kill");
    if signal == "-9" {
        k.arg("-9");
    }
    let _ = k.arg(pid).status();
}

/// Reclaim the runtime port from a stale Ginno sidecar, if one holds it.
///
/// The packaged runtime is rebuilt *in place*: if a previous app instance's
/// runtime is still alive when a new build replaces its files, the old process
/// keeps the port but can no longer load anything from the replaced bundle,
/// surfacing as broken chat turns. Such a process is unrecoverable; kill it
/// (and only it — verified by process name / cmdline) so the fresh runtime can
/// bind. Also used by Debug → Restart Runtime.
pub(crate) fn kill_stale_sidecar() {
    let port = sidecar_port();
    if !sidecar_listening() {
        return; // port already free
    }
    let Ok(list) = Command::new("lsof")
        .args(["-t", &format!("-iTCP:{port}"), "-sTCP:LISTEN"])
        .output()
    else {
        return;
    };
    for pid in String::from_utf8_lossy(&list.stdout).split_whitespace() {
        // Never kill a stranger on the port — only a Ginno runtime of ours.
        if is_ours_sidecar(pid) {
            kill_ours(pid, "");
        }
    }
    // Wait for the port to free up; escalate to SIGKILL once if it lingers.
    let mut escalated = false;
    for _ in 0..30 {
        std::thread::sleep(Duration::from_millis(100));
        if !sidecar_listening() {
            return;
        }
        if !escalated {
            escalated = true;
            if let Ok(list) = Command::new("lsof")
                .args(["-t", &format!("-iTCP:{port}"), "-sTCP:LISTEN"])
                .output()
            {
                for pid in String::from_utf8_lossy(&list.stdout).split_whitespace() {
                    if is_ours_sidecar(pid) {
                        kill_ours(pid, "-9");
                    }
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// In-process mods broker — design §2 (桌面形态): one crate, two hosts. The
// desktop shell serves the broker's Unix socket from inside this process
// (dev/web spawns the same crate's CLI instead) and injects the endpoint into
// the sidecar's env; the runtime's ModChannel then connects here instead of
// spawning its own broker (bridge_utils.py::ensure_broker). The broker
// outlives sidecar restarts on purpose (design 目标 4: runtime restart never
// touches the broker or the runners).
// ---------------------------------------------------------------------------

/// Endpoint facts handed to the sidecar via env at spawn. Everything `None`
/// means the broker never came up: the sidecar gets no mods env and falls
/// back to its existing dev-spawn / repo-target / ~/.ginno/bin discovery
/// ladder (bridge_utils.py) — the documented degradation path.
#[derive(Default)]
pub(crate) struct ModBrokerState {
    /// Unix socket path (GINNO_MOD_BROKER_SOCK).
    pub(crate) sock: Option<PathBuf>,
    /// The broker's sibling `<sock>.token` file, 0600 (GINNO_MOD_BROKER_TOKEN
    /// — Python reads the file, the token never travels as a value).
    pub(crate) token: Option<PathBuf>,
    /// mod-runner.mjs staged inside the app bundle's Resources
    /// (GINNO_MOD_RUNNER_PATH). None in dev builds: the runtime's repo-dist
    /// ladder finds packages/mod-runner/dist/mod-runner.mjs itself.
    pub(crate) runner: Option<PathBuf>,
}

/// Start the broker on Tauri's async runtime and wait (bounded) for its
/// socket + token to appear. Failure is non-fatal: mods simply run on the
/// runtime's fallback ladder (see [`ModBrokerState`]).
pub(crate) fn start_mod_broker<M: tauri::Manager<tauri::Wry>>(
    app: &M,
) -> Option<(PathBuf, PathBuf)> {
    let dir = app.path().app_local_data_dir().ok()?;
    if let Err(e) = std::fs::create_dir_all(&dir) {
        shell_log(app, &format!("mods broker: create {}: {e}", dir.display()));
        return None;
    }
    // Socket name carries the runtime port so two app instances (each on
    // its own $GINNO_RUNTIME_PORT) each get their own broker; the runtime
    // only ever finds it via GINNO_MOD_BROKER_SOCK, so the name is free.
    let port = sidecar_port();
    let sock = dir.join(format!("ginno-mod-broker-{port}.sock"));
    // Sibling token file, exactly the naming runtime.rs::token_path_of uses
    // (the CLI's `<socket>.token` convention, design §8.6).
    let token = dir.join(format!("ginno-mod-broker-{port}.sock.token"));
    let spawned = sock.clone();
    tauri::async_runtime::spawn(async move {
        // The store path rides the config push from Python (the broker holds
        // no on-disk config — same None as the CLI's standalone serve).
        let broker = ginno_mod_broker::Broker::new(None);
        if let Err(e) = ginno_mod_broker::runtime::serve(broker, spawned).await {
            eprintln!("[ginno-desktop] mods broker exited: {e}");
        }
    });
    // serve() binds within milliseconds, but stay bounded: if neither file
    // shows up in 5s, treat the broker as down and fall back.
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while std::time::Instant::now() < deadline {
        if sock.exists() && token.exists() {
            return Some((sock, token));
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    None
}

/// Resolve `packages/runtime` so `tauri dev` can spawn uvicorn against source.
/// Walks up from CARGO_MANIFEST_DIR / current_exe until we find it.
fn runtime_src_dir() -> Option<std::path::PathBuf> {
    let mut candidates: Vec<std::path::PathBuf> = Vec::new();
    candidates.push(std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")));
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd);
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(p) = exe.parent() {
            candidates.push(p.to_path_buf());
        }
    }
    for start in candidates {
        let mut cur = start;
        for _ in 0..8 {
            let hit = cur.join("packages").join("runtime");
            if hit.join("src").join("ginno_runtime").is_dir() {
                return Some(hit);
            }
            if !cur.pop() {
                break;
            }
        }
    }
    None
}

pub(crate) fn spawn_sidecar<M: tauri::Manager<tauri::Wry>>(
    app: &M,
) -> Result<SpawnedRuntime, String> {
    let port = sidecar_port();
    let mut cmd = if cfg!(debug_assertions) {
        let runtime = runtime_src_dir().ok_or_else(|| {
            "cannot find packages/runtime (run `tauri dev` from the ginno repo)".to_string()
        })?;
        let mut cmd = Command::new("uv");
        cmd.current_dir(&runtime).args([
            "run",
            "uvicorn",
            "ginno_runtime.server:app",
            "--port",
            &port.to_string(),
            // 与 server.py main() 的 timeout_graceful_shutdown=3 对齐：dev 模式
            // 同样给 SIGTERM 后的 in-flight 等待设上限，否则优雅关闭会无限
            // 卡在 "Waiting for background tasks"（详见 main() 注释）。
            "--timeout-graceful-shutdown",
            "3",
        ]);
        cmd
    } else {
        // Dev hot-swap ladder (docs/runtime-hot-swap-design.md §3.2 + P2):
        // 1. dev-override bundle under the Ginno home — used only when it is
        //    NOT older than the app-bundled runtime (an app update ships a
        //    newer bundle; a stale dev override from before the update is
        //    ignored with a log hint instead of silently shadowing it).
        // 2. The bundled app resource (factory default, always present).
        let override_dir = crate::common::ginno_home_path(app)
            .join("dev-override")
            .join("ginno-runtime");
        let override_exe = override_dir.join("ginno-runtime");
        let stale = || -> Option<String> {
            let ov_built = builtin_built_at(app, &override_dir)?;
            let app_built = builtin_built_at(
                app,
                &app.path()
                    .resource_dir()
                    .ok()?
                    .join("resources")
                    .join("runtime"),
            )?;
            // ISO-8601 UTC strings compare chronologically as strings.
            (ov_built < app_built).then(|| {
                format!(
                    "runtime: dev-override is stale (built {ov_built} < app bundle {app_built}) \
                     — ignoring it; run `make dev-swap-clean` to remove"
                )
            })
        };
        let mut used_override = false;
        let mut cmd = if override_exe.is_file() {
            if let Some(reason) = stale() {
                shell_log(app, &reason);
                let runtime_exe = app
                    .path()
                    .resource_dir()
                    .map_err(|e| format!("resource dir: {e}"))?
                    .join("resources")
                    .join("runtime")
                    .join("ginno-runtime");
                Command::new(runtime_exe)
            } else {
                shell_log(
                    app,
                    &format!("runtime: dev-override bundle ({})", override_exe.display()),
                );
                used_override = true;
                Command::new(override_exe)
            }
        } else {
            let runtime_exe = app
                .path()
                .resource_dir()
                .map_err(|e| format!("resource dir: {e}"))?
                .join("resources")
                .join("runtime")
                .join("ginno-runtime");
            Command::new(runtime_exe)
        };
        // 声明「本 sidecar 是 dev-override」：runtime 的 build_info() 以此把
        // channel 从 build-info.json 写死的构建目标（app）改为 dev —— channel
        // 是「进程从哪被拉起」的运行时事实，/api/health → 前端 dev·徽标靠它。
        if used_override {
            cmd.env("GINNO_RUNTIME_CHANNEL", "dev");
        }
        cmd
    };
    // Both spawn paths must agree with the runtime's own env read: dev binds
    // via `--port`, but server.py's write_port_file (browser relay) still
    // reads GINNO_RUNTIME_PORT at startup — so set it in dev too.
    cmd.env("GINNO_RUNTIME_PORT", port.to_string());
    // 反孤儿化（runtime server.py _watch_shell_pid）：sidecar 轮询壳 pid，
    // 壳硬死（崩溃/强退/kill -9）时自请优雅退出——不再作为孤儿占着 8787、
    // 后台命令陪跑（2026-11-04 PID 60637 事故）。prod/dev 两分支都要。
    cmd.env("GINNO_SHELL_PID", std::process::id().to_string());
    cmd.stdin(Stdio::null())
        .env_remove("GINNO_EMBEDDED_CHANNEL");
    #[cfg(all(feature = "embedded-browser", not(debug_assertions)))]
    crate::embedded::connect(app.app_handle().clone(), &mut cmd)
        .map_err(|e| format!("browser IPC: {e}"))?;
    // Mods broker endpoint (design §2.1 step 2): socket + token-file env so
    // the runtime's ModChannel connects to the in-shell broker, plus the
    // bundled runner path. Absent entries simply don't get set — the runtime
    // then walks its dev-spawn / discovery ladder as before.
    if let Some(state) = app.try_state::<ModBrokerState>() {
        if let (Some(sock), Some(token)) = (&state.sock, &state.token) {
            cmd.env("GINNO_MOD_BROKER_SOCK", sock);
            cmd.env("GINNO_MOD_BROKER_TOKEN", token);
        }
        if let Some(runner) = &state.runner {
            cmd.env("GINNO_MOD_RUNNER_PATH", runner);
        }
    }
    let mut log_offset = 0u64;
    if let Some((log, offset)) = open_log_file_for(app) {
        log_offset = offset;
        let log_err = log
            .try_clone()
            .map_err(|e| format!("clone log handle: {e}"))?;
        cmd.stdout(Stdio::from(log)).stderr(Stdio::from(log_err));
    }
    let child = cmd.spawn().map_err(|e| format!("spawn sidecar: {e}"))?;
    shell_log(
        app,
        &format!(
            "runtime: spawned pid={} log_offset={log_offset}",
            child.id()
        ),
    );
    Ok(SpawnedRuntime { child, log_offset })
}

pub(crate) fn wait_for_sidecar(timeout: Duration) -> bool {
    let start = std::time::Instant::now();
    while start.elapsed() < timeout {
        if sidecar_listening() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(150));
    }
    sidecar_listening()
}

/// Stop the tracked runtime child gracefully: SIGTERM first so uvicorn runs
/// its lifespan shutdown (server.py finally: bg tasks SIGTERM'd and reaped,
/// MCP stdio servers closed, profile Chrome shut down), bounded wait, then
/// SIGKILL. Plain `child.kill()` is SIGKILL — the graceful path never ran on
/// desktop quit/restart, orphaning non-detached background commands (they
/// don't read stdin, so no EOF self-heal). Typical exit is a few hundred ms;
/// the 6s ceiling covers stop_all's 2s grace (tasks STOP_GRACE_S) plus
/// MCP/mods teardown. `uv run` (dev) forwards SIGTERM to uvicorn.
fn stop_child_gracefully(child: &mut Child) -> String {
    stop_with_budget(child, Duration::from_secs(6))
}

fn stop_with_budget(child: &mut Child, budget: Duration) -> String {
    let start = std::time::Instant::now();
    let pid = child.id();
    let report = |result: &str, status: std::io::Result<std::process::ExitStatus>| {
        format!(
            "runtime_stop pid={pid} result={result} elapsed_ms={} status={status:?}",
            start.elapsed().as_millis()
        )
    };
    if let Ok(Some(status)) = child.try_wait() {
        return report("already_exited", Ok(status));
    }
    let _ = Command::new("kill")
        .args(["-15", &pid.to_string()])
        .status();
    let deadline = start + budget;
    let mut reason = "timeout";
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return report("exited_after_term", Ok(status)),
            Err(_) => {
                reason = "wait_error";
                break;
            }
            Ok(None) => {}
        }
        let remaining = deadline.saturating_duration_since(std::time::Instant::now());
        if remaining.is_zero() {
            break;
        }
        std::thread::sleep(Duration::from_millis(100).min(remaining));
    }
    let result = match child.kill() {
        Ok(()) => format!("forced_kill reason={reason}"),
        Err(err) => format!("kill_failed reason={reason} error={err}"),
    };
    report(&result, child.wait())
}

/// Kill the tracked child (and any leftover listener on our port), then
/// spawn a fresh sidecar. Reloads the webview onto splash → app once the
/// port accepts.
pub(crate) fn restart_sidecar(app: &tauri::AppHandle) {
    let Some(state) = app.try_state::<RuntimeProcess>() else {
        return;
    };
    if state.stopping() {
        return;
    }
    shell_log(app, "debug: restart runtime requested");
    // Splash first so the webview is not sitting on a dying origin.
    #[cfg(not(debug_assertions))]
    if let Some(window) = app.get_webview_window("main") {
        let html = crate::shell_ui::localize_shell_html(
            crate::shell_ui::SPLASH_HTML,
            crate::shell_ui::shell_lang(app),
        )
        .replace("__PORT__", &sidecar_port().to_string());
        let url = format!(
            "data:text/html;base64,{}",
            crate::shell_ui::base64(html.as_bytes())
        );
        if let Ok(url) = url.parse() {
            let _ = window.navigate(url);
        }
    }

    match state.replace(kill_stale_sidecar, || spawn_sidecar(app)) {
        Ok(Some(stop_report)) => {
            shell_log(app, &format!("debug: previous runtime: {stop_report}"));
        }
        Ok(None) => return,
        Err(e) => {
            shell_log(app, &format!("debug: spawn sidecar FAILED: {e}"));
            return;
        }
    }

    // Caller already runs on a background thread and holds RestartLock for
    // this whole function, so wait here (don't spawn another waiter).
    let up = wait_for_sidecar(Duration::from_secs(60));
    if state.stopping() {
        return;
    }
    if !up {
        shell_log(app, "debug: sidecar did not come up within 60s");
        #[cfg(not(debug_assertions))]
        {
            let html = crate::shell_ui::localize_shell_html(
                crate::shell_ui::ERROR_HTML,
                crate::shell_ui::shell_lang(app),
            )
            .replace("__PORT__", &sidecar_port().to_string());
            let err_url = format!(
                "data:text/html;base64,{}",
                crate::shell_ui::base64(html.as_bytes())
            );
            let h = app.clone();
            let _ = app.run_on_main_thread(move || {
                if let Some(w) = h.get_webview_window("main") {
                    if let Ok(u) = err_url.parse() {
                        let _ = w.navigate(u);
                    }
                }
            });
        }
        return;
    }
    // Release: sidecar hosts the UI, so navigate back onto the sidecar port.
    // Dev: the webview stays on :3000 (Next); just bring the window forward
    // and let ChatStream's existing reconnect loop pick the new sidecar up.
    #[cfg(not(debug_assertions))]
    {
        let url = match tauri::Url::parse(&format!("http://127.0.0.1:{}/", sidecar_port())) {
            Ok(u) => u,
            Err(_) => return,
        };
        let h = app.clone();
        let _ = app.run_on_main_thread(move || {
            if let Some(w) = h.get_webview_window("main") {
                let _ = w.navigate(url);
                let _ = w.show();
                let _ = w.set_focus();
            }
        });
    }
    #[cfg(debug_assertions)]
    {
        let h = app.clone();
        let _ = app.run_on_main_thread(move || {
            if let Some(w) = h.get_webview_window("main") {
                let _ = w.show();
                let _ = w.set_focus();
            }
        });
    }
    shell_log(app, "debug: sidecar restarted");
}

// ---------------------------------------------------------------------------
// Runtime child-exit watcher (runtime-hot-swap-design.md P1 + respawn backoff).
//
// 背景（2026-12-27 实锤）：退出后快速重开时，新壳首次 spawn 的 runtime 可能
// 被另一个持有 ~/.ginno/runtime.lock 的幽灵 runtime 挡住，启动即 exit 3
// （"Ginno runtime data directory is already in use"）。旧 watcher 只按端口
// 探活且 `seen_up=false` 时一律 continue（"冷启动中"），于是首次启动失败
// 被永久忽略；用户只能再退再开。现在每 tick 先 poll_tracked()：
//   - tracked child 已非 0 退出（无论 seen_up）→ shell_log 退出码+stderr 尾行
//     → 0.5/1/2/4/4s 有限退避重试（最多 MAX_RESPAWN_ATTEMPTS 次）；
//   - 端口探活 + seen_up 逻辑保留，作为「进程还在但端口没了」的兜底。
// ---------------------------------------------------------------------------

/// Backoff schedule for respawning a runtime that exited unexpectedly.
pub(crate) const RESPAWN_BACKOFF_MS: [u64; 4] = [500, 1_000, 2_000, 4_000];
/// Hard cap on consecutive respawn attempts before the watcher gives up.
pub(crate) const MAX_RESPAWN_ATTEMPTS: u32 = 5;
const WATCH_TICK: Duration = Duration::from_secs(3);
const STDIO_TAIL_MAX_CHARS: usize = 600;

/// Delay before respawn attempt number `attempt` (0-based). `None` = give up.
pub(crate) fn respawn_delay_ms(attempt: u32) -> Option<u64> {
    if attempt >= MAX_RESPAWN_ATTEMPTS {
        return None;
    }
    let idx = (attempt as usize).min(RESPAWN_BACKOFF_MS.len() - 1);
    Some(RESPAWN_BACKOFF_MS[idx])
}

/// Collapse a runtime's stdout/stderr bytes into one single-line tail suitable
/// for `shell.log`: blank lines dropped, lines joined with " | ", and only the
/// last `max_chars` characters kept.
pub(crate) fn summarize_stdio_tail(bytes: &[u8], max_chars: usize) -> String {
    let text = String::from_utf8_lossy(bytes);
    let joined = text
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect::<Vec<_>>()
        .join(" | ");
    if joined.is_empty() {
        return "<empty>".to_string();
    }
    let count = joined.chars().count();
    if count <= max_chars {
        return joined;
    }
    let tail: String = joined.chars().skip(count - max_chars).collect();
    format!("…{tail}")
}

/// Read `sidecar-stdio.log` from `offset` (clamped to the current file size;
/// 0 if the file was truncated by a later spawn) and summarize the tail.
fn read_stdio_tail<M: tauri::Manager<tauri::Wry>>(
    app: &M,
    offset: u64,
    max_chars: usize,
) -> String {
    use std::io::{Read, Seek, SeekFrom};
    let path = ginno_home_path(app).join("logs").join("sidecar-stdio.log");
    let Ok(mut f) = std::fs::File::open(&path) else {
        return "<no stdio log>".to_string();
    };
    let len = f.metadata().map(|m| m.len()).unwrap_or(0);
    let start = if offset <= len { offset } else { 0 };
    let _ = f.seek(SeekFrom::Start(start));
    let mut buf = Vec::new();
    let _ = f.take(64 * 1024).read_to_end(&mut buf);
    summarize_stdio_tail(&buf, max_chars)
}

/// Log one tracked runtime exit into `shell.log` (pid + status/exit code +
/// this child's stderr tail).
pub(crate) fn log_runtime_exit<M: tauri::Manager<tauri::Wry>>(app: &M, exit: &ExitedRuntime) {
    let status = match (&exit.status, &exit.wait_error) {
        (Some(s), _) => {
            let code = s
                .code()
                .map(|c| c.to_string())
                .unwrap_or_else(|| "signal".to_string());
            format!("{s:?} code={code}")
        }
        (None, Some(e)) => format!("wait_error={e}"),
        (None, None) => "unknown".to_string(),
    };
    let tail = read_stdio_tail(app, exit.log_offset, STDIO_TAIL_MAX_CHARS);
    shell_log(
        app,
        &format!(
            "runtime_exit pid={} status={status} stderr_tail={tail}",
            exit.pid
        ),
    );
}

/// Sleep up to `total`, returning false early if the shell is quitting.
fn sleep_unless_quitting(total: Duration, quitting: &AtomicBool) -> bool {
    let deadline = Instant::now() + total;
    loop {
        if quitting.load(Ordering::SeqCst) {
            return false;
        }
        let now = Instant::now();
        if now >= deadline {
            return true;
        }
        std::thread::sleep((deadline - now).min(Duration::from_millis(100)));
    }
}

/// One respawn attempt with bounded exponential backoff.
/// Returns false when the watcher should stop (quitting or attempts exhausted).
fn respawn_with_backoff(
    app: &tauri::AppHandle,
    quitting: &AtomicBool,
    attempts: &mut u32,
    reason: &str,
) -> bool {
    let Some(delay_ms) = respawn_delay_ms(*attempts) else {
        shell_log(
            app,
            &format!(
                "sidecar watcher: giving up after {} respawn attempts ({reason})",
                *attempts
            ),
        );
        return false;
    };
    *attempts += 1;
    shell_log(
        app,
        &format!(
            "sidecar watcher: {reason} — respawn attempt {}/{} in {delay_ms}ms",
            *attempts, MAX_RESPAWN_ATTEMPTS
        ),
    );
    if !sleep_unless_quitting(Duration::from_millis(delay_ms), quitting) {
        return false;
    }
    let Some(lock) = app.try_state::<RestartLock>() else {
        return false;
    };
    let Ok(_guard) = lock.0.try_lock() else {
        shell_log(
            app,
            "sidecar watcher: restart already in flight — retry next tick",
        );
        *attempts = attempts.saturating_sub(1);
        return true;
    };
    if quitting.load(Ordering::SeqCst) {
        return false;
    }
    restart_sidecar(app);
    true
}

/// Watch the tracked runtime for the whole shell lifetime.
pub(crate) fn watch_runtime(app: tauri::AppHandle, quitting: Arc<AtomicBool>) {
    let mut seen_up = false;
    let mut attempts: u32 = 0;
    loop {
        std::thread::sleep(WATCH_TICK);
        if quitting.load(Ordering::SeqCst) {
            return;
        }
        let Some(state) = app.try_state::<RuntimeProcess>() else {
            return;
        };
        match state.poll_tracked() {
            TrackedPoll::Exited(exit) => {
                log_runtime_exit(&app, &exit);
                if !respawn_with_backoff(
                    &app,
                    &quitting,
                    &mut attempts,
                    &format!("tracked runtime exited (pid={})", exit.pid),
                ) {
                    return;
                }
                seen_up = false;
            }
            TrackedPoll::Alive | TrackedPoll::NoChild => {
                if sidecar_listening() {
                    seen_up = true;
                    attempts = 0;
                    continue;
                }
                if !seen_up && attempts == 0 {
                    continue; // cold start, not a crash (yet)
                }
                if !respawn_with_backoff(&app, &quitting, &mut attempts, "backend died") {
                    return;
                }
                seen_up = false;
            }
        }
    }
}

#[cfg(all(test, unix))]
mod shutdown_tests {
    use super::*;

    #[test]
    fn distinguishes_normal_and_forced_exit() {
        use std::io::Read;
        let mut normal = Command::new("/bin/sleep").arg("15").spawn().unwrap();
        assert!(stop_with_budget(&mut normal, Duration::from_secs(2))
            .contains("result=exited_after_term"));
        assert!(stop_child_gracefully(&mut normal).contains("already_exited"));
        let mut stuck = Command::new("/bin/sh")
            .args(["-c", "trap '' TERM; printf x; exec /bin/sleep 15"])
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        stuck.stdout.take().unwrap().read_exact(&mut [0]).unwrap();
        assert!(stop_with_budget(&mut stuck, Duration::from_millis(80))
            .contains("forced_kill reason=timeout"));
        assert!(stuck.try_wait().unwrap().is_some());
    }

    #[test]
    fn quit_during_reclaim_prevents_respawn() {
        let closing = Arc::new(AtomicBool::new(false));
        let state = RuntimeProcess::new(closing.clone());
        assert!(state
            .replace(
                || closing.store(true, Ordering::SeqCst),
                || panic!("unexpected spawn")
            )
            .unwrap()
            .is_none());
        state.shutdown();
        assert!(state
            .replace(
                || panic!("unexpected reclaim"),
                || panic!("unexpected spawn")
            )
            .unwrap()
            .is_none());
    }

    #[test]
    fn quit_during_spawn_reaps_new_child() {
        let closing = Arc::new(AtomicBool::new(false));
        let state = Arc::new(RuntimeProcess::new(closing.clone()));
        let owner = state.clone();
        let (tx, rx) = std::sync::mpsc::channel();
        let thread = std::thread::spawn(move || {
            owner
                .replace(
                    || {},
                    || {
                        tx.send(()).unwrap();
                        while !closing.load(Ordering::SeqCst) {
                            std::thread::yield_now();
                        }
                        Command::new("/bin/sleep")
                            .arg("15")
                            .spawn()
                            .map_err(|e| e.to_string())
                            .map(|child| SpawnedRuntime {
                                child,
                                log_offset: 7,
                            })
                    },
                )
                .unwrap()
        });
        rx.recv_timeout(Duration::from_secs(3)).unwrap();
        state.shutdown();
        assert!(thread.join().unwrap().is_some());
        assert!(state.child.lock().unwrap().is_none());
    }

    #[test]
    fn respawn_backoff_is_bounded_and_capped() {
        assert_eq!(
            (0..MAX_RESPAWN_ATTEMPTS)
                .map(|i| respawn_delay_ms(i).unwrap())
                .collect::<Vec<_>>(),
            vec![500, 1_000, 2_000, 4_000, 4_000]
        );
        assert_eq!(respawn_delay_ms(MAX_RESPAWN_ATTEMPTS), None);
        assert_eq!(respawn_delay_ms(99), None);
    }

    #[test]
    fn poll_tracked_reports_early_exit_and_clears_slot() {
        let state = RuntimeProcess::new(Arc::new(AtomicBool::new(false)));
        let child = Command::new("/bin/sh")
            .args(["-c", "exit 3"])
            .spawn()
            .unwrap();
        state.track(SpawnedRuntime {
            child,
            log_offset: 42,
        });
        let mut got = None;
        for _ in 0..200 {
            match state.poll_tracked() {
                TrackedPoll::Exited(exit) => {
                    got = Some(exit);
                    break;
                }
                _ => std::thread::sleep(Duration::from_millis(10)),
            }
        }
        let exit = got.expect("child should be reported as exited");
        assert_eq!(exit.status.unwrap().code(), Some(3));
        assert_eq!(exit.wait_error, None);
        assert_eq!(exit.log_offset, 42);
        assert!(matches!(state.poll_tracked(), TrackedPoll::NoChild));
    }

    #[test]
    fn poll_tracked_reports_alive_child_as_alive() {
        let state = RuntimeProcess::new(Arc::new(AtomicBool::new(false)));
        let child = Command::new("/bin/sleep").arg("15").spawn().unwrap();
        state.track(SpawnedRuntime {
            child,
            log_offset: 0,
        });
        assert!(matches!(state.poll_tracked(), TrackedPoll::Alive));
        state.shutdown();
    }

    #[test]
    fn summarize_tail_joins_lines_and_keeps_tail() {
        assert_eq!(summarize_stdio_tail(b"", 50), "<empty>");
        assert_eq!(
            summarize_stdio_tail(b"line1\n\n  line2  \nRuntimeError: boom\n", 100),
            "line1 | line2 | RuntimeError: boom"
        );
        let long = format!("head {} tail", "x".repeat(100));
        let got = summarize_stdio_tail(long.as_bytes(), 10);
        assert_eq!(got, "…xxxxx tail");
        assert_eq!(got.chars().count(), 11);
    }

    #[test]
    fn sleep_unless_quitting_stops_on_quit() {
        let flag = Arc::new(AtomicBool::new(false));
        let f = flag.clone();
        let started = Instant::now();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(30));
            f.store(true, Ordering::SeqCst);
        });
        assert!(!sleep_unless_quitting(Duration::from_secs(5), &flag));
        assert!(started.elapsed() < Duration::from_secs(2));
        assert!(sleep_unless_quitting(
            Duration::from_millis(10),
            &Arc::new(AtomicBool::new(false))
        ));
    }
}
