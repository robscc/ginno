//! Unit tests for the rune panel (moved verbatim out of `mod.rs` in the
//! 2026-12 large-file refactor). `use super::*` still sees everything the
//! parent module keeps in scope; the pieces that now live in sibling modules
//! are imported explicitly below.

use super::actor::{Actor, PanelInner, PanelScheduler};
use super::data::Fetch;
use super::helper::Outcome;
use super::protocol::{Command, RowKind, RowState, RunningRow, SessionRow, Tokens};
use super::refresh::{Cache, FetchSet, RefreshInner, RefreshScheduler};
use super::view::build_data;
use super::*;
use data::{
    DailyUsage, ModelUsage, RunningSession, RunningTask, RunningWork, SessionMeta, UsageOverview,
    UsageTotals, WaitingSession,
};
use std::sync::Condvar;
use std::thread;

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
                ..Default::default()
            },
            RunningSession {
                id: "s2".into(),
                title: "Live".into(),
                ..Default::default()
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
                ..Default::default()
            },
            WaitingSession {
                id: "s1".into(),
                kind: "tool_decision".into(),
                ..Default::default()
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

/// A new badge count invalidates old actions but preserves the other tabs.
#[test]
fn changed_badge_discards_outdated_running_rows() {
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
            state: RowState::Waiting,
            ..RunningRow::default()
        }],
        ..PanelData::default()
    };
    assert_eq!(
        with_running(&with_rows, 0).status,
        RunStatus::Waiting,
        "rows are the better source"
    );
    let changed = with_running(&with_rows, 2);
    assert_eq!(changed.status, RunStatus::Running);
    assert!(changed.running.is_empty());
}

#[test]
fn busy_panel_preserves_all_workers_with_their_actual_targets() {
    let mut work = RunningWork::default();
    for index in 0..10 {
        work.sessions.push(RunningSession {
            id: format!("child-{index}"),
            title: "Same title".into(),
            kind: "subagent".into(),
            ..Default::default()
        });
    }
    work.sessions.push(RunningSession {
        id: "main".into(),
        ..Default::default()
    });
    work.sessions.push(RunningSession {
        id: "schedule".into(),
        kind: "scheduled".into(),
        schedule_run_id: Some("run-5".into()),
        ..Default::default()
    });
    work.tasks.push(RunningTask {
        id: "t_test".into(),
        ..Default::default()
    });
    let data = build_data(Fetch::Ok(work), Fetch::Ok(vec![]), Fetch::Unavailable);
    assert_eq!(data.running.len(), 13);
    assert_eq!(data.running[0].id, "main");
    assert_eq!(data.running[1].open_id.as_deref(), Some("run-5"));
    assert_eq!(data.running[2].kind, RowKind::Task);
    assert!(data.running[3..]
        .iter()
        .all(|row| row.kind == RowKind::Subagent));
    assert_eq!(
        Command::Data(data.clone()).to_value()["running"][12]["kind"],
        "subagent"
    );
    assert!(with_running(&data, 0).running.is_empty());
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
fn visible_panel_recovers_and_refreshes_without_a_badge_change() {
    use std::sync::mpsc;
    use std::time::Duration;

    let visible = Arc::new(AtomicBool::new(true));
    let stopped = Arc::new(AtomicBool::new(false));
    let (tx, rx) = mpsc::channel();
    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let scheduler = Arc::new(RefreshScheduler {
        inner: Mutex::new(RefreshInner::default()),
        cv: Condvar::new(),
        fetch: Box::new({
            let calls = Arc::clone(&calls);
            move || {
                let n = calls.fetch_add(1, Ordering::SeqCst);
                FetchSet {
                    running: if n == 1 {
                        Fetch::Unavailable
                    } else {
                        Fetch::Ok(RunningWork {
                            sessions: vec![RunningSession {
                                id: format!("session-{n}"),
                                title: String::new(),
                                ..Default::default()
                            }],
                            ..Default::default()
                        })
                    },
                    sessions: Fetch::Ok(vec![]),
                    overview: Fetch::Ok(UsageOverview::default()),
                }
            }
        }),
        publish: Box::new(move |data| {
            let _ = tx.send(data);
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
    let worker = Arc::clone(&scheduler);
    let thread = thread::spawn(move || {
        worker.run_with_intervals(Duration::from_millis(120), Duration::from_millis(20))
    });
    let next = || {
        rx.recv_timeout(Duration::from_secs(2))
            .expect("visible panel needs a periodic refresh")
    };
    scheduler.request();
    let initial = next();
    assert_eq!(initial.running[0].id, "session-0");
    scheduler.request();
    let stale = next();
    assert!(stale.stale);
    assert_eq!(stale.running, initial.running);
    // No more requests or count changes. The worker must repair the failed
    // section and then reflect another session taking its place.
    let recovered = next();
    assert!(!recovered.stale);
    assert_eq!(recovered.running[0].id, "session-2");
    assert_eq!(next().running[0].id, "session-3");
    visible.store(false, Ordering::SeqCst);
    assert!(rx.recv_timeout(Duration::from_millis(260)).is_err());
    stopped.store(true, Ordering::SeqCst);
    scheduler.wake();
    thread.join().unwrap();
    assert_eq!(calls.load(Ordering::SeqCst), 4);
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
