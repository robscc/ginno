//! Rune tray panel: the macOS left-click menu-bar panel, rendered by a
//! separate `ginno-tray-panel-helper` process (Rune) and driven over a Unix
//! socket. It is the **only** rich panel implementation — there is no
//! in-process AppKit fallback; when the helper cannot run, a left click opens
//! the main window and the reason lands in shell.log (right click still gives
//! the full tray menu).
//!
//! Two processes, two event loops. Rune's AppKit loop runs inside the
//! helper; this shell keeps tao/Tauri's loop — a process has one main
//! thread, so the two can only coexist side by side, never in one binary.
//! The shell owns everything that needs the app and only delegates
//! rendering:
//!
//! ```text
//! tray left click ─► toggle ─► {"cmd":"open"} ──socket──► helper (Rune overlay)
//! lang / theme    ─► {"cmd":"lang"|"theme"} ──socket──► helper
//! sidecar ──► /api/tray/running, /api/tray/sessions, /api/usage/overview ──► {"cmd":"data"} (summary only)
//! helper button   ──stderr "helper: action …"──► reader thread ─► tasks | main-window | open-session | stop-session | quit | dismiss
//! app quit        ─► stop: SIGKILL helper, remove socket
//! ```
//!
//! Helper discovery: `GINNO_TRAY_PANEL_HELPER` → `<resource_dir>/resources/
//! ginno-tray-panel-helper` (bundled by `make app` through
//! `tray-panel-helper-bundle`, tauri.package.conf.json `bundle.resources`) →
//! `crates/tray-panel-helper/target/{debug,release}/` of a dev checkout
//! (`make tray-panel-helper`). Nothing found → every click opens the main
//! window, at the cost of one `is_file` check.
//!
//! Outside-click dismissal lives in the helper, not here: Rune's
//! `on_outside_press` is compiled out on macOS (`overlay/init.rs`), so the
//! helper installs Rune's own global `NSEvent` wrapper and hides the overlay
//! on a mouse-down anywhere outside it, reporting the same
//! `helper: action dismiss` as Escape so this module's visibility mirror
//! follows the screen. Menu-bar presses are left to the tray toggle.

mod actor;
mod data;
mod helper;
mod protocol;
mod refresh;
mod view;

#[cfg(test)]
mod tests;

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};

use tauri::Manager;

use actor::{panel_scheduler, PanelScheduler};
use helper::{Hooks, RunePanel};
use protocol::{Action, PanelData, RunStatus, Theme};
use refresh::{refresh_scheduler, RefreshScheduler};

const HELPER_NAME: &str = "ginno-tray-panel-helper";
/// Explicit binary override (dev / packaged builds that ship the helper
/// outside `bundle.resources`).
const HELPER_ENV: &str = "GINNO_TRAY_PANEL_HELPER";
/// Rows / models the panel shows at most; the shell trims so the socket line
/// stays small even with hundreds of sessions. The sessions tab scrolls, so it
/// carries a full "recent" window (2026-12-22: at 4 the tab only ever showed
/// the last hour of a busy day and looked like today's sessions were missing).
const MAX_SESSIONS: usize = 12;
const MAX_MODELS: usize = 3;
const USAGE_DAYS: u32 = 7;
/// The project whose recent sessions the panel lists. The shell does not know
/// which project the webview has open; `default` is the one every install has.
const PROJECT_SLUG: &str = "default";

/// 主题偏好（与前端 `THEME_OPTIONS` 一一对应）。前端把偏好 **和** 解析后的
/// 明暗一起上报：像素皮肤恒为浅色底，但偏好必须原样到达，否则会被压成浅色。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ThemePreference {
    System,
    Light,
    Dark,
    PixelDesktop,
}

impl ThemePreference {
    pub(crate) fn parse(s: &str) -> Option<Self> {
        Some(match s {
            "system" => Self::System,
            "light" => Self::Light,
            "dark" => Self::Dark,
            "pixel-desktop" => Self::PixelDesktop,
            _ => return None,
        })
    }
}

/// Same decision table as the frontend's `resolveTheme`: System follows the
/// reported appearance; Pixel is always a light base (the helper's pixel kit).
fn theme_for(preference: ThemePreference, system_is_light: bool) -> Theme {
    match preference {
        ThemePreference::Dark => Theme::Dark,
        ThemePreference::Light => Theme::Light,
        ThemePreference::PixelDesktop => Theme::PixelDesktop,
        ThemePreference::System if system_is_light => Theme::Light,
        ThemePreference::System => Theme::Dark,
    }
}

