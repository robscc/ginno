//! Deterministic headless tests: drive the panel through Rune's headless
//! `Runtime` (the same runtime `--snap` / `--tree` / `--script` use) and assert
//! on keys, roles, accessible names and state — never on pixels or timing.
//!
//! Coverage matrix: scenes idle / running / waiting / failed, tabs, dark /
//! light / pixel themes, en / zh, every button action, stable row keys.

#![forbid(unsafe_code)]

use ginno_tray_panel_helper::panel::{self, Panel, Tab};
use ginno_tray_panel_helper::protocol::{
    self, Action, Command, Data, DayTokens, Lang, RowKind, RowState, RunStatus, Theme, Tokens,
};
use rune::{Env, Key, KeyEvent, Runtime};

const DT: f64 = 1.0 / 60.0;

fn runtime() -> Runtime<Panel> {
    let mut rt = Runtime::new(
        Panel::default(),
        panel::view,
        panel::SIZE,
        Env::new(true, 1.0),
    );
    rt.frame(DT);
    rt
}

fn scene_rt(name: &str) -> Runtime<Panel> {
    let mut rt = Runtime::new(
        Panel::scene(name).unwrap(),
        panel::view,
        panel::SIZE,
        Env::new(true, 1.0),
    );
    rt.frame(DT);
    rt
}

fn find<'a>(node: &'a rune::rune_json::Value, key: &str) -> Option<&'a rune::rune_json::Value> {
    if node.get("key").and_then(rune::rune_json::Value::as_str) == Some(key) {
        return Some(node);
    }
    node.get("children")?
        .as_array()?
        .iter()
        .find_map(|c| find(c, key))
}

/// Accessible name of the element keyed `key` (what the a11y tree exposes).
fn name_of(rt: &Runtime<Panel>, key: &str) -> Option<String> {
    let tree = rt.accessibility_json();
    find(&tree, key)
        .and_then(|n| n.get("name"))
        .and_then(rune::rune_json::Value::as_str)
        .map(str::to_owned)
}

fn text_of(rt: &Runtime<Panel>, key: &str) -> String {
    name_of(rt, key).unwrap_or_else(|| panic!("no element keyed {key}"))
}

fn role_of(rt: &Runtime<Panel>, key: &str) -> Option<String> {
    let tree = rt.accessibility_json();
    find(&tree, key)
        .and_then(|n| n.get("role"))
        .and_then(rune::rune_json::Value::as_str)
        .map(str::to_owned)
}

/// Keys of every element in the tree, in document order.
fn all_keys(rt: &Runtime<Panel>) -> Vec<String> {
    let mut out = Vec::new();
    fn walk(node: &rune::rune_json::Value, out: &mut Vec<String>) {
        if let Some(k) = node.get("key").and_then(rune::rune_json::Value::as_str) {
            out.push(k.to_owned());
        }
        if let Some(children) = node
            .get("children")
            .and_then(rune::rune_json::Value::as_array)
        {
            for c in children {
                walk(c, out);
            }
        }
    }
    walk(&rt.accessibility_json(), &mut out);
    out
}

/// The element keyed `key` is a `button`/`tab` with exactly this accessible name.
fn assert_named_role(rt: &Runtime<Panel>, role: &str, key: &str, name: &str) {
    assert_eq!(role_of(rt, key).as_deref(), Some(role), "{key} role");
    assert_eq!(name_of(rt, key).as_deref(), Some(name), "{key} name");
}

/// Mutate state the way a socket command does (`overlay.update`): the runtime
/// re-runs the view on the next frame; a bare `rt.state.x = …` does not.
fn update(rt: &mut Runtime<Panel>, f: impl FnOnce(&mut Panel)) {
    rt.update(|p, _| f(p));
    rt.frame(DT);
}

fn running(id: &str, state: RowState) -> ginno_tray_panel_helper::protocol::RunningRow {
    ginno_tray_panel_helper::protocol::RunningRow {
        id: id.into(),
        title: format!("title {id}"),
        kind: RowKind::Session,
        state,
        open_id: None,
    }
}

// ---- scenes ----------------------------------------------------------------------

