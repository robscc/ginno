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
//! sidecar ──► /api/running, /api/sessions, /api/usage/overview ──► {"cmd":"data"} (summary only)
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

mod data;
mod helper;
mod protocol;

use std::path::PathBuf;
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread;

use tauri::Manager;

use data::Fetch;
use helper::{Hooks, Outcome, RunePanel};
use protocol::{
    Action, Command, DayTokens, ModelRow, PanelData, RowKind, RowState, RunStatus, RunningRow,
    SessionRow, Theme, Tokens,
};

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

/// The one helper per shell process. Created lazily on the first tray click
/// (needs the app for `GINNO_HOME` / resource dir); `None` until then.
static PANEL: Mutex<Option<RunePanel>> = Mutex::new(None);
/// Latest summary. Kept outside `PANEL` so updates that arrive before the
/// first click (badge watcher, theme) are not lost, and resent in full after
/// every helper (re)start — the helper replaces its state with whatever
/// `data` carries.
static DATA: Mutex<PanelData> = Mutex::new(PanelData::EMPTY);
/// Last theme report from the frontend; resent after a helper restart. Dark
/// until the webview reports (it does so when it applies its theme on load).
static THEME: Mutex<Option<(ThemePreference, bool)>> = Mutex::new(None);

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

// ---- tray click ---------------------------------------------------------------

/// Tray left-click (main thread). The helper handshake can take seconds on a
/// cold start, so the work moves to a worker.
pub(crate) fn toggle(app: &tauri::AppHandle) {
    let worker = app.clone();
    let spawned = thread::Builder::new()
        .name("ginno-rune-panel-toggle".into())
        .spawn(move || toggle_off_main(&worker));
    if let Err(error) = spawned {
        shell_log(
            app,
            &format!("rune_panel worker thread failed ({error}) — opening main window"),
        );
        open_main_window(app);
    }
}

