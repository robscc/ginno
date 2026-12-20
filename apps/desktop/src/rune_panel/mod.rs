//! Rune tray panel: the macOS left-click panel, rendered by a separate
//! `ginno-tray-panel-helper` process (Rune) and driven over a Unix socket.
//!
//! Two processes, two event loops. Rune's AppKit loop runs inside the
//! helper; this shell keeps tao/Tauri's loop — a process has one main
//! thread, so the two can only coexist side by side, never in one binary.
//! The shell owns everything that needs the app and only delegates
//! rendering:
//!
//! ```text
//! tray left click ─► toggle ─► {"cmd":"open"} ──socket──► helper (Rune overlay)
//! theme / usage   ─► {"cmd":"theme"|"data"} ──socket──► helper
//! helper button   ──stderr "helper: action …"──► reader thread ─► tasks | main-window | quit
//! app quit        ─► stop: SIGKILL helper, remove socket
//! ```
//!
//! Fallback: no helper binary, a failed start, or a dead helper → the tray's
//! own native NSMenu (`show_native_menu`), the same menu a right-click opens.
//! The in-process objc2/AppKit panel that used to take this click was removed
//! on 2026-12-20: its full control tree crashed the shell (9f9cc4ca) and it
//! was a second renderer for the same UI. There is no other fallback.
//!
//! Helper discovery: `GINNO_TRAY_PANEL_HELPER` → `<resource_dir>/resources/
//! ginno-tray-panel-helper` (where Tauri puts a `bundle.resources` entry;
//! nothing bundles it yet) → `crates/tray-panel-helper/target/{debug,release}/`
//! of a dev checkout (`make tray-panel-helper`). Nothing found → every click
//! falls back, at the cost of one `is_file` check.
//!
//! Known gaps (the helper protocol at PR #629 has no hook for them):
//! outside-click dismissal and Escape. The panel closes on the next tray
//! click or when a button action runs.

mod data;
mod helper;
mod protocol;

use serde::Deserialize;
use std::collections::HashSet;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread;

use tauri::Manager;

use data::{Fetch, UsageOverview};
use helper::{HelperError, Hooks, Outcome, RunePanel};
use protocol::{Action, Command, PanelData, RunStatus, RunningRow, SessionRow, Theme, Tokens};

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

const HELPER_NAME: &str = "ginno-tray-panel-helper";
/// Explicit binary override (dev / packaged builds that ship the helper
/// outside `bundle.resources`).
const HELPER_ENV: &str = "GINNO_TRAY_PANEL_HELPER";

#[derive(Debug, Deserialize)]
struct SessionWire {
    id: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    model: String,
    #[serde(default)]
    agent_id: String,
    #[serde(default)]
    updated: f64,
}
#[derive(Debug, Deserialize)]
struct RunningWire {
    #[serde(default)]
    sessions: Vec<RunningSessionWire>,
    #[serde(default)]
    tasks: Vec<RunningTaskWire>,
    #[serde(default)]
    waiting: Vec<WaitingWire>,
}
#[derive(Debug, Deserialize)]
struct WaitingWire {
    id: String,
}
#[derive(Debug, Deserialize)]
struct RunningSessionWire {
    id: String,
    #[serde(default)]
    title: String,
}
#[derive(Debug, Deserialize)]
struct TaskPageWire {
    #[serde(default)]
    tasks: Vec<TaskWire>,
}
#[derive(Debug, Deserialize)]
struct TaskWire {
    id: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    status: String,
}
#[derive(Debug, Deserialize)]
struct RunningTaskWire {
    id: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    command: String,
    #[serde(default)]
    status: String,
}

/// The one helper per shell process. Created lazily on the first tray click
/// (needs the app for `GINNO_HOME` / resource dir); `None` until then.
static PANEL: Mutex<Option<RunePanel>> = Mutex::new(None);
/// Latest status + token card. Kept outside `PANEL` so updates that arrive
/// before the first click (badge watcher, theme) are not lost, and resent in
/// full after every helper (re)start — the helper replaces its state with
/// whatever `data` carries.
static DATA: Mutex<PanelData> = Mutex::new(PanelData::EMPTY);

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

// ---- tray click ---------------------------------------------------------------

/// Tray left-click (main thread). The helper handshake can take seconds on a
/// cold start, so the work moves to a worker; the native-menu fallback is
/// safe from there too (`with_inner_tray_icon` hops to the main thread).
pub(crate) fn toggle(app: &tauri::AppHandle) {
    let worker = app.clone();
    let spawned = thread::Builder::new()
        .name("ginno-rune-panel-toggle".into())
        .spawn(move || toggle_off_main(&worker));
    if let Err(error) = spawned {
        shell_log(
            app,
            &format!("rune_panel worker thread failed ({error}) — showing the native tray menu"),
        );
        show_native_menu(app);
    }
}