#[test]
fn idle_scene_has_header_three_tabs_empty_running_card_and_two_buttons() {
    let rt = runtime();
    for k in [
        "panel",
        "title",
        "status",
        "tabs",
        "card-running",
        "empty",
        "btn-tasks",
        "btn-main-window",
    ] {
        assert!(rt.find(k).is_some(), "missing element {k}");
    }
    // No session known → no caption element at all (a placeholder would read
    // like state).
    assert!(rt.find("session").is_none());
    // Tabs are real `tab`s with the OpenCode strip's `t-<id>` keys.
    for (k, name) in [
        ("t-running", "Running"),
        ("t-sessions", "Sessions"),
        ("t-usage", "Usage"),
    ] {
        assert_named_role(&rt, "tab", k, name);
    }
    for (k, name) in [("btn-tasks", "Tasks"), ("btn-main-window", "Main window")] {
        assert_named_role(&rt, "button", k, name);
    }
    assert_eq!(text_of(&rt, "title"), "Ginno");
    assert_eq!(text_of(&rt, "status"), "Idle");
    assert_eq!(text_of(&rt, "empty-text"), "Nothing running");
    assert!(rt.find("offline").is_none());
    // Keys are unique among siblings: no index-keyed rows, nothing to confuse a11y or scripts.
    assert!(rt.duplicate_keys().is_empty(), "{:?}", rt.duplicate_keys());
}

#[test]
fn running_scene_lists_rows_with_stable_keys_and_a_stop_button_each() {
    let rt = scene_rt("running");
    assert_eq!(text_of(&rt, "status"), "Running 2");
    assert_eq!(text_of(&rt, "session"), "sess-42");
    for k in [
        "running-sess-42",
        "running-task-3",
        "stop-sess-42",
        "stop-task-3",
    ] {
        assert!(rt.find(k).is_some(), "missing element {k}");
    }
    assert_named_role(&rt, "button", "stop-sess-42", "Stop");
    assert_named_role(&rt, "button", "stop-task-3", "Stop");
    assert_eq!(
        role_of(&rt, "running-sess-42").as_deref(),
        Some("list-item")
    );
    assert_eq!(role_of(&rt, "card-running").as_deref(), Some("scroll-view"));
    // No positional keys anywhere: rows are keyed by id, never by index.
    assert!(
        all_keys(&rt)
            .iter()
            .all(|k| !k.starts_with("running-0") && !k.starts_with("session-0")),
        "{:?}",
        all_keys(&rt)
    );
    assert!(rt.duplicate_keys().is_empty());
}

#[test]
fn waiting_scene_shows_the_waiting_status_and_the_paused_row() {
    let rt = scene_rt("waiting");
    assert_eq!(text_of(&rt, "status"), "Running 0 · Waiting 1");
    assert!(rt.find("running-w").is_some());
    assert!(
        rt.find("stop-w").is_some(),
        "a paused session can still be stopped"
    );
}

#[test]
fn failed_scene_shows_the_offline_notice_and_no_rows() {
    let rt = scene_rt("failed");
    assert_eq!(text_of(&rt, "status"), "Offline");
    assert_eq!(text_of(&rt, "offline-title"), "Runtime not responding");
    assert!(rt.find("card-running").is_some());
    assert!(
        all_keys(&rt)
            .iter()
            .all(|k| !k.starts_with("running-") && !k.starts_with("stop-")),
        "{:?}",
        all_keys(&rt)
    );
    // The footer still works offline through the main window bridge.
    assert!(rt.find("btn-main-window").is_some());
    assert!(rt.find("btn-quit").is_none());
}

// ---- tabs ------------------------------------------------------------------------

#[test]
fn tab_switch_replaces_body_but_keeps_actions() {
    let mut rt = runtime();
    assert!(rt.find("card-running").is_some());
    rt.click("t-sessions");
    assert!(
        rt.find("card-sessions").is_some(),
        "sessions card after tapping t-sessions"
    );
    assert!(
        rt.find("card-running").is_none(),
        "running card should be gone"
    );
    assert_eq!(rt.state.tab, Tab::Sessions);
    assert!(
        rt.find("btn-main-window").is_some(),
        "actions stay on every tab"
    );
    assert!(rt.find("btn-quit").is_none());
    rt.click("t-usage");
    assert!(rt.find("card-usage").is_some());
    assert_eq!(rt.state.tab, Tab::Usage);
    rt.click("t-running");
    assert!(rt.find("card-running").is_some());
    // Tabs are selectable, not closable: the strip draws no close buttons.
    assert!(
        all_keys(&rt).iter().all(|k| !k.contains("close")),
        "{:?}",
        all_keys(&rt)
    );
}

