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
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, OnceLock};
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

// ---- bounded helper command actor ---------------------------------------------

#[derive(Default)]
struct Jobs {
    /// Latest desired visibility (true=open, false=close). A new tray click
    /// overwrites an unprocessed one, so rapid clicks converge.
    desired: Option<bool>,
    /// Hide the mirror because the overlay dismissed itself (no wire close).
    dismiss: bool,
    /// Resend theme + language + cached data to a running helper only.
    sync: bool,
    /// New data payload to push to a running helper only.
    data: Option<PanelData>,
}

#[derive(Default)]
struct PanelInner {
    jobs: Jobs,
    /// Last desired visibility not yet acknowledged by the actor.
    desired: Option<bool>,
}

struct PanelScheduler {
    inner: Mutex<PanelInner>,
    cv: Condvar,
    stopped: Box<dyn Fn() -> bool + Send + Sync>,
}

impl PanelScheduler {
    fn request_toggle(&self) {
        let mut inner = lock(&self.inner);
        let current = inner
            .desired
            .unwrap_or_else(|| VISIBLE.load(Ordering::SeqCst));
        let next = !current;
        inner.desired = Some(next);
        inner.jobs.desired = Some(next);
        self.cv.notify_all();
    }

    fn request_close(&self) {
        let mut inner = lock(&self.inner);
        inner.desired = Some(false);
        inner.jobs.desired = Some(false);
        self.cv.notify_all();
    }

    fn request_dismiss(&self) {
        let mut inner = lock(&self.inner);
        inner.desired = None;
        inner.jobs.dismiss = true;
        self.cv.notify_all();
    }

    fn request_sync(&self) {
        let mut inner = lock(&self.inner);
        inner.jobs.sync = true;
        self.cv.notify_all();
    }

    fn request_data(&self, data: PanelData) {
        let mut inner = lock(&self.inner);
        inner.jobs.data = Some(data);
        self.cv.notify_all();
    }

    fn desired_now(&self) -> Option<bool> {
        lock(&self.inner).desired
    }

    /// Acknowledge the desired value the actor finished acting on, unless a
    /// newer click replaced it while the actor was busy.
    fn ack_desired(&self, value: bool) {
        let mut inner = lock(&self.inner);
        if inner.desired == Some(value) {
            inner.desired = None;
        }
    }

    fn wake(&self) {
        self.cv.notify_all();
    }

    /// Wait for at least one job (or exit). Returns None when stopped.
    fn wait_jobs(&self) -> Option<Jobs> {
        let mut inner = lock(&self.inner);
        loop {
            if (self.stopped)() {
                return None;
            }
            let pending = inner.jobs.desired.is_some()
                || inner.jobs.dismiss
                || inner.jobs.sync
                || inner.jobs.data.is_some();
            if pending {
                return Some(std::mem::take(&mut inner.jobs));
            }
            inner = self
                .cv
                .wait(inner)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
        }
    }
}

/// Owns the Rune helper and applies coalesced jobs off the main thread.
/// Every callback is injected so tests can drive it with a fake helper and
/// assert on blocking/fallback without Tauri.
struct Actor {
    panel: Option<RunePanel>,
    make_panel: Box<dyn FnMut() -> RunePanel>,
    hooks: Hooks,
    on_visible: Box<dyn Fn(bool)>,
    on_fallback: Box<dyn Fn()>,
    on_refresh: Box<dyn Fn()>,
    cached: Box<dyn Fn() -> PanelData>,
    theme: Box<dyn Fn() -> Theme>,
    lang: Box<dyn Fn() -> protocol::Locale>,
    desired_now: Box<dyn Fn() -> Option<bool>>,
    ack_desired: Box<dyn Fn(bool)>,
    stopped: Box<dyn Fn() -> bool>,
    log: Box<dyn Fn(&str)>,
    visible: bool,
}

impl Actor {
    fn ensure_panel(&mut self) -> &mut RunePanel {
        if self.panel.is_none() {
            self.panel = Some((self.make_panel)());
        }
        self.panel.as_mut().expect("panel was just created")
    }