/// Latest summary. Kept outside the actor so updates that arrive before the
/// first click (badge watcher, theme) are not lost, and resent in full after
/// every helper (re)start — the helper replaces its state with whatever
/// `data` carries.
static DATA: Mutex<PanelData> = Mutex::new(PanelData::EMPTY);
/// Last theme report from the frontend; resent after a helper restart. Dark
/// until the webview reports (it does so when it applies its theme on load).
static THEME: Mutex<Option<(ThemePreference, bool)>> = Mutex::new(None);
/// Shell-side visibility mirror. Main-thread readers only load this atomic;
/// no lock is ever held across helper startup or socket IPC.
static VISIBLE: AtomicBool = AtomicBool::new(false);
/// Set once by the app-exit path. No worker may spawn a helper afterwards.
static STOPPED: AtomicBool = AtomicBool::new(false);
/// Handle to kill the helper directly on exit (never waits for the actor).
static STOP_HANDLE: Mutex<Option<helper::StopHandle>> = Mutex::new(None);
/// The bounded command actor and the single-flight refresh worker. Both are
/// created lazily on first use; each owns one background thread and a
/// latest-wins job slot (bounded memory, no unbounded thread spawning).
static SCHEDULER: OnceLock<Arc<PanelScheduler>> = OnceLock::new();
static REFRESH: OnceLock<Arc<RefreshScheduler>> = OnceLock::new();

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn publish_data(data: PanelData) {
    *lock(&DATA) = data.clone();
    if let Some(sched) = SCHEDULER.get() {
        sched.request_data(data);
    }
}

// ---- tray click ---------------------------------------------------------------

/// Tray left-click (main thread). Only flips a desired flag and wakes the
/// actor — no helper start, IPC, lock wait or HTTP on the caller's thread.
pub(crate) fn toggle(app: &tauri::AppHandle) {
    if STOPPED.load(Ordering::SeqCst) {
        return;
    }
    panel_scheduler(app).request_toggle();
}

fn new_panel(app: &tauri::AppHandle) -> RunePanel {
    let home = crate::common::ginno_home_path(app);
    let socket = helper::socket_path(&home, std::process::id());
    // `sun_path` is 104 bytes; a deep GINNO_HOME would make the helper's
    // bind fail silently (it only eprints) and cost the startup budget on
    // every click. Fall back to the short per-user temp dir.
    let socket = if socket.as_os_str().len() < helper::SUN_PATH_LIMIT {
        socket
    } else {
        let short =
            std::env::temp_dir().join(format!("ginno-tray-panel-{}.sock", std::process::id()));
        shell_log(
            app,
            &format!(
                "rune_panel socket {} too long for sun_path, using {}",
                socket.display(),
                short.display()
            ),
        );
        short
    };
    if let Some(dir) = socket.parent() {
        let _ = std::fs::create_dir_all(dir);
    }
    let binary = discover_binary(app).unwrap_or_else(|| PathBuf::from(HELPER_NAME));
    shell_log(
        app,
        &format!(
            "rune_panel helper={} socket={}",
            binary.display(),
            socket.display()
        ),
    );
    RunePanel::new(socket, binary)
}