#[test]
fn sessions_tab_shows_the_full_recent_window_not_just_four() {
    // 2026-12-22: the tab capped at 4 rows, so on a day with a dozen
    // [multica] runs it only ever showed the last hour. The shell sends up
    // to 12; the list must render all of them (it scrolls).
    let mut p = Panel::scene("sessions").unwrap();
    let base: Vec<_> = p.data.sessions.clone();
    for i in 0..12 {
        let mut row = base[0].clone();
        row.id = format!("s{i}");
        row.title = format!("session {i}");
        p.data.sessions.push(row);
    }
    p.data.sessions.drain(0..base.len());
    let mut rt = Runtime::new(p, panel::view, panel::SIZE, Env::new(true, 1.0));
    rt.frame(DT);
    for i in 0..12 {
        assert!(
            rt.find(&format!("session-s{i}")).is_some(),
            "row {i} missing: only {} rendered",
            all_keys(&rt)
                .iter()
                .filter(|k| k.starts_with("session-s"))
                .count()
        );
    }
    let footer = rt.find("btn-tasks").unwrap();
    let tabs = rt.find("t-sessions").unwrap();
    assert_eq!(rt.scroll_at_bottom("card-sessions"), Some(false));
    rt.wheel(160.0, 180.0, -1000.0);
    for _ in 0..30 {
        rt.frame(DT);
    }
    assert_eq!(rt.scroll_at_bottom("card-sessions"), Some(true));
    assert_eq!(rt.find("btn-tasks"), Some(footer));
    assert_eq!(rt.find("t-sessions"), Some(tabs));
    let last = rt.find("session-s11").unwrap();
    assert!(last.1 > tabs.1 && last.1 < footer.1);
    rt.click("session-s11");
    rt.click("btn-tasks");
    assert_eq!(
        rt.state.actions,
        vec![Action::OpenSession("s11".into()), Action::Tasks]
    );
}

#[test]
fn sessions_tab_opens_the_session_on_press() {
    let mut rt = scene_rt("sessions");
    assert_eq!(text_of(&rt, "session-sess-42"), "Tray panel P0");
    // An untitled session falls back to a placeholder, never to an empty a11y name.
    assert_eq!(text_of(&rt, "session-sess-7"), "(untitled)");
    rt.click("session-sess-42");
    assert_eq!(
        rt.state.actions,
        vec![Action::OpenSession("sess-42".into())]
    );
    rt.click("session-sess-9");
    assert_eq!(rt.state.actions[1], Action::OpenSession("sess-9".into()));
    assert_eq!(
        role_of(&rt, "session-sess-42").as_deref(),
        Some("list-item")
    );
    assert_eq!(
        role_of(&rt, "card-sessions").as_deref(),
        Some("scroll-view")
    );
}

#[test]
fn scheduled_session_opens_schedule_run_replay() {
    let mut rt = Runtime::new(
        Panel {
            tab: Tab::Sessions,
            data: Data {
                sessions: vec![protocol::SessionRow {
                    id: "shadow-session".into(),
                    title: "每日总结".into(),
                    schedule_run_id: Some("run-2026-12-22".into()),
                    ..protocol::SessionRow::default()
                }],
                ..Data::default()
            },
            ..Panel::default()
        },
        panel::view,
        panel::SIZE,
        Env::new(true, 1.0),
    );
    rt.frame(DT);
    rt.click("session-shadow-session");
    assert_eq!(
        rt.state.actions,
        vec![Action::OpenScheduleRun("run-2026-12-22".into())]
    );
}

