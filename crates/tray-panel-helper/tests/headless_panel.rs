//! Deterministic headless tests: drive the panel through Rune's headless
//! `Runtime` (the same runtime `--snap` / `--tree` / `--script` use) and assert
//! on keys, roles and state — never on pixels or timing.

#![forbid(unsafe_code)]

use ginno_tray_panel_helper::panel::{self, Action, Panel, Tab};
use ginno_tray_panel_helper::protocol::{self, Command, Data, RunStatus, Theme, Tokens};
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

fn text_of(rt: &Runtime<Panel>, key: &str) -> String {
    fn find<'a>(node: &'a rune::rune_json::Value, key: &str) -> Option<&'a rune::rune_json::Value> {
        if node.get("key").and_then(rune::rune_json::Value::as_str) == Some(key) {
            return Some(node);
        }
        node.get("children")?
            .as_array()?
            .iter()
            .find_map(|c| find(c, key))
    }
    let tree = rt.accessibility_json();
    let node = find(&tree, key).unwrap_or_else(|| panic!("no element keyed {key}"));
    node.get("name")
        .and_then(rune::rune_json::Value::as_str)
        .unwrap_or_default()
        .to_owned()
}

#[test]
fn panel_has_title_status_tabs_token_card_and_three_buttons() {
    let rt = runtime();
    // Every element the UI contract names is laid out (`find` is None for unknown keys).
    for k in [
        "panel",
        "title",
        "status-dot",
        "status-label",
        "tab-usage",
        "tab-tasks",
        "card-tokens",
        "stat-input",
        "stat-output",
        "stat-calls",
        "stat-cache",
        "btn-tasks",
        "btn-main-window",
        "btn-quit",
    ] {
        assert!(rt.find(k).is_some(), "missing element {k}");
    }
    // Buttons are real buttons with accessible names (what a11y and screen readers see).
    for (k, name) in [
        ("btn-tasks", "任务中心"),
        ("btn-main-window", "主窗口"),
        ("btn-quit", "退出"),
    ] {
        let info = rt
            .find_by_role("button", name)
            .unwrap_or_else(|e| panic!("{k}: {e:?}"));
        assert_eq!(info.key.as_deref(), Some(k));
    }
    assert_eq!(text_of(&rt, "title"), "Ginno");
    assert_eq!(text_of(&rt, "status-label"), "Idle");
    assert_eq!(text_of(&rt, "session"), "no session");
    // No data yet: counters are 0 and cache shows "—" rather than a fake 0%.
    assert_eq!(text_of(&rt, "stat-input"), "0");
    assert_eq!(text_of(&rt, "stat-cache"), "—");
}

#[test]
fn tab_switch_replaces_body_but_keeps_actions() {
    let mut rt = runtime();
    assert!(rt.find("card-tokens").is_some());
    rt.click("tab-tasks");
    assert!(
        rt.find("card-tasks").is_some(),
        "tasks card after tapping tab-tasks"
    );
    assert!(
        rt.find("card-tokens").is_none(),
        "token card should be gone"
    );
    assert_eq!(rt.state.tab, Tab::Tasks);
    assert!(rt.find("btn-quit").is_some(), "actions stay on every tab");
    rt.click("tab-usage");
    assert!(rt.find("card-tokens").is_some());
}

#[test]
fn three_buttons_fire_on_press_in_order() {
    let mut rt = runtime();
    rt.click("btn-tasks");
    rt.click("btn-main-window");
    rt.click("btn-quit");
    assert_eq!(
        rt.state.actions,
        vec![Action::Tasks, Action::MainWindow, Action::Quit]
    );
    // Tapping the card body (not a button) registers nothing.
    rt.click("card-title");
    assert_eq!(rt.state.actions.len(), 3);
}

#[test]
fn data_updates_status_session_and_token_card() {
    let state = Panel {
        data: Data {
            status: RunStatus::Running,
            session: "sess-42".into(),
            tokens: Tokens {
                input: 12_400,
                output: 3_910,
                calls: 27,
                cache_hit_ratio: Some(0.62),
            },
            sessions: Vec::new(),
            running: Vec::new(),
        },
        ..Panel::default()
    };
    let mut rt = Runtime::new(state, panel::view, panel::SIZE, Env::new(true, 1.0));
    rt.frame(DT);
    assert_eq!(text_of(&rt, "status-label"), "Running");
    assert_eq!(text_of(&rt, "session"), "sess-42");
    assert_eq!(text_of(&rt, "stat-input"), "12.4k");
    assert_eq!(text_of(&rt, "stat-output"), "3.9k");
    assert_eq!(text_of(&rt, "stat-calls"), "27");
    assert_eq!(text_of(&rt, "stat-cache"), "62%");
}

#[test]
fn theme_switch_and_escape_keep_the_tree_stable() {
    let mut rt = runtime();
    let before = rt.accessibility_json().to_string();
    rt.key(KeyEvent::from(Key::Escape));
    rt.frame(DT);
    rt.state.theme = Theme::Light;
    rt.frame(DT);
    assert_eq!(
        rt.accessibility_json().to_string(),
        before,
        "theme must not change the tree shape"
    );
}

#[test]
fn ten_frames_are_deterministic() {
    let mut a = Runtime::new(
        Panel::default(),
        panel::view,
        panel::SIZE,
        Env::new(true, 1.0),
    );
    let mut b = Runtime::new(
        Panel::default(),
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

#[test]
fn fmt_tokens_compact_units() {
    assert_eq!(panel::fmt_tokens(0), "0");
    assert_eq!(panel::fmt_tokens(999), "999");
    assert_eq!(panel::fmt_tokens(1_000), "1.0k");
    assert_eq!(panel::fmt_tokens(12_400), "12.4k");
    assert_eq!(panel::fmt_tokens(1_000_000), "1.0M");
    assert_eq!(panel::fmt_tokens(2_500_000), "2.5M");
}

/// The command set the host will speak, pinned from outside the crate.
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
        protocol::parse_line(r#"{"cmd":"data","status":"waiting"}"#).unwrap(),
        Command::Data(Data {
            status: RunStatus::Waiting,
            ..Data::default()
        })
    );
    assert!(protocol::parse_line("garbage").is_err());
    assert!(
        protocol::parse_line(r#"{"cmd":"quit"}"#).is_err(),
        "no quit over the wire: exit is a panel button"
    );
}