    fn send_state(&mut self, include_data: bool) {
        let theme = (self.theme)();
        let lang = (self.lang)();
        let data = (self.cached)();
        if let Some(panel) = self.panel.as_mut() {
            let mut commands = vec![Command::Theme(theme), Command::Lang(lang)];
            // Hidden panels do not need data pushes: the next open resends
            // the cached payload, and skipping keeps the actor free to close.
            if include_data && self.visible {
                commands.push(Command::Data(data));
            }
            for command in commands {
                if let Err(error) = panel.send_if_running(&command) {
                    (self.log)(&format!("{} FAILED: {error}", command.name()));
                }
            }
        }
    }

    fn open(&mut self) {
        if (self.stopped)() {
            return;
        }
        let hooks = Hooks {
            action: Arc::clone(&self.hooks.action),
            log: Arc::clone(&self.hooks.log),
        };
        let outcome = self.ensure_panel().open(&hooks);
        match outcome {
            Outcome::Rune { visible: true } => {
                self.visible = true;
                (self.on_visible)(true);
                (self.log)("opened");
                // Fresh overlay starts with default state: resend skin,
                // language and the last successful data before refreshing.
                self.send_state(true);
                (self.on_refresh)();
            }
            Outcome::Rune { visible: false } => {
                self.visible = false;
                (self.on_visible)(false);
            }
            Outcome::Fallback(error) => {
                self.visible = false;
                (self.on_visible)(false);
                if (self.stopped)() {
                    (self.log)(&format!("unavailable during exit ({error})"));
                    return;
                }
                // A click that arrived while a slow start was in flight and
                // asked to close again must not pop the main window.
                if (self.desired_now)() == Some(false) {
                    (self.log)(&format!("unavailable ({error}), superseded by close"));
                    return;
                }
                (self.log)(&format!("unavailable ({error}) — opening main window"));
                (self.on_fallback)();
            }
        }
    }

    fn close(&mut self) {
        if let Some(panel) = self.panel.as_mut() {
            if let Err(error) = panel.close() {
                (self.log)(&format!("close FAILED: {error}"));
            }
        }
        self.visible = false;
        (self.on_visible)(false);
    }

    fn apply(&mut self, jobs: Jobs) {
        if jobs.dismiss {
            if let Some(panel) = self.panel.as_mut() {
                panel.mark_hidden();
            }
            self.visible = false;
            (self.on_visible)(false);
        }
        // Visibility first: a pending close/open must never queue behind a
        // theme or data push on the actor thread.
        if let Some(desired) = jobs.desired {
            if desired {
                self.open();
                // Rapid clicks while the helper was starting: honour the
                // latest desired state instead of leaving the panel open.
                if (self.desired_now)() == Some(false) {
                    self.close();
                    (self.ack_desired)(false);
                    return;
                }
            } else {
                self.close();
            }
            (self.ack_desired)(desired);
        }
        if jobs.sync {
            self.send_state(false);
        }
        if let Some(data) = jobs.data {
            // Drop stale data pushes if a close is already desired or the
            // panel is hidden; otherwise push to the running helper only.
            if self.visible && (self.desired_now)() != Some(false) {
                if let Some(panel) = self.panel.as_mut() {
                    if let Err(error) = panel.send_if_running(&Command::Data(data)) {
                        (self.log)(&format!("data FAILED: {error}"));
                    }
                }
            }
        }
    }
}

fn panel_scheduler(app: &tauri::AppHandle) -> Arc<PanelScheduler> {
    let scheduler = SCHEDULER.get_or_init(|| {
        let sched = Arc::new(PanelScheduler {
            inner: Mutex::new(PanelInner::default()),
            cv: Condvar::new(),
            stopped: Box::new(|| STOPPED.load(Ordering::SeqCst)),
        });
        let worker_sched = Arc::clone(&sched);
        let worker_app = app.clone();
        if let Err(error) = thread::Builder::new()
            .name("ginno-rune-panel-actor".into())
            .spawn(move || panel_worker(worker_app, worker_sched))
        {
            shell_log(app, &format!("rune_panel actor thread failed: {error}"));
        }
        sched
    });
    Arc::clone(scheduler)
}