#[test]
fn usage_tab_shows_kpis_trend_chart_and_model_bars() {
    let rt = scene_rt("usage");
    assert_eq!(text_of(&rt, "stat-input"), "12.4k");
    assert_eq!(text_of(&rt, "stat-output"), "3.9k");
    assert_eq!(text_of(&rt, "stat-calls"), "27");
    assert_eq!(role_of(&rt, "card-usage").as_deref(), Some("group"));
    assert_eq!(text_of(&rt, "stat-cache"), "62%");
    // 7-day trend is a rune_kit LineChart: one hover band per day, x labels
    // are weekday initials, the y axis is in compact token units.
    let keys = all_keys(&rt);
    let bands: Vec<_> = keys
        .iter()
        .filter(|k| k.starts_with("week-chart-band-"))
        .collect();
    assert_eq!(bands.len(), 7, "one band per day: {keys:?}");
    // Band names carry weekday + series value (what a screen reader gets).
    assert_eq!(
        name_of(&rt, "week-chart-band-0").as_deref(),
        Some("M: tokens 3.1M"),
        "2026-12-14 is a Monday"
    );
    assert_eq!(
        name_of(&rt, "week-chart-band-6").as_deref(),
        Some("S: tokens 16.3M"),
        "2026-12-20 is a Sunday"
    );
    assert!(
        keys.contains(&"week-chart-plot".to_owned()),
        "plot with line marks"
    );
    // Models are horizontal bars: name, bar, value.
    let names: Vec<_> = keys
        .iter()
        .filter(|k| k.starts_with("models-chart-band-"))
        .collect();
    assert_eq!(names.len(), 2, "sample has two models: {keys:?}");
    let m0 = name_of(&rt, "models-chart-band-0").unwrap_or_default();
    assert!(
        m0.contains("gpt-5") && m0.contains("12.0k"),
        "model row 0: {m0:?}"
    );
    let m1 = name_of(&rt, "models-chart-band-1").unwrap_or_default();
    assert!(m1.contains("deepseek"), "model row 1: {m1:?}");
    // No ratio → "—", never a fake 0%.
    let mut rt = Runtime::new(
        Panel {
            data: Data::default(),
            tab: Tab::Usage,
            ..Panel::default()
        },
        panel::view,
        panel::SIZE,
        Env::new(true, 1.0),
    );
    rt.frame(DT);
    assert_eq!(text_of(&rt, "stat-cache"), "—");
    assert_eq!(text_of(&rt, "stat-input"), "0");
    assert!(
        rt.find("week-empty").is_some(),
        "no daily series → explicit empty strip"
    );
    assert!(rt.find("models-title").is_none(), "no models → no section");
}

#[test]
fn usage_charts_report_hover_and_clear_it_on_tab_switch() {
    let mut rt = scene_rt("usage");
    assert_eq!(
        rt.state.usage_hover, None,
        "no hover before the pointer moves"
    );
    // Hovering a day band records its index in state and drives the readout.
    let (x, y) = rt.find("week-chart-band-5").expect("band is hoverable");
    rt.pointer_move(x, y);
    rt.frame(DT);
    assert_eq!(rt.state.usage_hover, Some(5));
    // The readout row exists while hovered (its text is decorative; the
    // band's accessible name carries the value).
    assert!(find(&rt.accessibility_json(), "readout").is_some());
    // Leaving the plot clears it.
    rt.pointer_move(1.0, 1.0);
    rt.frame(DT);
    assert_eq!(rt.state.usage_hover, None);
    // Hover, then switch tabs: the stale index must not survive the switch.
    let (x, y) = rt.find("week-chart-band-2").expect("band is hoverable");
    rt.pointer_move(x, y);
    rt.frame(DT);
    assert_eq!(rt.state.usage_hover, Some(2));
    rt.click("t-sessions");
    rt.frame(DT);
    assert_eq!(rt.state.tab, Tab::Sessions);
    assert_eq!(rt.state.usage_hover, None, "hover dropped on tab switch");
    assert_eq!(rt.state.model_hover, None);
}

// ---- actions ---------------------------------------------------------------------

#[test]
fn footer_buttons_fire_on_press_in_order() {
    let mut rt = runtime();
    rt.click("btn-tasks");
    rt.click("btn-main-window");
    assert_eq!(rt.state.actions, vec![Action::Tasks, Action::MainWindow]);
    assert!(rt.find("btn-quit").is_none());
    // Tapping the card body (not a button) registers nothing.
    rt.click("empty-text");
    assert_eq!(rt.state.actions.len(), 2);
}

#[test]
fn task_row_and_stop_button_do_not_use_session_actions() {
    let mut rt = scene_rt("running");
    rt.click("running-task-3");
    rt.click("stop-task-3");
    assert_eq!(
        rt.state.actions,
        vec![
            Action::OpenTask("task-3".into()),
            Action::StopTask("task-3".into())
        ]
    );
    assert_eq!(
        rt.state.actions[0].line(),
        "helper: action open-task task-3\n"
    );
    assert_eq!(
        rt.state.actions[1].line(),
        "helper: action stop-task task-3\n"
    );
}