fn toggle_off_main(app: &tauri::AppHandle) {
    let hooks = hooks(app);
    let outcome = {
        let mut panel = lock(&PANEL);
        let panel = panel.get_or_insert_with(|| new_panel(app));
        panel.toggle(&hooks)
    };
    match outcome {
        Outcome::Rune { visible: true } => {
            shell_log(app, "rune_panel opened");
            // A fresh overlay starts with default state: skin, language and
            // data are all resent so it never shows a default-coloured empty panel.
            sync_theme(app);
            send_quietly(
                app,
                &Command::Lang(protocol::Locale::from_shell_lang(
                    crate::shell_ui::shell_lang(app),
                )),
            );
            refresh_data(app);
        }
        Outcome::Rune { visible: false } => shell_log(app, "rune_panel closed"),
        Outcome::Fallback(error) => {
            shell_log(
                app,
                &format!("rune_panel unavailable ({error}) — opening main window (build it: make tray-panel-helper)"),
            );
            open_main_window(app);
        }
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
    app: &tauri::AppHandle,
    preference: ThemePreference,
    system_is_light: bool,
) {
    *lock(&THEME) = Some((preference, system_is_light));
    send_quietly(app, &Command::Theme(theme_for(preference, system_is_light)));
}

/// Resend the last reported theme (after a helper restart). Dark until the
/// webview has reported once.
fn sync_theme(app: &tauri::AppHandle) {
    let theme = lock(&THEME)
        .map(|(p, light)| theme_for(p, light))
        .unwrap_or(Theme::Dark);
    send_quietly(app, &Command::Theme(theme));
}

/// Badge watcher's running-turn count (every 5 s). While the panel is on
/// screen this is also the refresh heartbeat: the rows and usage card follow
/// the sidecar without the panel doing any polling of its own.
pub(crate) fn set_running(app: &tauri::AppHandle, running: i64) {
    if is_visible() {
        refresh_data(app);
        return;
    }
    let next = with_running(&lock(&DATA), running);
    *lock(&DATA) = next.clone();
    send_quietly(app, &Command::Data(next));
}

/// Status from the badge count only when no rows are known: with rows, the
/// `/api/running` report (which also knows `waiting`) is the better source.
fn with_running(data: &PanelData, running: i64) -> PanelData {
    let status = if data.running.is_empty() {
        RunStatus::from_running(running)
    } else {
        data.status
    };
    PanelData {
        status,
        ..data.clone()
    }
}

/// Whether the panel is on screen (shell-side mirror).
pub(crate) fn is_visible() -> bool {
    lock(&PANEL).as_ref().is_some_and(RunePanel::is_visible)
}

/// Pull the three sidecar summaries and push one `data` command. Sidecar
/// unreachable → `failed` with no rows (the panel shows an offline notice);
/// each of the three fetches degrades on its own.
fn refresh_data(app: &tauri::AppHandle) {
    let next = build_data(
        data::get_json::<data::RunningWork>("/api/running"),
        data::get_json::<Vec<data::SessionMeta>>(&format!(
            "/api/sessions?project_slug={PROJECT_SLUG}"
        )),
        data::fetch_overview(USAGE_DAYS),
    );
    if next.status == RunStatus::Failed {
        shell_log(app, "rune_panel sidecar unreachable — panel shows offline");
    }
    *lock(&DATA) = next.clone();
    send_quietly(app, &Command::Data(next));
}

/// Pure: the three fetch results → one payload. Exposed to tests with
/// `Fetch` values so every degradation path is deterministic.
fn build_data(
    running: Fetch<data::RunningWork>,
    sessions: Fetch<Vec<data::SessionMeta>>,
    overview: Fetch<data::UsageOverview>,
) -> PanelData {
    let mut next = PanelData::default();
    // Rows: waiting sessions first (the user is being waited on), then live
    // turns, then background commands. Titles come from the session list
    // where the running report has none.
    let session_title = |id: &str, list: &Vec<data::SessionMeta>| -> String {
        list.iter()
            .find(|s| s.id == id)
            .map(|s| s.title.clone())
            .unwrap_or_default()
    };
    let session_titles = match &sessions {
        Fetch::Ok(list) => list.clone(),
        Fetch::Unavailable => Vec::new(),
    };
    let scheduled_run_id = |id: &str, list: &Vec<data::SessionMeta>| -> Option<String> {
        list.iter()
            .find(|s| s.id == id && s.kind == "scheduled")
            .and_then(|s| s.schedule_run_id.clone())
    };
    match running {
        Fetch::Ok(work) => {
            next.status = RunStatus::from_work(&work);
            let mut rows: Vec<RunningRow> = Vec::new();
            let mut push = |id: &str, title: String, kind: RowKind, state: RowState| {
                if !id.is_empty() && !rows.iter().any(|r| r.id == id) {
                    rows.push(RunningRow {
                        id: id.to_owned(),
                        title,
                        kind,
                        state,
                        open_id: (kind == RowKind::Session)
                            .then(|| scheduled_run_id(id, &session_titles))
                            .flatten(),
                    });
                }
            };
            for w in &work.waiting {
                let title = session_title(&w.id, &session_titles);
                push(&w.id, title, RowKind::Session, RowState::Waiting);
            }
            for s in &work.sessions {
                let mut title = s.title.clone();
                if title.trim().is_empty() {
                    title = session_title(&s.id, &session_titles);
                }
                push(&s.id, title, RowKind::Session, RowState::Running);
            }
            for t in &work.tasks {
                let title = if t.title.trim().is_empty() {
                    t.command.clone()
                } else {
                    t.title.clone()
                };
                push(&t.id, title, RowKind::Task, RowState::Running);
            }
            next.running = rows;
        }
        Fetch::Unavailable => {
            next.status = RunStatus::Failed;
        }
    }
    // Recent sessions: newest first, archived hidden.
    if let Fetch::Ok(list) = &sessions {
        let mut recent: Vec<&data::SessionMeta> = list
            .iter()
            .filter(|s| !s.archived && !s.id.is_empty())
            .collect();
        recent.sort_by(|a, b| {
            b.updated
                .partial_cmp(&a.updated)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        next.sessions = recent
            .into_iter()
            .take(MAX_SESSIONS)
            .map(|s| SessionRow {
                id: s.id.clone(),
                title: s.title.clone(),
                status: s.kind.clone(),
                model: s.model.clone(),
                agent: s.agent_id.clone().unwrap_or_default(),
                updated: s.updated,
                schedule_run_id: (s.kind == "scheduled")
                    .then(|| s.schedule_run_id.clone())
                    .flatten(),
            })
            .collect();
    }
    // Usage: today's card, the trailing 7 days, the top models.
    if let Fetch::Ok(o) = overview {
        next.tokens = Tokens {
            input: o.today.input_tokens,
            output: o.today.output_tokens,
            calls: o.today.calls,
            // 0.0 is what an old sidecar reports for "unknown"; pass it
            // through unchanged (the card shows 0%).
            cache_hit_ratio: Some(o.today.cache_hit_ratio),
            daily: o
                .daily
                .iter()
                .rev()
                .take(7)
                .map(|d| DayTokens {
                    date: d.date.clone(),
                    input: d.totals.input_tokens,
                    output: d.totals.output_tokens,
                    calls: d.totals.calls,
                })
                .collect::<Vec<_>>()
                .into_iter()
                .rev()
                .collect(),
        };
        next.models = o
            .models
            .iter()
            .filter(|m| m.total() > 0)
            .take(MAX_MODELS)
            .map(|m| ModelRow {
                provider: m.provider.clone(),
                model: m.model.clone(),
                input: m.totals.input_tokens,
                output: m.totals.output_tokens,
                calls: m.totals.calls,
            })
            .collect();
    }
    next
}

/// Theme/lang/data go to a running helper only; a failure is logged, never a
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
/// 会话 = 置顶会话的 `__ginnoOpenSession` 桥, 退出 = `tray-quit`. The panel
/// closes first so the main window it brings up is not covered by a
/// status-level overlay.
fn perform_action(app: &tauri::AppHandle, action: Action) {
    shell_log(app, &format!("rune_panel action {action:?}"));
    match action {
        Action::Dismiss => mark_hidden(app),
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

fn close_quietly(app: &tauri::AppHandle) {
    let closed = lock(&PANEL).as_mut().map(RunePanel::close);
    if let Some(Err(error)) = closed {
        shell_log(app, &format!("rune_panel close FAILED: {error}"));
    }
}

/// The overlay hid itself (Escape): the screen is already right, only the
/// shell's mirror needs to follow — no `close` on the wire.
fn mark_hidden(app: &tauri::AppHandle) {
    if let Some(panel) = lock(&PANEL).as_mut() {
        panel.mark_hidden();
    }
    let _ = app;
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
    use data::{
        DailyUsage, ModelUsage, RunningSession, RunningTask, RunningWork, SessionMeta,
        UsageOverview, UsageTotals, WaitingSession,
    };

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
        assert_eq!(
            theme_for(preference("pixel-desktop"), true),
            Theme::PixelDesktop,
            "pixel is a light base whatever the system says"
        );
        assert_eq!(theme_for(preference("system"), true), Theme::Light);
        assert_eq!(theme_for(preference("system"), false), Theme::Dark);
        assert_eq!(ThemePreference::parse("neon"), None);
    }

    fn work() -> RunningWork {
        RunningWork {
            sessions: vec![
                RunningSession {
                    id: "s1".into(),
                    title: "".into(),
                },
                RunningSession {
                    id: "s2".into(),
                    title: "Live".into(),
                },
            ],
            tasks: vec![
                RunningTask {
                    id: "t1".into(),
                    title: "".into(),
                    command: "pnpm test".into(),
                },
                RunningTask {
                    id: "t2".into(),
                    title: "Build".into(),
                    command: "make".into(),
                },
            ],
            waiting: vec![
                WaitingSession {
                    id: "s2".into(),
                    kind: "user_question".into(),
                },
                WaitingSession {
                    id: "s1".into(),
                    kind: "tool_decision".into(),
                },
            ],
            compacting: Vec::new(),
        }
    }

    fn sessions() -> Vec<SessionMeta> {
        vec![
            SessionMeta {
                id: "s1".into(),
                title: "Old".into(),
                updated: 10.0,
                archived: false,
                ..SessionMeta::default()
            },
            SessionMeta {
                id: "s2".into(),
                title: "Live".into(),
                updated: 30.0,
                archived: false,
                ..SessionMeta::default()
            },
            SessionMeta {
                id: "s3".into(),
                title: "Archived".into(),
                updated: 99.0,
                archived: true,
                ..SessionMeta::default()
            },
            SessionMeta {
                id: "".into(),
                title: "No id".into(),
                updated: 99.0,
                archived: false,
                ..SessionMeta::default()
            },
            SessionMeta {
                id: "s4".into(),
                title: "Newest".into(),
                updated: 50.0,
                archived: false,
                ..SessionMeta::default()
            },
        ]
    }

    fn overview() -> UsageOverview {
        UsageOverview {
            today: UsageTotals {
                input_tokens: 1_047_116_318,
                output_tokens: 3_508_888,
                calls: 7_208,
                cache_hit_ratio: 0.9652,
                ..UsageTotals::default()
            },
            daily: (0..9)
                .map(|i| DailyUsage {
                    date: format!("2026-12-{:02}", 12 + i),
                    totals: UsageTotals {
                        input_tokens: i * 100,
                        output_tokens: 1,
                        calls: i as u64,
                        ..UsageTotals::default()
                    },
                })
                .collect(),
            models: vec![
                ModelUsage {
                    provider: "p".into(),
                    model: "big".into(),
                    totals: UsageTotals {
                        input_tokens: 900,
                        output_tokens: 100,
                        calls: 9,
                        ..UsageTotals::default()
                    },
                    ..ModelUsage::default()
                },
                ModelUsage {
                    provider: "p".into(),
                    model: "zero".into(),
                    totals: UsageTotals::default(),
                    ..ModelUsage::default()
                },
                ModelUsage {
                    provider: "p".into(),
                    model: "mid".into(),
                    totals: UsageTotals {
                        input_tokens: 50,
                        output_tokens: 50,
                        calls: 1,
                        ..UsageTotals::default()
                    },
                    ..ModelUsage::default()
                },
                ModelUsage {
                    provider: "p".into(),
                    model: "small".into(),
                    totals: UsageTotals {
                        input_tokens: 5,
                        output_tokens: 5,
                        calls: 1,
                        ..UsageTotals::default()
                    },
                    ..ModelUsage::default()
                },
            ],
            ..UsageOverview::default()
        }
    }

    /// Status only touches the header when no rows are known; tokens survive.
    #[test]
    fn running_count_updates_status_only_without_rows() {
        let base = PanelData {
            tokens: Tokens {
                input: 11,
                ..Tokens::default()
            },
            ..PanelData::default()
        };
        let running = with_running(&base, 2);
        assert_eq!(running.status, RunStatus::Running);
        assert_eq!(running.tokens.input, 11);
        assert_eq!(with_running(&running, 0).status, RunStatus::Idle);
        let with_rows = PanelData {
            status: RunStatus::Waiting,
            running: vec![RunningRow {
                id: "x".into(),
                ..RunningRow::default()
            }],
            ..PanelData::default()
        };
        assert_eq!(
            with_running(&with_rows, 0).status,
            RunStatus::Waiting,
            "rows are the better source"
        );
    }

    /// The full payload: waiting rows first (deduped against live turns),
    /// titles borrowed from the session list, tasks titled by command when
    /// blank, recent sessions newest-first without archived/empty ids, the
    /// trailing 7 days in order, the top models without zero rows.
    #[test]
    fn build_data_shapes_the_full_payload() {
        let d = build_data(
            Fetch::Ok(work()),
            Fetch::Ok(sessions()),
            Fetch::Ok(overview()),
        );
        assert_eq!(d.status, RunStatus::Waiting);
        let ids: Vec<&str> = d.running.iter().map(|r| r.id.as_str()).collect();
        assert_eq!(
            ids,
            vec!["s2", "s1", "t1", "t2"],
            "waiting first, then turns, then tasks; no duplicates"
        );
        assert_eq!(d.running[0].state, RowState::Waiting);
        assert_eq!(
            d.running[0].title, "Live",
            "title borrowed from the session list"
        );
        assert_eq!(
            d.running[1].title, "Old",
            "blank running title filled from the session list"
        );
        assert_eq!(
            d.running[2].title, "pnpm test",
            "task without a title shows its command"
        );
        assert_eq!(d.running[2].kind, RowKind::Task);
        assert_eq!(d.running[3].title, "Build");
        let sids: Vec<&str> = d.sessions.iter().map(|s| s.id.as_str()).collect();
        assert_eq!(
            sids,
            vec!["s4", "s2", "s1"],
            "newest first, archived and id-less rows dropped"
        );
        assert_eq!(
            d.tokens.input, 1_047_116_318,
            "today's window, never totals"
        );
        assert_eq!(d.tokens.cache_hit_ratio, Some(0.9652));
        let dates: Vec<&str> = d.tokens.daily.iter().map(|x| x.date.as_str()).collect();
        assert_eq!(
            dates,
            vec![
                "2026-12-14",
                "2026-12-15",
                "2026-12-16",
                "2026-12-17",
                "2026-12-18",
                "2026-12-19",
                "2026-12-20"
            ],
            "last 7 days, oldest first"
        );
        let models: Vec<&str> = d.models.iter().map(|m| m.model.as_str()).collect();
        assert_eq!(
            models,
            vec!["big", "mid", "small"],
            "zero-token models dropped, at most three"
        );
    }

    /// Sidecar down → `failed`, no rows, nothing else invented.
    #[test]
    fn build_data_reports_offline_instead_of_stale_rows() {
        let d = build_data(Fetch::Unavailable, Fetch::Unavailable, Fetch::Unavailable);
        assert_eq!(d.status, RunStatus::Failed);
        assert!(d.running.is_empty() && d.sessions.is_empty() && d.models.is_empty());
        assert_eq!(d.tokens, Tokens::default());
        // Running report present but the list and usage unreachable: rows
        // still show with their own titles; usage card is zeroed.
        let d = build_data(Fetch::Ok(work()), Fetch::Unavailable, Fetch::Unavailable);
        assert_eq!(d.status, RunStatus::Waiting);
        assert_eq!(d.running[1].title, "", "nothing to borrow from: id shows");
        assert!(d.sessions.is_empty());
        assert_eq!(d.tokens, Tokens::default());
    }

    /// An old sidecar without `daily` / `models` keeps the card working.
    #[test]
    fn build_data_with_an_old_overview() {
        let old = UsageOverview {
            today: UsageTotals {
                input_tokens: 120,
                ..UsageTotals::default()
            },
            ..UsageOverview::default()
        };
        let d = build_data(Fetch::Unavailable, Fetch::Unavailable, Fetch::Ok(old));
        assert_eq!(d.tokens.input, 120);
        assert!(d.tokens.daily.is_empty() && d.models.is_empty());
    }
}