fn panel_worker(app: tauri::AppHandle, sched: Arc<PanelScheduler>) {
    let panel_app = app.clone();
    let log_app = app.clone();
    let fallback_app = app.clone();
    let refresh_app = app.clone();
    let actor_sched = Arc::clone(&sched);
    let ack_sched = Arc::clone(&sched);
    let mut actor = Actor {
        panel: None,
        make_panel: Box::new(move || register_panel(&panel_app)),
        hooks: hooks(&app),
        on_visible: Box::new(|visible| VISIBLE.store(visible, Ordering::SeqCst)),
        on_fallback: Box::new(move || open_main_window(&fallback_app)),
        on_refresh: Box::new(move || refresh_data(&refresh_app)),
        cached: Box::new(|| lock(&DATA).clone()),
        theme: Box::new(|| {
            lock(&THEME)
                .map(|(p, light)| theme_for(p, light))
                .unwrap_or(Theme::Dark)
        }),
        lang: Box::new({
            let app = app.clone();
            move || protocol::Locale::from_shell_lang(crate::shell_ui::shell_lang(&app))
        }),
        desired_now: Box::new(move || actor_sched.desired_now()),
        ack_desired: Box::new(move |v| ack_sched.ack_desired(v)),
        stopped: Box::new(|| STOPPED.load(Ordering::SeqCst)),
        log: Box::new(move |line| shell_log(&log_app, &format!("rune_panel {line}"))),
        visible: false,
    };
    while let Some(jobs) = sched.wait_jobs() {
        actor.apply(jobs);
    }
    // Exit: the StopHandle already killed the child; drop any half state.
    if let Some(panel) = actor.panel.as_mut() {
        panel.stop();
    }
}

/// Create the RunePanel and register its exit handle atomically with respect
/// to `stop`: either stop sees the handle and kills it, or the panel observes
/// STOPPED and refuses to spawn.
fn register_panel(app: &tauri::AppHandle) -> RunePanel {
    let mut slot = lock(&STOP_HANDLE);
    let panel = new_panel(app);
    if STOPPED.load(Ordering::SeqCst) {
        // No child yet; mark stopping so `open` cannot spawn one.
        let mut panel = panel;
        panel.stop();
        return panel;
    }
    *slot = Some(panel.stop_handle());
    panel
}

// ---- single-flight refresh worker --------------------------------------------

struct FetchSet {
    running: Fetch<data::RunningWork>,
    sessions: Fetch<Vec<data::SessionMeta>>,
    overview: Fetch<data::UsageOverview>,
}

fn fetch_all() -> FetchSet {
    FetchSet {
        running: data::get_json::<data::RunningWork>("/api/running"),
        sessions: data::fetch_sessions(PROJECT_SLUG),
        overview: data::fetch_overview(USAGE_DAYS),
    }
}

/// Last good value of each section plus the merge rule that turns a fetch
/// result into a panel payload: failures keep the old value and mark the
/// payload stale; a section that never succeeded stays empty.
#[derive(Default)]
struct Cache {
    running: Option<data::RunningWork>,
    sessions: Option<Vec<data::SessionMeta>>,
    overview: Option<data::UsageOverview>,
}

impl Cache {
    fn merge(&mut self, set: FetchSet) -> PanelData {
        let mut failed = false;
        match set.running {
            Fetch::Ok(v) => self.running = Some(v),
            Fetch::Unavailable => failed = true,
        }
        match set.sessions {
            Fetch::Ok(v) => self.sessions = Some(v),
            Fetch::Unavailable => failed = true,
        }
        match set.overview {
            Fetch::Ok(v) => self.overview = Some(v),
            Fetch::Unavailable => failed = true,
        }
        let has_cached =
            self.running.is_some() || self.sessions.is_some() || self.overview.is_some();
        let mut out = build_data(
            match self.running.clone() {
                Some(v) => Fetch::Ok(v),
                None => Fetch::Unavailable,
            },
            match self.sessions.clone() {
                Some(v) => Fetch::Ok(v),
                None => Fetch::Unavailable,
            },
            match self.overview.clone() {
                Some(v) => Fetch::Ok(v),
                None => Fetch::Unavailable,
            },
        );
        out.stale = failed && has_cached;
        out
    }
}