#[test]
fn stop_button_fires_only_stop_and_the_row_body_opens_the_session() {
    let state = Panel {
        data: Data {
            running: vec![
                running("a", RowState::Running),
                running("b", RowState::Waiting),
            ],
            ..Data::default()
        },
        ..Panel::default()
    };
    let mut rt = Runtime::new(state, panel::view, panel::SIZE, Env::new(true, 1.0));
    rt.frame(DT);
    rt.click("stop-b");
    assert_eq!(
        rt.state.actions,
        vec![Action::StopSession("b".into())],
        "the stop button must not also open the row"
    );
    rt.click("running-b");
    assert_eq!(rt.state.actions[1], Action::OpenSession("b".into()));
}

#[test]
fn escape_dismisses_the_panel_and_asks_the_overlay_to_close() {
    let mut rt = scene_rt("running");
    rt.key(KeyEvent::from(Key::Escape));
    rt.frame(DT);
    assert_eq!(rt.state.actions, vec![Action::Dismiss]);
    assert_eq!(
        rt.take_shell_request(),
        Some(rune::Shell::Close),
        "Shell::Close hides an overlay (keep_running keeps the app)"
    );
    // Other keys do nothing to the panel.
    rt.key(KeyEvent::from(Key::Enter));
    rt.frame(DT);
    assert_eq!(rt.state.actions.len(), 1);
    // `OverlaySpec::on_key` is the same decision, reachable without focus.
    let mut p = Panel::default();
    let mut tx = rune::Tx::default();
    assert!(!Panel::on_key(&mut p, &KeyEvent::from(Key::Enter), &mut tx));
    assert!(Panel::on_key(&mut p, &KeyEvent::from(Key::Escape), &mut tx));
    assert_eq!(p.actions, vec![Action::Dismiss]);
}

// ---- theme & language ------------------------------------------------------------

fn semantic_tree(rt: &Runtime<Panel>) -> Vec<(String, Option<String>, Option<String>)> {
    all_keys(rt)
        .into_iter()
        .map(|key| (key.clone(), role_of(rt, &key), name_of(rt, &key)))
        .collect()
}

#[test]
fn themes_keep_the_same_semantic_tree() {
    let dark = scene_rt("running");
    let mut light = scene_rt("light");
    let mut pixel = scene_rt("pixel");
    light.frame(DT * 3.0);
    pixel.frame(DT * 3.0);
    // Colors and compact pixel metrics may change bounds. The interaction
    // contract stays stable through keys, roles and accessible names.
    assert_eq!(semantic_tree(&dark), semantic_tree(&light), "light");
    assert_eq!(semantic_tree(&dark), semantic_tree(&pixel), "pixel");
    assert_eq!(light.state.theme, Theme::Light);
    assert_eq!(pixel.state.theme, Theme::PixelDesktop);
    // The `theme` command's path keeps the same semantic tree as well.
    let mut live = scene_rt("running");
    update(&mut live, |p| p.theme = Theme::PixelDesktop);
    assert_eq!(
        semantic_tree(&live),
        semantic_tree(&dark),
        "live switch to pixel"
    );
    update(&mut live, |p| p.theme = Theme::Dark);
    assert_eq!(semantic_tree(&live), semantic_tree(&dark), "back to dark");
}

#[test]
fn language_relabels_status_tabs_rows_and_footer_buttons() {
    let mut rt = scene_rt("zh");
    assert_eq!(rt.state.lang, Lang::Zh);
    assert_eq!(text_of(&rt, "title"), "Ginno");
    assert_eq!(text_of(&rt, "status"), "运行中 2");
    for (k, name) in [
        ("t-running", "运行"),
        ("t-sessions", "会话"),
        ("t-usage", "用量"),
    ] {
        assert_named_role(&rt, "tab", k, name);
    }
    for (k, name) in [
        ("btn-tasks", "任务中心"),
        ("btn-main-window", "主窗口"),
        ("stop-sess-42", "停止"),
    ] {
        assert_named_role(&rt, "button", k, name);
    }
    // Switching at runtime (the shell's `lang` command) relabels in place.
    update(&mut rt, |p| p.lang = Lang::En);
    assert_eq!(text_of(&rt, "status"), "Running 2");
    assert_named_role(&rt, "button", "btn-tasks", "Tasks");
    let mut idle = scene_rt("idle");
    update(&mut idle, |p| p.lang = Lang::Zh);
    assert_eq!(text_of(&idle, "empty-text"), "没有运行中的任务");
}