fn discover_binary(app: &tauri::AppHandle) -> Option<PathBuf> {
    // An explicit override wins even if it is missing: the NotFound error
    // then names the path the user asked for instead of a discovery guess.
    if let Some(path) = std::env::var_os(HELPER_ENV) {
        return Some(PathBuf::from(path));
    }
    if let Ok(resources) = app.path().resource_dir() {
        // Tauri keeps `bundle.resources` entries under <resource_dir>/resources/
        // (the convention lib.rs uses for mod-runner.mjs); the flat form
        // covers a bundle that places the helper beside the executable.
        for candidate in [
            resources.join("resources").join(HELPER_NAME),
            resources.join(HELPER_NAME),
        ] {
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    // Dev checkout: `make tray-panel-helper` builds into the crate's own
    // target dir. The path is baked at compile time; on a machine without
    // the checkout it simply does not exist.
    let target =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../crates/tray-panel-helper/target");
    [
        target.join("debug").join(HELPER_NAME),
        target.join("release").join(HELPER_NAME),
    ]
    .into_iter()
    .find(|path| path.is_file())
}

/// Same as the tray menu's "Open Main Window".
fn open_main_window(app: &tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
        // Accessory → Regular：主窗回来了，Dock 图标也回来。
        crate::common::sync_dock_policy(app);
    }
}

// ---- state pushes (never start a helper) --------------------------------------

/// Frontend theme report (`shell_set_theme`), same input the webview skins from.
/// helper 在跑就换肤，不在跑绝不为此拉起它。
pub(crate) fn set_theme(
    _app: &tauri::AppHandle,
    preference: ThemePreference,
    system_is_light: bool,
) {
    *lock(&THEME) = Some((preference, system_is_light));
    if let Some(sched) = SCHEDULER.get() {
        sched.request_sync();
    }
}

/// A changed badge count prompts an immediate refresh. The visible panel's
/// worker also refreshes independently when the count stays constant.
pub(crate) fn set_running(app: &tauri::AppHandle, running: i64) {
    if STOPPED.load(Ordering::SeqCst) {
        return;
    }
    if is_visible() {
        refresh_data(app);
        return;
    }
    // Don't queue last visit's rows behind an open command. A changed count
    // invalidates the cached controls even while the overlay is hidden.
    let mut data = lock(&DATA);
    *data = with_running(&data, running);
}

fn with_running(data: &PanelData, running: i64) -> PanelData {
    let count = data
        .running
        .iter()
        .filter(|r| r.state == protocol::RowState::Running)
        .count();
    if count as i64 == running && !data.running.is_empty() {
        return data.clone();
    }
    // Keep the other tabs. Never present outdated stop buttons as live.
    PanelData {
        status: RunStatus::from_running(running),
        running: Vec::new(),
        ..data.clone()
    }
}

/// Whether the panel is on screen (shell-side mirror; atomic, never blocks).
pub(crate) fn is_visible() -> bool {
    VISIBLE.load(Ordering::SeqCst)
}

/// Request one refresh. The worker coalesces repeated calls into one pending
/// flag and keeps at most one fetch in flight; hidden/stopped → no request.
fn refresh_data(app: &tauri::AppHandle) {
    if STOPPED.load(Ordering::SeqCst) {
        return;
    }
    refresh_scheduler(app).request();
}

// ---- helper → shell ------------------------------------------------------------

fn hooks(app: &tauri::AppHandle) -> Hooks {
    let action_app = app.clone();
    let log_app = app.clone();
    Hooks {
        action: Arc::new(move |action| perform_action(&action_app, action)),
        log: Arc::new(move |line| shell_log(&log_app, &format!("rune_panel {line}"))),
    }
}

/// Button press, on the stderr reader thread. Same bridges as the tray menu
/// items (tray.rs): 任务中心 = `tray-view-running`, 主窗口 = `tray-open-main`,
/// 会话 = 置顶会话的 `__ginnoOpenSession` 桥, 退出 = `tray-quit`. The panel
/// closes first so the main window it brings up is not covered by a
/// status-level overlay.
fn perform_action(app: &tauri::AppHandle, action: Action) {
    shell_log(app, &format!("rune_panel action {action:?}"));
    match action {
        Action::Dismiss => mark_hidden(app),
        Action::OpenTask(id) => {
            close_quietly(app);
            crate::notify::focus_and_open(app, "bg-task", &id);
        }
        Action::StopTask(id) => {
            let accepted = data::post_ok(&format!("/api/tasks/{id}/stop"));
            shell_log(
                app,
                &format!("rune_panel stop task {id} accepted={accepted}"),
            );
            refresh_data(app);
        }
        Action::StopSession(id) => {
            // The panel stays open so the row can be watched disappearing on
            // the next refresh; the stop itself is the session API the
            // sidebar's stop button uses.
            let accepted = data::post_ok(&format!("/api/sessions/{id}/stop"));
            shell_log(app, &format!("rune_panel stop {id} accepted={accepted}"));
            refresh_data(app);
        }
        Action::Tasks => {
            close_quietly(app);
            crate::notify::focus_and_open(app, "tasks-overview", "");
        }
        Action::OpenSession(id) => {
            close_quietly(app);
            crate::notify::focus_and_open(app, "session", &id);
        }
        Action::OpenScheduleRun(run_id) => {
            close_quietly(app);
            crate::notify::focus_and_open(app, "schedule-run", &run_id);
        }
        Action::MainWindow => {
            close_quietly(app);
            open_main_window(app);
        }
        // Runs ExitRequested (quit gate) then Exit, which calls `stop` below —
        // identical to ⌘Q and the tray menu's Quit.
        Action::Quit => app.exit(0),
    }
}

/// Hide because a button action brought another surface up. Only queues a
/// close for the actor; the caller's thread never waits on helper IPC.
fn close_quietly(app: &tauri::AppHandle) {
    if let Some(sched) = SCHEDULER.get() {
        sched.request_close();
    }
    VISIBLE.store(false, Ordering::SeqCst);
    let _ = app;
}

/// The overlay hid itself (Escape): the screen is already right, only the
/// shell's mirror and the actor's local mirror need to follow — no wire close.
fn mark_hidden(app: &tauri::AppHandle) {
    if let Some(sched) = SCHEDULER.get() {
        sched.request_dismiss();
    }
    VISIBLE.store(false, Ordering::SeqCst);
    let _ = app;
}

// ---- lifecycle ----------------------------------------------------------------

/// App exit: set STOPPED (no worker may spawn afterwards), kill the helper
/// directly through the shared handle and remove the socket. Never waits for
/// an in-flight start/IPC/refresh; idempotent.
pub(crate) fn stop(app: &tauri::AppHandle) {
    STOPPED.store(true, Ordering::SeqCst);
    let handle = lock(&STOP_HANDLE).take();
    let stopped = handle.and_then(|h| h.stop());
    if let Some(sched) = SCHEDULER.get() {
        sched.wake();
    }
    if let Some(sched) = REFRESH.get() {
        sched.wake();
    }
    VISIBLE.store(false, Ordering::SeqCst);
    if let Some(pid) = stopped {
        shell_log(app, &format!("rune_panel helper pid={pid} stopped"));
    }
}

fn shell_log(app: &tauri::AppHandle, line: &str) {
    crate::common::shell_log(app, line);
}