#[derive(Default)]
struct RefreshInner {
    wanted: bool,
    in_flight: bool,
}

type FetchFn = Box<dyn Fn() -> FetchSet + Send + Sync>;
type PublishFn = Box<dyn Fn(PanelData) + Send + Sync>;

struct RefreshScheduler {
    inner: Mutex<RefreshInner>,
    cv: Condvar,
    fetch: FetchFn,
    publish: PublishFn,
    visible: Box<dyn Fn() -> bool + Send + Sync>,
    stopped: Box<dyn Fn() -> bool + Send + Sync>,
}

impl RefreshScheduler {
    /// Request a refresh. Hidden panels drop the request; a request that
    /// arrives while a fetch is in flight only sets the one pending flag.
    fn request(&self) {
        if (self.stopped)() || !(self.visible)() {
            return;
        }
        let mut inner = lock(&self.inner);
        inner.wanted = true;
        self.cv.notify_all();
    }

    fn wake(&self) {
        self.cv.notify_all();
    }

    fn run(&self) {
        let mut cache = Cache::default();
        loop {
            {
                let mut inner = lock(&self.inner);
                loop {
                    if (self.stopped)() {
                        return;
                    }
                    if !(self.visible)() {
                        inner.wanted = false;
                    }
                    if inner.wanted {
                        inner.wanted = false;
                        inner.in_flight = true;
                        break;
                    }
                    inner = self
                        .cv
                        .wait(inner)
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                }
            }
            let set = (self.fetch)();
            let data = cache.merge(set);
            let visible = (self.visible)();
            {
                let mut inner = lock(&self.inner);
                inner.in_flight = false;
            }
            // A hidden panel keeps its cache but publishes nothing; the next
            // open sends the cached payload and requests a fresh fetch.
            if visible && !(self.stopped)() {
                (self.publish)(data);
            }
        }
    }
}