// ---- data refresh ----------------------------------------------------------------

/// Rows keep their identity across refreshes: the key is the id, so a reorder
/// or a status flip never re-keys a row (hover/focus/scroll anchors survive).
#[test]
fn rows_are_keyed_by_id_across_a_refresh_and_reorder() {
    let state = Panel {
        data: Data {
            running: vec![
                running("a", RowState::Running),
                running("b", RowState::Running),
            ],
            ..Data::default()
        },
        ..Panel::default()
    };
    let mut rt = Runtime::new(state, panel::view, panel::SIZE, Env::new(true, 1.0));
    rt.frame(DT);
    assert!(rt.find("running-a").is_some() && rt.find("running-b").is_some());
    let a_pos = rt.find("running-a").unwrap();
    let b_pos = rt.find("running-b").unwrap();
    assert!(a_pos.1 < b_pos.1, "a above b");
    // Refresh: b jumps to the top and starts waiting; a is unchanged.
    update(&mut rt, |p| {
        p.data.running = vec![
            running("b", RowState::Waiting),
            running("a", RowState::Running),
        ]
    });
    // Both keys are live the frame after the update; Rune then springs the
    // rows to their new slots, so let the layout settle before reading y.
    assert!(rt.find("running-a").is_some() && rt.find("running-b").is_some());
    for _ in 0..12 {
        rt.frame(DT);
    }
    assert!(
        rt.find("running-b").unwrap().1 < rt.find("running-a").unwrap().1,
        "b now above a"
    );
    assert!(rt.duplicate_keys().is_empty());
    // Dropping a row removes its key; nothing is renumbered.
    update(&mut rt, |p| {
        p.data.running = vec![running("a", RowState::Running)]
    });
    assert!(rt.find("running-b").is_none() && rt.find("running-a").is_some());
    assert!(rt.find("stop-b").is_none());
}

#[test]
fn status_drives_the_header_badge_label() {
    let mut rt = runtime();
    for (status, label) in [
        (RunStatus::Idle, "Idle"),
        (RunStatus::Running, "Running"),
        (RunStatus::Waiting, "Waiting"),
        (RunStatus::Failed, "Offline"),
    ] {
        update(&mut rt, |p| p.data.status = status);
        assert_eq!(text_of(&rt, "status"), label);
    }
    // Offline wins over rows: stale rows are not shown next to an offline badge.
    update(&mut rt, |p| {
        p.data.running = vec![running("x", RowState::Running)]
    });
    assert!(rt.find("offline").is_some() && rt.find("running-x").is_none());
}

#[test]
fn ten_frames_are_deterministic() {
    let mut a = Runtime::new(
        Panel::scene("usage").unwrap(),
        panel::view,
        panel::SIZE,
        Env::new(true, 1.0),
    );
    let mut b = Runtime::new(
        Panel::scene("usage").unwrap(),
        panel::view,
        panel::SIZE,
        Env::new(true, 1.0),
    );
    for _ in 0..10 {
        a.frame(DT);
        b.frame(DT);
    }
    assert_eq!(
        a.accessibility_json().to_string(),
        b.accessibility_json().to_string()
    );
}

// ---- pure helpers ----------------------------------------------------------------

#[test]
fn fmt_tokens_compact_units() {
    assert_eq!(panel::fmt_tokens(0), "0");
    assert_eq!(panel::fmt_tokens(999), "999");
    assert_eq!(panel::fmt_tokens(1_000), "1.0k");
    assert_eq!(panel::fmt_tokens(12_400), "12.4k");
    assert_eq!(panel::fmt_tokens(1_000_000), "1.0M");
    assert_eq!(panel::fmt_tokens(2_500_000), "2.5M");
    assert_eq!(panel::fmt_tokens(1_024_000_000), "1024.0M");
    assert_eq!(panel::fmt_tokens(1_024_000_001), "1.0B");
    assert_eq!(panel::fmt_tokens(1_500_000_000), "1.5B");
}

#[test]
fn weekday_from_iso_date() {
    assert_eq!(panel::weekday("2026-12-20"), "S"); // Sunday
    assert_eq!(panel::weekday("2026-12-14"), "M"); // Monday
    assert_eq!(panel::weekday("2026-01-01"), "T"); // Thursday (2026-01-01 is a Thursday)
    assert_eq!(panel::weekday("2024-02-29"), "T"); // leap day 2024 is a Thursday
    assert_eq!(panel::weekday("bad"), "·");
    assert_eq!(panel::weekday("2026-13-01"), "·");
}

