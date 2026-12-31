//! Single-flight refresh worker: fetches the three sidecar endpoints, keeps
//! the last good value per section and publishes the merged payload. Requests
//! coalesce into one pending flag; a hidden panel issues no request.
//!
//! Split out of `mod.rs` (2026-12 large-file refactor) — behaviour unchanged.

use std::sync::atomic::Ordering;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use super::data::{self, Fetch};
use super::protocol::{PanelData, RunStatus};
use super::view::build_data;
use super::{lock, publish_data, shell_log, PROJECT_SLUG, REFRESH, STOPPED, USAGE_DAYS, VISIBLE};

pub(super) struct FetchSet {
    pub(super) running: Fetch<data::RunningWork>,
    pub(super) sessions: Fetch<Vec<data::SessionMeta>>,
    pub(super) overview: Fetch<data::UsageOverview>,
}

fn fetch_all() -> FetchSet {
    let client = data::agent();
    FetchSet {
        running: data::get_json::<data::RunningWork>(&client, "/api/running"),
        sessions: data::fetch_sessions(&client, PROJECT_SLUG),
        overview: data::fetch_overview(&client, USAGE_DAYS),
    }
}

/// Last good value of each section plus the merge rule that turns a fetch
/// result into a panel payload: failures keep the old value and mark the
/// payload stale; a section that never succeeded stays empty.
#[derive(Default)]
pub(super) struct Cache {
    running: Option<data::RunningWork>,
    sessions: Option<Vec<data::SessionMeta>>,
    overview: Option<data::UsageOverview>,
}

impl Cache {
    pub(super) fn merge(&mut self, set: FetchSet) -> PanelData {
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
pub(super) struct RefreshInner {
    wanted: bool,
    in_flight: bool,
}

type FetchFn = Box<dyn Fn() -> FetchSet + Send + Sync>;
type PublishFn = Box<dyn Fn(PanelData) + Send + Sync>;

pub(super) struct RefreshScheduler {
    pub(super) inner: Mutex<RefreshInner>,
    pub(super) cv: Condvar,
    pub(super) fetch: FetchFn,
    pub(super) publish: PublishFn,
    pub(super) visible: Box<dyn Fn() -> bool + Send + Sync>,
    pub(super) stopped: Box<dyn Fn() -> bool + Send + Sync>,
}

impl RefreshScheduler {
    /// Request a refresh. Hidden panels drop the request; a request that
    /// arrives while a fetch is in flight only sets the one pending flag.
    pub(super) fn request(&self) {
        if (self.stopped)() || !(self.visible)() {
            return;
        }
        let mut inner = lock(&self.inner);
        inner.wanted = true;
        self.cv.notify_all();
    }

    pub(super) fn wake(&self) {
        let _guard = lock(&self.inner);
        self.cv.notify_all();
    }

    pub(super) fn run(&self) {
        self.run_with_intervals(Duration::from_secs(5), Duration::from_secs(1));
    }

    pub(super) fn run_with_intervals(&self, interval: Duration, retry: Duration) {
        let mut cache = Cache::default();
        let mut delay = interval;
        let mut previously_failed = false;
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
                    // A stable badge count says nothing about the identities
                    // of the running sessions or the freshness of the cache.
                    if (self.visible)() {
                        let (guard, timeout) = self
                            .cv
                            .wait_timeout(inner, delay)
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                        inner = guard;
                        if timeout.timed_out() {
                            inner.wanted = true;
                        }
                    } else {
                        inner = self
                            .cv
                            .wait(inner)
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                    }
                }
            }
            let set = (self.fetch)();
            let data = cache.merge(set);
            // One early retry per failure streak. A sustained outage must
            // not turn into a tight loop. Explicit refreshes still wake us.
            let failed = data.stale || data.status == RunStatus::Failed;
            delay = if failed && !previously_failed {
                retry
            } else {
                interval
            };
            previously_failed = failed;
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

pub(super) fn refresh_scheduler(app: &tauri::AppHandle) -> Arc<RefreshScheduler> {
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