fn refresh_scheduler(app: &tauri::AppHandle) -> Arc<RefreshScheduler> {
    let scheduler = REFRESH.get_or_init(|| {
        let sched = Arc::new(RefreshScheduler {
            inner: Mutex::new(RefreshInner::default()),
            cv: Condvar::new(),
            fetch: Box::new(fetch_all),
            publish: Box::new(publish_data),
            visible: Box::new(|| VISIBLE.load(Ordering::SeqCst)),
            stopped: Box::new(|| STOPPED.load(Ordering::SeqCst)),
        });
        let worker = Arc::clone(&sched);
        if let Err(error) = thread::Builder::new()
            .name("ginno-rune-panel-refresh".into())
            .spawn(move || worker.run())
        {
            shell_log(app, &format!("rune_panel refresh thread failed: {error}"));
        }
        sched
    });
    Arc::clone(scheduler)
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

/// Badge watcher's running-turn count (every 5 s). While the panel is on
/// screen this is the refresh heartbeat; hidden panels never issue requests.
pub(crate) fn set_running(app: &tauri::AppHandle, running: i64) {
    if STOPPED.load(Ordering::SeqCst) {
        return;
    }
    if is_visible() {
        refresh_data(app);
        return;
    }
    let next = with_running(&lock(&DATA), running);
    *lock(&DATA) = next.clone();
    if let Some(sched) = SCHEDULER.get() {
        sched.request_data(next);
    }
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

    // ---- scheduling, refresh coalescing and exit safety -----------------------

    struct FakeSocket {
        lines: Arc<Mutex<Vec<String>>>,
    }

    impl FakeSocket {
        fn serve(path: &std::path::Path, open_delay: std::time::Duration) -> Self {
            let listener = std::os::unix::net::UnixListener::bind(path).unwrap();
            let lines = Arc::new(Mutex::new(Vec::new()));
            let sink = Arc::clone(&lines);
            thread::spawn(move || {
                for stream in listener.incoming() {
                    let Ok(mut stream) = stream else { break };
                    let mut line = String::new();
                    let _ = std::io::BufRead::read_line(
                        &mut std::io::BufReader::new(stream.try_clone().unwrap()),
                        &mut line,
                    );
                    if line.trim().is_empty() {
                        continue;
                    }
                    sink.lock().unwrap().push(line.trim().to_string());
                    if line.contains("\"open\"") {
                        thread::sleep(open_delay);
                    }
                    let _ = std::io::Write::write_all(&mut stream, b"ok\n");
                }
            });
            Self { lines }
        }

        fn lines(&self) -> Vec<String> {
            self.lines.lock().unwrap().clone()
        }
    }

    fn fake_spawner() -> helper::Spawner {
        Box::new(|_cmd| {
            std::process::Command::new("/bin/sh")
                .arg("-c")
                .arg("exec sleep 30")
                .spawn()
        })
    }

    fn wait_until(mut cond: impl FnMut() -> bool, budget: std::time::Duration) -> bool {
        let deadline = std::time::Instant::now() + budget;
        while std::time::Instant::now() < deadline {
            if cond() {
                return true;
            }
            thread::sleep(std::time::Duration::from_millis(5));
        }
        cond()
    }

    #[test]
    fn cache_keeps_last_good_data_marks_stale_and_recovers() {
        let mut cache = Cache::default();
        // First load, all three fail: offline, not "stale" (nothing to show).
        let first = cache.merge(FetchSet {
            running: Fetch::Unavailable,
            sessions: Fetch::Unavailable,
            overview: Fetch::Unavailable,
        });
        assert_eq!(first.status, RunStatus::Failed);
        assert!(!first.stale, "no cached data to call stale");

        // Partial first load: running works, the other two fail.
        let partial = cache.merge(FetchSet {
            running: Fetch::Ok(work()),
            sessions: Fetch::Unavailable,
            overview: Fetch::Unavailable,
        });
        assert!(partial.stale, "sessions/usage failed on first load");
        assert!(!partial.running.is_empty());
        assert!(partial.sessions.is_empty());
        assert_eq!(partial.tokens, Tokens::default());

        // Full success clears stale.
        let full = cache.merge(FetchSet {
            running: Fetch::Ok(work()),
            sessions: Fetch::Ok(sessions()),
            overview: Fetch::Ok(overview()),
        });
        assert!(!full.stale);
        assert_eq!(full.sessions.len(), 3);
        assert_eq!(full.tokens.input, 1_047_116_318);

        // All endpoints fail afterwards: cached rows/tokens survive, flagged stale.
        let degraded = cache.merge(FetchSet {
            running: Fetch::Unavailable,
            sessions: Fetch::Unavailable,
            overview: Fetch::Unavailable,
        });
        assert!(degraded.stale);
        assert_eq!(degraded.running.len(), 4);
        assert_eq!(degraded.sessions.len(), 3);
        assert_eq!(degraded.tokens.input, 1_047_116_318);
        assert_eq!(degraded.status, RunStatus::Waiting);

        // Recovery clears the flag and reflects fresh data.
        let recovered = cache.merge(FetchSet {
            running: Fetch::Ok(RunningWork::default()),
            sessions: Fetch::Ok(sessions()),
            overview: Fetch::Ok(overview()),
        });
        assert!(!recovered.stale);
        assert_eq!(recovered.status, RunStatus::Idle);
        assert!(recovered.running.is_empty());
    }

    #[test]
    fn refresh_scheduler_is_single_flight_merges_pending_and_stops_when_hidden() {
        let calls = Arc::new(Mutex::new(0usize));
        let gate = Arc::new((Mutex::new(false), Condvar::new()));
        let visible = Arc::new(AtomicBool::new(true));
        let stopped = Arc::new(AtomicBool::new(false));
        let published = Arc::new(Mutex::new(Vec::<PanelData>::new()));
        let in_flight = Arc::new(AtomicBool::new(false));

        let sched = Arc::new(RefreshScheduler {
            inner: Mutex::new(RefreshInner::default()),
            cv: Condvar::new(),
            fetch: Box::new({
                let calls = Arc::clone(&calls);
                let gate = Arc::clone(&gate);
                let in_flight = Arc::clone(&in_flight);
                move || {
                    *calls.lock().unwrap() += 1;
                    in_flight.store(true, Ordering::SeqCst);
                    let (m, cv) = &*gate;
                    let mut open = m.lock().unwrap();
                    while !*open {
                        open = cv.wait(open).unwrap();
                    }
                    drop(open);
                    in_flight.store(false, Ordering::SeqCst);
                    FetchSet {
                        running: Fetch::Ok(work()),
                        sessions: Fetch::Ok(sessions()),
                        overview: Fetch::Ok(overview()),
                    }
                }
            }),
            publish: Box::new({
                let published = Arc::clone(&published);
                move |d| published.lock().unwrap().push(d)
            }),
            visible: Box::new({
                let visible = Arc::clone(&visible);
                move || visible.load(Ordering::SeqCst)
            }),
            stopped: Box::new({
                let stopped = Arc::clone(&stopped);
                move || stopped.load(Ordering::SeqCst)
            }),
        });
        let worker = Arc::clone(&sched);
        let handle = thread::spawn(move || worker.run());

        // Three requests while one fetch is in flight → one in flight + one merged.
        sched.request();
        assert!(wait_until(
            || *calls.lock().unwrap() == 1 && in_flight.load(Ordering::SeqCst),
            std::time::Duration::from_secs(1)
        ));
        sched.request();
        sched.request();
        {
            let (m, cv) = &*gate;
            *m.lock().unwrap() = true;
            cv.notify_all();
        }
        assert!(wait_until(
            || published.lock().unwrap().len() == 2 && !in_flight.load(Ordering::SeqCst),
            std::time::Duration::from_secs(2)
        ));
        assert_eq!(
            *calls.lock().unwrap(),
            2,
            "pending requests merged into one"
        );

        // Hidden: requests are dropped, no fetch.
        visible.store(false, Ordering::SeqCst);
        sched.request();
        thread::sleep(std::time::Duration::from_millis(80));
        assert_eq!(*calls.lock().unwrap(), 2, "hidden panel issues no request");

        // Hidden while a fetch is in flight: result is not published.
        {
            let (m, _) = &*gate;
            *m.lock().unwrap() = false;
        }
        visible.store(true, Ordering::SeqCst);
        sched.request();
        assert!(wait_until(
            || in_flight.load(Ordering::SeqCst) && *calls.lock().unwrap() == 3,
            std::time::Duration::from_secs(1)
        ));
        visible.store(false, Ordering::SeqCst);
        {
            let (m, cv) = &*gate;
            *m.lock().unwrap() = true;
            cv.notify_all();
        }
        assert!(wait_until(
            || !in_flight.load(Ordering::SeqCst),
            std::time::Duration::from_secs(1)
        ));
        thread::sleep(std::time::Duration::from_millis(50));
        assert_eq!(
            published.lock().unwrap().len(),
            2,
            "response completing while hidden must not publish"
        );

        // Recovery: opening again refreshes.
        visible.store(true, Ordering::SeqCst);
        sched.request();
        assert!(wait_until(
            || published.lock().unwrap().len() == 3,
            std::time::Duration::from_secs(1)
        ));

        // Exit while a refresh is in flight: no publish, worker exits.
        {
            let (m, _) = &*gate;
            *m.lock().unwrap() = false;
        }
        sched.request();
        assert!(wait_until(
            || in_flight.load(Ordering::SeqCst),
            std::time::Duration::from_secs(1)
        ));
        stopped.store(true, Ordering::SeqCst);
        {
            let (m, cv) = &*gate;
            *m.lock().unwrap() = true;
            cv.notify_all();
        }
        handle.join().unwrap();
        assert_eq!(
            published.lock().unwrap().len(),
            3,
            "exit drops in-flight result"
        );
    }

    struct ActorFixture {
        sched: Arc<PanelScheduler>,
        visible: Arc<AtomicBool>,
        stopped: Arc<AtomicBool>,
        refreshes: Arc<Mutex<usize>>,
        fallbacks: Arc<Mutex<usize>>,
        thread: Option<thread::JoinHandle<()>>,
    }

    fn spawn_actor(socket: std::path::PathBuf, delay: std::time::Duration) -> ActorFixture {
        let stopped = Arc::new(AtomicBool::new(false));
        let visible = Arc::new(AtomicBool::new(false));
        let refreshes = Arc::new(Mutex::new(0usize));
        let fallbacks = Arc::new(Mutex::new(0usize));
        let sched = Arc::new(PanelScheduler {
            inner: Mutex::new(PanelInner::default()),
            cv: Condvar::new(),
            stopped: Box::new({
                let stopped = Arc::clone(&stopped);
                move || stopped.load(Ordering::SeqCst)
            }),
        });
        let worker_sched = Arc::clone(&sched);
        let worker_visible = Arc::clone(&visible);
        let worker_refreshes = Arc::clone(&refreshes);
        let worker_fallbacks = Arc::clone(&fallbacks);
        let worker_stopped = Arc::clone(&stopped);
        let thread = thread::spawn(move || {
            let make_socket = socket.clone();
            let actor_sched = Arc::clone(&worker_sched);
            let ack_sched = Arc::clone(&worker_sched);
            let stop_sched = Arc::clone(&worker_sched);
            let actor_stopped = Arc::clone(&worker_stopped);
            let mut actor = Actor {
                panel: None,
                make_panel: Box::new(move || {
                    RunePanel::new(make_socket.clone(), PathBuf::from("/bin/sh"))
                        .with_spawner(fake_spawner())
                        .with_startup_timeout(delay)
                }),
                hooks: Hooks {
                    action: Arc::new(|_| {}),
                    log: Arc::new(|_| {}),
                },
                on_visible: Box::new({
                    let visible = Arc::clone(&worker_visible);
                    move |v| visible.store(v, Ordering::SeqCst)
                }),
                on_fallback: Box::new({
                    let fallbacks = Arc::clone(&worker_fallbacks);
                    move || *fallbacks.lock().unwrap() += 1
                }),
                on_refresh: Box::new({
                    let refreshes = Arc::clone(&worker_refreshes);
                    move || *refreshes.lock().unwrap() += 1
                }),
                cached: Box::new(|| PanelData::EMPTY),
                theme: Box::new(|| Theme::Dark),
                lang: Box::new(|| protocol::Locale::En),
                desired_now: Box::new(move || actor_sched.desired_now()),
                ack_desired: Box::new(move |v| ack_sched.ack_desired(v)),
                stopped: Box::new(move || actor_stopped.load(Ordering::SeqCst)),
                log: Box::new(|_| {}),
                visible: false,
            };
            while let Some(jobs) = worker_sched.wait_jobs() {
                actor.apply(jobs);
            }
            if let Some(panel) = actor.panel.as_mut() {
                panel.stop();
            }
            let _ = stop_sched;
        });
        ActorFixture {
            sched,
            visible,
            stopped,
            refreshes,
            fallbacks,
            thread: Some(thread),
        }
    }

    /// Slow IPC on the actor never blocks the caller, and a second click
    /// during the slow open converges to closed.
    #[test]
    fn slow_open_does_not_block_toggle_and_rapid_click_closes() {
        let dir = std::env::temp_dir().join(format!(
            "ginno-rune-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let socket = dir.join("panel.sock");
        let fake = FakeSocket::serve(&socket, std::time::Duration::from_millis(300));
        let mut fx = spawn_actor(socket, std::time::Duration::from_secs(1));

        let started = std::time::Instant::now();
        fx.sched.request_toggle();
        assert!(
            started.elapsed() < std::time::Duration::from_millis(50),
            "toggle call must not wait on helper startup/IPC"
        );
        assert!(wait_until(
            || fake.lines().iter().any(|l| l.contains("\"open\"")),
            std::time::Duration::from_secs(1)
        ));
        let started = std::time::Instant::now();
        fx.sched.request_toggle();
        assert!(
            started.elapsed() < std::time::Duration::from_millis(50),
            "second click must not wait for the in-flight open"
        );
        assert!(wait_until(
            || fake.lines().iter().any(|l| l.contains("\"close\"")),
            std::time::Duration::from_secs(2)
        ));
        assert!(!fx.visible.load(Ordering::SeqCst));
        assert_eq!(*fx.fallbacks.lock().unwrap(), 0);
        assert_eq!(
            *fx.refreshes.lock().unwrap(),
            1,
            "open requested one refresh"
        );
        let lines = fake.lines();
        assert_eq!(
            lines.iter().filter(|l| l.contains("\"open\"")).count(),
            1,
            "no duplicate opens from rapid clicks"
        );
        assert_eq!(
            lines.iter().filter(|l| l.contains("\"close\"")).count(),
            1,
            "the superseding click closes once"
        );
        assert_eq!(lines.first().unwrap(), "{\"cmd\":\"open\"}");
        assert_eq!(lines.last().unwrap(), "{\"cmd\":\"close\"}");

        fx.stopped.store(true, Ordering::SeqCst);
        fx.sched.wake();
        fx.thread.take().unwrap().join().unwrap();
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Exit while the helper is mid-reply: stop returns immediately, kills the
    /// child, and the panel refuses to spawn another helper afterwards.
    #[test]
    fn exit_during_slow_ipc_kills_without_waiting_and_never_respawns() {
        let dir = std::env::temp_dir().join(format!(
            "ginno-rune-exit-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let socket = dir.join("panel.sock");
        let _fake = FakeSocket::serve(&socket, std::time::Duration::from_millis(500));
        let spawns = Arc::new(Mutex::new(0usize));
        let spawns_c = Arc::clone(&spawns);
        let mut panel = RunePanel::new(socket.clone(), PathBuf::from("/bin/sh")).with_spawner(
            Box::new(move |_| {
                *spawns_c.lock().unwrap() += 1;
                std::process::Command::new("/bin/sh")
                    .arg("-c")
                    .arg("exec sleep 30")
                    .spawn()
            }),
        );
        let handle = panel.stop_handle();
        let rec = Hooks {
            action: Arc::new(|_| {}),
            log: Arc::new(|_| {}),
        };
        let (tx, rx) = std::sync::mpsc::channel();
        let worker_rec = Hooks {
            action: Arc::new(|_| {}),
            log: Arc::new(|_| {}),
        };
        let worker = thread::spawn(move || {
            let outcome = panel.open(&worker_rec);
            tx.send(outcome).unwrap();
            panel
        });
        assert!(wait_until(
            || socket.exists(),
            std::time::Duration::from_millis(200)
        ));
        thread::sleep(std::time::Duration::from_millis(50));
        let started = std::time::Instant::now();
        handle.stop();
        assert!(
            started.elapsed() < std::time::Duration::from_millis(100),
            "exit must not wait for the in-flight IPC"
        );
        let outcome = rx.recv_timeout(std::time::Duration::from_secs(1)).unwrap();
        assert!(matches!(outcome, Outcome::Fallback(_)));
        let mut panel = worker.join().unwrap();
        assert!(!socket.exists(), "stop removes the socket");
        let spawns_before = *spawns.lock().unwrap();
        assert!(panel.ensure_running(&rec).is_err());
        assert_eq!(
            *spawns.lock().unwrap(),
            spawns_before,
            "no helper may be spawned after exit"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}