/// `tray::install_tray`'s tray id (same literal as `tray_anim`); the
/// native-menu fallback looks the live tray up by it.
const TRAY_ID: &str = "ginno-tray";

/// What the shell does after a click reached (or failed to reach) the helper.
/// Kept pure so the fallback routing is unit-tested without a Tauri app.
#[derive(Debug, PartialEq, Eq)]
enum Step {
    /// The panel just opened: push today's usage, sessions and running rows.
    Refresh,
    /// The panel closed; nothing to push.
    Nothing,
    /// Helper unreachable (missing / failed start / dead): the tray's native
    /// NSMenu takes the click. The only fallback — never a second renderer.
    NativeMenu(HelperError),
}

fn plan(outcome: Outcome) -> Step {
    match outcome {
        Outcome::Rune { visible: true } => Step::Refresh,
        Outcome::Rune { visible: false } => Step::Nothing,
        Outcome::Fallback(error) => Step::NativeMenu(error),
    }
}

fn toggle_off_main(app: &tauri::AppHandle) {
    let hooks = hooks(app);
    let outcome = {
        let mut panel = lock(&PANEL);
        let panel = panel.get_or_insert_with(|| new_panel(app));
        panel.toggle(&hooks)
    };
    match plan(outcome) {
        Step::Refresh => {
            shell_log(app, "rune_panel opened");
            push_overview(app);
            push_sessions_and_running(app);
        }
        Step::Nothing => shell_log(app, "rune_panel closed"),
        Step::NativeMenu(error) => {
            shell_log(
                app,
                &format!("rune_panel unavailable ({error}) — showing the native tray menu"),
            );
            show_native_menu(app);
        }
    }
}

// ---- fallback: the tray's own NSMenu ------------------------------------------