#[test]
fn every_named_scene_exists_and_the_unknown_is_rejected() {
    for name in [
        "idle", "default", "en", "running", "waiting", "failed", "sessions", "usage", "light",
        "pixel", "zh",
    ] {
        assert!(Panel::scene(name).is_some(), "{name}");
    }
    assert!(Panel::scene("nope").is_none());
    let running = Panel::scene("running").unwrap();
    assert_eq!(running.data.status, RunStatus::Running);
    assert_eq!(running.data.tokens.daily.len(), 7);
    assert_eq!(Panel::scene("sessions").unwrap().tab, Tab::Sessions);
}

/// The command set the host speaks, pinned from outside the crate.
#[test]
fn protocol_command_set() {
    assert_eq!(
        protocol::parse_line(r#"{"cmd":"open"}"#).unwrap(),
        Command::Open
    );
    assert_eq!(
        protocol::parse_line(r#"{"cmd":"close"}"#).unwrap(),
        Command::Close
    );
    assert_eq!(
        protocol::parse_line(r#"{"cmd":"theme","theme":"light"}"#).unwrap(),
        Command::Theme(Theme::Light)
    );
    assert_eq!(
        protocol::parse_line(r#"{"cmd":"lang","lang":"zh"}"#).unwrap(),
        Command::Lang(Lang::Zh)
    );
    let day = DayTokens {
        date: "2026-12-20".into(),
        input: 1,
        output: 2,
        calls: 3,
    };
    let cmd = protocol::parse_line(
        r#"{"cmd":"data","status":"waiting","tokens":{"input":1,"output":2,"calls":3,"daily":[{"date":"2026-12-20","input":1,"output":2,"calls":3}]}}"#,
    )
    .unwrap();
    assert_eq!(
        cmd,
        Command::Data(Data {
            status: RunStatus::Waiting,
            tokens: Tokens {
                input: 1,
                output: 2,
                calls: 3,
                cache_hit_ratio: None,
                daily: vec![day]
            },
            ..Data::default()
        })
    );
    assert!(protocol::parse_line("garbage").is_err());
    assert!(
        protocol::parse_line(r#"{"cmd":"quit"}"#).is_err(),
        "no quit over the wire: exit is a panel button"
    );
}

#[test]
fn all_active_rows_are_counted_and_reachable_without_moving_the_footer() {
    let mut rt = scene_rt("busy-zh");
    assert_eq!(text_of(&rt, "status"), "运行中 13");
    let footer = rt.find("btn-tasks").unwrap();
    let header = rt.find("status").unwrap();
    assert_eq!(rt.scroll_at_bottom("card-running"), Some(false));
    assert!(rt.duplicate_keys().is_empty());
    rt.wheel(165.0, 180.0, -1250.0);
    for _ in 0..30 {
        rt.frame(DT);
    }
    assert_eq!(rt.scroll_at_bottom("card-running"), Some(true));
    assert_eq!(rt.find("btn-tasks"), Some(footer));
    assert_eq!(rt.find("status"), Some(header));
    let last = rt.find("running-09470ef5").unwrap();
    assert!(last.1 > header.1 && last.1 < footer.1);
    rt.click("running-09470ef5");
    rt.click("stop-09470ef5");
    assert_eq!(
        rt.state.actions,
        vec![
            Action::OpenSession("09470ef5".into()),
            Action::StopSession("09470ef5".into())
        ]
    );
    update(&mut rt, |p| p.data.running.truncate(2));
    assert_eq!(text_of(&rt, "status"), "运行中 2");
    assert!(rt.find("running-09470ef5").is_none());
}

#[test]
fn waiting_is_separate_and_side_question_does_not_stop_the_main_turn() {
    let mut rt = scene_rt("waiting");
    update(&mut rt, |p| {
        let mut side = running("side", RowState::Running);
        side.kind = RowKind::SideQuestion;
        p.data.running.push(side);
        p.data.stale = true;
    });
    assert_eq!(text_of(&rt, "status"), "Running 1 · Waiting 1");
    assert!(rt.find("stale").is_some());
    assert!(rt.find("stop-side").is_none());
    rt.click("running-side");
    assert_eq!(rt.state.actions, vec![Action::OpenSession("side".into())]);
}
