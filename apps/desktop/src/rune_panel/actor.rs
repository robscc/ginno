//! Bounded helper command actor: one worker thread owns the Rune helper
//! process and applies coalesced tray/theme/data jobs off the main thread.
//! Every callback is injected so tests can drive it with a fake helper.
//!
//! Split out of `mod.rs` (2026-12 large-file refactor) — behaviour unchanged.

use std::sync::atomic::Ordering;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;

use super::helper::{Hooks, Outcome, RunePanel};
use super::protocol::{self, Command, PanelData, Theme};
use super::{
    hooks, lock, new_panel, open_main_window, refresh_data, shell_log, theme_for, DATA, SCHEDULER,
    STOPPED, STOP_HANDLE, THEME, VISIBLE,
};

#[derive(Default)]
pub(super) struct Jobs {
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
pub(super) struct PanelInner {
    jobs: Jobs,
    /// Last desired visibility not yet acknowledged by the actor.
    desired: Option<bool>,
}

pub(super) struct PanelScheduler {
    pub(super) inner: Mutex<PanelInner>,
    pub(super) cv: Condvar,
    pub(super) stopped: Box<dyn Fn() -> bool + Send + Sync>,
}

impl PanelScheduler {
    pub(super) fn request_toggle(&self) {
        let mut inner = lock(&self.inner);
        let current = inner
            .desired
            .unwrap_or_else(|| VISIBLE.load(Ordering::SeqCst));
        let next = !current;
        inner.desired = Some(next);
        inner.jobs.desired = Some(next);
        self.cv.notify_all();
    }

    pub(super) fn request_close(&self) {
        let mut inner = lock(&self.inner);
        inner.desired = Some(false);
        inner.jobs.desired = Some(false);
        self.cv.notify_all();
    }

    pub(super) fn request_dismiss(&self) {
        let mut inner = lock(&self.inner);
        inner.desired = None;
        inner.jobs.dismiss = true;
        self.cv.notify_all();
    }

    pub(super) fn request_sync(&self) {
        let mut inner = lock(&self.inner);
        inner.jobs.sync = true;
        self.cv.notify_all();
    }

    pub(super) fn request_data(&self, data: PanelData) {
        let mut inner = lock(&self.inner);
        inner.jobs.data = Some(data);
        self.cv.notify_all();
    }

    pub(super) fn desired_now(&self) -> Option<bool> {
        lock(&self.inner).desired
    }

    /// Acknowledge the desired value the actor finished acting on, unless a
    /// newer click replaced it while the actor was busy.
    pub(super) fn ack_desired(&self, value: bool) {
        let mut inner = lock(&self.inner);
        if inner.desired == Some(value) {
            inner.desired = None;
        }
    }

    pub(super) fn wake(&self) {
        self.cv.notify_all();
    }

    /// Wait for at least one job (or exit). Returns None when stopped.
    pub(super) fn wait_jobs(&self) -> Option<Jobs> {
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
pub(super) struct Actor {
    pub(super) panel: Option<RunePanel>,
    pub(super) make_panel: Box<dyn FnMut() -> RunePanel>,
    pub(super) hooks: Hooks,
    pub(super) on_visible: Box<dyn Fn(bool)>,
    pub(super) on_fallback: Box<dyn Fn()>,
    pub(super) on_refresh: Box<dyn Fn()>,
    pub(super) cached: Box<dyn Fn() -> PanelData>,
    pub(super) theme: Box<dyn Fn() -> Theme>,
    pub(super) lang: Box<dyn Fn() -> protocol::Locale>,
    pub(super) desired_now: Box<dyn Fn() -> Option<bool>>,
    pub(super) ack_desired: Box<dyn Fn(bool)>,
    pub(super) stopped: Box<dyn Fn() -> bool>,
    pub(super) log: Box<dyn Fn(&str)>,
    pub(super) visible: bool,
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

    pub(super) fn apply(&mut self, jobs: Jobs) {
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

pub(super) fn panel_scheduler(app: &tauri::AppHandle) -> Arc<PanelScheduler> {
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