/// Pop the tray's native NSMenu at the status item — the same menu a
/// right-click opens (floating window, main window, running tasks, pinned
/// sessions, quit), so every entry stays reachable without the helper.
///
/// `with_inner_tray_icon` runs the closure on the main thread and blocks until
/// it returns; `show_menu` is tray-icon's own left-click path (`setMenu` →
/// `performClick` → `setMenu(nil)`), whose nested tracking loop ends when the
/// menu is dismissed. `PANEL` is not held here (the toggle lock is released
/// before the fallback), so picking Quit → `stop` cannot deadlock. No tray
/// (install failed) is a logged no-op: the click just does nothing.
pub(crate) fn show_native_menu(app: &tauri::AppHandle) {
    let Some(tray) = app.tray_by_id(TRAY_ID) else {
        shell_log(app, "native tray menu skipped: tray not installed");
        return;
    };
    let shown = tray.with_inner_tray_icon(|inner| inner.show_menu());
    match shown {
        Ok(()) => shell_log(app, "native tray menu dismissed"),
        Err(error) => shell_log(app, &format!("native tray menu popup FAILED: {error}")),
    }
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

// ---- state pushes (never start a helper) --------------------------------------

/// Frontend theme report (`tray_panel_shell_set_theme` — the command name is
/// the frontend's wire contract, kept): running helper → recolour; never
/// starts one just for a skin.
pub(crate) fn set_theme(
    app: &tauri::AppHandle,
    preference: ThemePreference,
    system_is_light: bool,
) {
    send_quietly(app, &Command::Theme(theme_for(preference, system_is_light)));
}

/// Same decision table the frontend skins from: System follows the reported
/// appearance; the other three pass through by name (the helper has a
/// `pixel-desktop` palette since PR #630).
fn theme_for(preference: ThemePreference, system_is_light: bool) -> Theme {
    match preference {
        ThemePreference::Dark => Theme::Dark,
        ThemePreference::Light => Theme::Light,
        ThemePreference::PixelDesktop => Theme::PixelDesktop,
        ThemePreference::System if system_is_light => Theme::Light,
        ThemePreference::System => Theme::Dark,
    }
}

/// Badge watcher's running-turn count → the header status dot.
pub(crate) fn set_running(app: &tauri::AppHandle, running: i64) {
    let data = with_running(&lock(&DATA), running);
    send_quietly(app, &Command::Data(data));
}

fn with_running(data: &PanelData, running: i64) -> PanelData {
    PanelData {
        status: RunStatus::from_running(running),
        ..data.clone()
    }
}

fn push_sessions_and_running(app: &tauri::AppHandle) {
    let running = match data::get_json::<RunningWire>("/api/running") {
        Fetch::Ok(r) => {
            let waiting: HashSet<_> = r.waiting.iter().map(|x| x.id.as_str()).collect();
            let mut rows: Vec<RunningRow> = r
                .sessions
                .into_iter()
                .map(|x| RunningRow {
                    status: if waiting.contains(x.id.as_str()) {
                        "waiting"
                    } else {
                        "running"
                    }
                    .into(),
                    id: x.id,
                    title: x.title,
                    kind: "session".into(),
                })
                .chain(r.tasks.into_iter().map(|x| RunningRow {
                    id: x.id,
                    title: x.title,
                    kind: if x.command.is_empty() {
                        "task".into()
                    } else {
                        x.command
                    },
                    status: "running".into(),
                }))
                .collect();
            if let Fetch::Ok(page) =
                data::get_json::<TaskPageWire>("/api/tasks?status=done&limit=8")
            {
                rows.extend(
                    page.tasks
                        .into_iter()
                        .filter(|x| {
                            matches!(x.status.as_str(), "failed" | "failed_to_start" | "timeout")
                        })
                        .map(|x| RunningRow {
                            id: x.id,
                            title: x.title,
                            kind: "task".into(),
                            status: "failed".into(),
                        }),
                );
            }
            rows
        }
        Fetch::Unavailable => Vec::new(),
    };
    let running_ids: HashSet<&str> = running.iter().map(|x| x.id.as_str()).collect();
    let sessions = match data::get_json::<Vec<SessionWire>>("/api/sessions?project_slug=default") {
        Fetch::Ok(rows) => rows
            .into_iter()
            .take(20)
            .map(|x| SessionRow {
                status: if running_ids.contains(x.id.as_str()) {
                    "running".into()
                } else {
                    "idle".into()
                },
                id: x.id,
                title: x.title,
                model: x.model,
                agent: x.agent_id,
                updated: x.updated,
            })
            .collect(),
        Fetch::Unavailable => Vec::new(),
    };
    let next = {
        let current = lock(&DATA);
        PanelData {
            sessions,
            running,
            ..current.clone()
        }
    };
    *lock(&DATA) = next.clone();
    send_quietly(app, &Command::Data(next));
}

/// Today's tokens from `/api/usage/overview` (the `data` layer's 900 ms cap).
/// Runs on the toggle worker after `open`; "unavailable" keeps whatever the
/// helper already shows.
fn push_overview(app: &tauri::AppHandle) {
    let overview = match data::fetch_overview(1) {
        Fetch::Ok(overview) => overview,
        Fetch::Unavailable => {
            shell_log(app, "rune_panel usage overview unavailable");
            return;
        }
    };
    let data = with_overview(&lock(&DATA), &overview);
    send_quietly(app, &Command::Data(data));
}

fn with_overview(data: &PanelData, overview: &UsageOverview) -> PanelData {
    PanelData {
        tokens: Tokens {
            input: overview.today.input_tokens,
            output: overview.today.output_tokens,
            calls: overview.today.calls,
            // 0.0 is what an old sidecar reports for "unknown"; pass it
            // through unchanged so the card shows 0.00% rather than `—`.
            cache_hit_ratio: Some(overview.today.cache_hit_ratio),
        },
        ..data.clone()
    }
}

/// Theme/data go to a running helper only; a failure is logged, never a
/// fallback (there is nothing to show — the next click restarts it).
fn send_quietly(app: &tauri::AppHandle, command: &Command) {
    let sent = lock(&PANEL)
        .as_mut()
        .map(|panel| panel.send_if_running(command));
    if let Some(Err(error)) = sent {
        shell_log(
            app,
            &format!("rune_panel {} FAILED: {error}", command.name()),
        );
    }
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
/// 退出 = `tray-quit`. The panel closes first so the main window it brings
/// up is not covered by a status-level overlay.
fn perform_action(app: &tauri::AppHandle, action: Action) {
    shell_log(app, &format!("rune_panel action {action:?}"));
    close_quietly(app);
    match action {
        Action::Tasks => crate::notify::focus_and_open(app, "tasks-overview", ""),
        Action::MainWindow => {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.show();
                let _ = window.unminimize();
                let _ = window.set_focus();
                // Accessory → Regular：主窗回来了，Dock 图标也回来。
                crate::common::sync_dock_policy(app);
            }
        }
        Action::Session(session_id) => {
            crate::notify::focus_and_open(app, "session", &session_id);
        }
        Action::Task(task_id) => {
            crate::notify::focus_and_open(app, "bg-task", &task_id);
        }
        // Runs ExitRequested (quit gate) then Exit, which calls `stop` below —
        // identical to ⌘Q and the tray menu's Quit.
        Action::Quit => app.exit(0),
    }
}

fn close_quietly(app: &tauri::AppHandle) {
    let closed = lock(&PANEL).as_mut().map(RunePanel::close);
    if let Some(Err(error)) = closed {
        shell_log(app, &format!("rune_panel close FAILED: {error}"));
    }
}

// ---- lifecycle ----------------------------------------------------------------

/// App exit: kill the helper (the wire has no `quit` — exit is a button, and
/// the button is this app's `app.exit`) and remove the socket. Idempotent;
/// no helper → nothing to do.
pub(crate) fn stop(app: &tauri::AppHandle) {
    let stopped = lock(&PANEL).as_mut().and_then(RunePanel::stop);
    if let Some(pid) = stopped {
        shell_log(app, &format!("rune_panel helper pid={pid} stopped"));
    }
}

fn shell_log(app: &tauri::AppHandle, line: &str) {
    crate::common::shell_log(app, line);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn preference(name: &str) -> ThemePreference {
        ThemePreference::parse(name).unwrap()
    }

    #[test]
    fn theme_follows_preference_and_system_appearance() {
        assert_eq!(theme_for(preference("dark"), true), Theme::Dark);
        assert_eq!(theme_for(preference("dark"), false), Theme::Dark);
        assert_eq!(theme_for(preference("light"), false), Theme::Light);
        assert_eq!(
            theme_for(preference("pixel-desktop"), false),
            Theme::PixelDesktop
        );
        assert_eq!(theme_for(preference("system"), true), Theme::Light);
        assert_eq!(theme_for(preference("system"), false), Theme::Dark);
    }

    /// Status updates only touch the header; tokens already known survive.
    #[test]
    fn running_count_updates_status_and_keeps_tokens() {
        let mut base = PanelData::default();
        base.tokens.input = 11;
        let running = with_running(&base, 2);
        assert_eq!(running.status, RunStatus::Running);
        assert_eq!(running.tokens.input, 11);
        assert_eq!(with_running(&running, 0).status, RunStatus::Idle);
        // The data the helper shows comes from today's window, never totals.
        let overview: UsageOverview = serde_json::from_str(
            r#"{"today":{"input_tokens":1047116318,"output_tokens":3508888,"cache_read_tokens":1000000,"calls":7208,"cache_hit_ratio":0.9652},
                "totals":{"input_tokens":10058001218,"output_tokens":30436909,"calls":52796,"cache_hit_ratio":0.9632},
                "sessions_active":472}"#,
        )
        .unwrap();
        let updated = with_overview(&with_running(&base, 1), &overview);
        assert_eq!(updated.status, RunStatus::Running, "status is kept");
        assert_eq!(updated.tokens.input, 1_047_116_318);
        assert_eq!(updated.tokens.output, 3_508_888);
        assert_eq!(updated.tokens.calls, 7_208);
        assert_eq!(updated.tokens.cache_hit_ratio, Some(0.9652));
        // An old sidecar (no `today`) zeroes the card rather than lying.
        let old: UsageOverview =
            serde_json::from_str(r#"{"totals":{"input_tokens":120}}"#).unwrap();
        let updated = with_overview(&base, &old);
        assert_eq!(updated.tokens.input, 0);
        assert_eq!(updated.tokens.cache_hit_ratio, Some(0.0));
    }

    /// The frontend's four `THEME_OPTIONS` names parse; anything else is
    /// ignored by the command (no theme push, no panic).
    #[test]
    fn theme_preference_parses_the_frontend_names_only() {
        assert_eq!(
            ThemePreference::parse("system"),
            Some(ThemePreference::System)
        );
        assert_eq!(
            ThemePreference::parse("light"),
            Some(ThemePreference::Light)
        );
        assert_eq!(ThemePreference::parse("dark"), Some(ThemePreference::Dark));
        assert_eq!(
            ThemePreference::parse("pixel-desktop"),
            Some(ThemePreference::PixelDesktop)
        );
        for noise in ["", "SYSTEM", "pixel", "solarized"] {
            assert_eq!(ThemePreference::parse(noise), None, "{noise:?}");
        }
    }

    /// Every way the helper can be unreachable ends on the native tray menu —
    /// the single fallback. A visible helper either opens (data pushed) or
    /// closes (nothing pushed); nothing else is reachable from a click.
    #[test]
    fn every_helper_failure_routes_to_the_native_menu() {
        let errors = [
            HelperError::NotFound {
                binary: PathBuf::from("/nonexistent/ginno-tray-panel-helper"),
            },
            HelperError::Spawn {
                binary: PathBuf::from("/nonexistent/ginno-tray-panel-helper"),
                message: "exited during startup with exit status: 7".into(),
            },
            HelperError::StartupTimeout {
                socket: PathBuf::from("/tmp/never-opened.sock"),
            },
            HelperError::Send {
                command: "open",
                message: "err UnknownCmd(\"open\")".into(),
            },
        ];
        for error in errors {
            let expected = error.clone();
            assert_eq!(plan(Outcome::Fallback(error)), Step::NativeMenu(expected));
        }
        assert_eq!(plan(Outcome::Rune { visible: true }), Step::Refresh);
        assert_eq!(plan(Outcome::Rune { visible: false }), Step::Nothing);
    }
}
