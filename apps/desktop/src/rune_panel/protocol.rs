//! Wire protocol the shell speaks to `ginno-tray-panel-helper`.
//!
//! The decoder is the helper's own `crates/tray-panel-helper/src/protocol.rs`:
//! one JSON object per line, UTF-8, `\n`-terminated; the socket answers one
//! line, `ok` or `err …`. This file is the encoder half — a pure function, so
//! the exact bytes that go on the socket are unit-tested here without a
//! helper process (the helper crate needs the 1.99.1 toolchain and Rune, which
//! the desktop crate must not pull in).
//!
//! ```text
//! {"cmd":"open"}                      show the panel
//! {"cmd":"close"}                     hide the panel
//! {"cmd":"theme","theme":"dark"}      dark | light | pixel-desktop
//! {"cmd":"lang","lang":"en"}          en | zh
//! {"cmd":"data","status":"running","session":"sess-42",
//!  "tokens":{"input":12400,"output":3910,"calls":27,"cache_hit_ratio":0.62,
//!            "daily":[{"date":"2026-12-20","input":1,"output":2,"calls":3}]},
//!  "sessions":[{"id":"…","title":"…","status":"chat","model":"…","agent":"…","updated":1734691200.0}],
//!  "running":[{"id":"…","title":"…","kind":"session"|"task","status":"running"|"waiting"}],
//!  "models":[{"provider":"…","model":"…","input":1,"output":2,"calls":3}]}
//! ```
//!
//! There is deliberately **no** `quit` on the wire: the helper exits only when
//! the shell kills it (`RunePanel::stop`). Button presses travel the other
//! way, on the helper's stderr: `helper: action tasks|main-window|quit|dismiss|
//! open-session <id>|stop-session <id>`. `data` carries a summary only — ids,
//! titles, counts — never session bodies.

use serde_json::{Map, Value};

/// Palette the helper renders. Ginno's Pixel theme is always a light base.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Theme {
    Dark,
    Light,
    PixelDesktop,
}

impl Theme {
    fn as_str(self) -> &'static str {
        match self {
            Self::Dark => "dark",
            Self::Light => "light",
            Self::PixelDesktop => "pixel-desktop",
        }
    }
}

/// Label language, from `settings.json` (`shell_lang`). English when unset.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum Locale {
    #[default]
    En,
    Zh,
}

impl Locale {
    /// Same decision as `shell_ui::pick`: `zh` → Chinese, anything else English.
    pub(crate) fn from_shell_lang(lang: &str) -> Self {
        if lang == "zh" {
            Self::Zh
        } else {
            Self::En
        }
    }
    fn as_str(self) -> &'static str {
        match self {
            Self::En => "en",
            Self::Zh => "zh",
        }
    }
}

/// Header status (helper protocol: `idle|running|waiting|failed`). `Failed`
/// means the sidecar could not be read; the panel then shows an offline
/// notice instead of stale rows.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum RunStatus {
    #[default]
    Idle,
    Running,
    Waiting,
    Failed,
}

impl RunStatus {
    /// The badge watcher only knows the running-turn count: no rows, no
    /// waiting signal — `waiting` needs `/api/running`.
    pub(crate) fn from_running(running: i64) -> Self {
        if running > 0 {
            Self::Running
        } else {
            Self::Idle
        }
    }
    /// From the `/api/running` report: a paused turn outranks a streaming one
    /// (the user is being waited on), rows outrank nothing.
    pub(crate) fn from_work(work: &super::data::RunningWork) -> Self {
        if !work.waiting.is_empty() {
            Self::Waiting
        } else if !work.sessions.is_empty() || !work.tasks.is_empty() {
            Self::Running
        } else {
            Self::Idle
        }
    }
    fn as_str(self) -> &'static str {
        match self {
            Self::Idle => "idle",
            Self::Running => "running",
            Self::Waiting => "waiting",
            Self::Failed => "failed",
        }
    }
}

/// Token usage card payload. Every field may be absent on the wire; the helper
/// defaults to 0 and renders `—` when `cache_hit_ratio` is missing.
#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct Tokens {
    pub input: u64,
    pub output: u64,
    pub calls: u64,
    /// 0–1; `None` → the card shows `—` rather than a fake 0%.
    pub cache_hit_ratio: Option<f64>,
    /// Trailing days ending today (the 7-day strip); empty on an old sidecar.
    pub daily: Vec<DayTokens>,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct DayTokens {
    /// ISO `YYYY-MM-DD`.
    pub date: String,
    pub input: u64,
    pub output: u64,
    pub calls: u64,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct SessionRow {
    pub id: String,
    pub title: String,
    /// Session type (`chat` / `agent` …).
    pub status: String,
    pub model: String,
    /// Agent display name; empty for a plain chat.
    pub agent: String,
    /// Epoch seconds of the last update.
    pub updated: f64,
    /// Scheduled shadow session replay target. Empty for ordinary sessions.
    pub schedule_run_id: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum RowKind {
    #[default]
    Session,
    Subagent,
    SideQuestion,
    Task,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum RowState {
    #[default]
    Running,
    Waiting,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct RunningRow {
    pub id: String,
    pub title: String,
    pub kind: RowKind,
    pub state: RowState,
    /// Session replay target. Tasks keep this empty and open by their id.
    pub open_id: Option<String>,
}

/// Provider/model share of the usage window (where the tokens went).
#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct ModelRow {
    pub provider: String,
    pub model: String,
    pub input: u64,
    pub output: u64,
    pub calls: u64,
}

/// Everything the `data` command carries. Resent in full on every update: the
/// helper replaces its state with the payload, so a partial object would zero
/// the token card.
#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct PanelData {
    pub status: RunStatus,
    /// True when at least one section shows last-good data because its latest
    /// fetch failed (the helper marks it so stale rows are distinguishable).
    pub stale: bool,
    pub session: String,
    pub tokens: Tokens,
    pub sessions: Vec<SessionRow>,
    pub running: Vec<RunningRow>,
    pub models: Vec<ModelRow>,
}

impl PanelData {
    pub(crate) const EMPTY: Self = Self {
        status: RunStatus::Idle,
        stale: false,
        session: String::new(),
        tokens: Tokens {
            input: 0,
            output: 0,
            calls: 0,
            cache_hit_ratio: None,
            daily: Vec::new(),
        },
        sessions: Vec::new(),
        running: Vec::new(),
        models: Vec::new(),
    };
}

/// `serde_json::Map::insert` without the `impl Into` ergonomics (the
/// desktop lock pins 1.0.150): keys become `String`, values `Value`.
fn put(map: &mut Map<String, Value>, key: &str, value: impl Into<Value>) {
    map.insert(key.to_owned(), value.into());
}

/// One command. `to_line` is what goes on the socket — nothing else is.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Command {
    Open,
    Close,
    Theme(Theme),
    Lang(Locale),
    Data(PanelData),
}

impl Command {
    pub(crate) fn to_value(&self) -> Value {
        let mut obj = Map::new();
        match self {
            Self::Open => {
                put(&mut obj, "cmd", "open");
            }
            Self::Close => {
                put(&mut obj, "cmd", "close");
            }
            Self::Theme(theme) => {
                put(&mut obj, "cmd", "theme");
                put(&mut obj, "theme", theme.as_str());
            }
            Self::Lang(locale) => {
                put(&mut obj, "cmd", "lang");
                put(&mut obj, "lang", locale.as_str());
            }
            Self::Data(data) => {
                put(&mut obj, "cmd", "data");
                put(&mut obj, "status", data.status.as_str());
                put(&mut obj, "stale", data.stale);
                put(&mut obj, "session", data.session.clone());
                let mut tokens = Map::new();
                put(&mut tokens, "input", data.tokens.input);
                put(&mut tokens, "output", data.tokens.output);
                put(&mut tokens, "calls", data.tokens.calls);
                if let Some(ratio) = data.tokens.cache_hit_ratio {
                    put(&mut tokens, "cache_hit_ratio", ratio);
                }
                put(
                    &mut tokens,
                    "daily",
                    Value::Array(
                        data.tokens
                            .daily
                            .iter()
                            .map(|d| {
                                let mut m = Map::new();
                                put(&mut m, "date", d.date.clone());
                                put(&mut m, "input", d.input);
                                put(&mut m, "output", d.output);
                                put(&mut m, "calls", d.calls);
                                Value::Object(m)
                            })
                            .collect(),
                    ),
                );
                put(&mut obj, "tokens", Value::Object(tokens));
                put(
                    &mut obj,
                    "sessions",
                    Value::Array(
                        data.sessions
                            .iter()
                            .map(|x| {
                                let mut m = Map::new();
                                put(&mut m, "id", x.id.clone());
                                put(&mut m, "title", x.title.clone());
                                put(&mut m, "status", x.status.clone());
                                put(&mut m, "model", x.model.clone());
                                put(&mut m, "agent", x.agent.clone());
                                put(&mut m, "updated", x.updated);
                                if let Some(run_id) = &x.schedule_run_id {
                                    put(&mut m, "schedule_run_id", run_id.clone());
                                }
                                Value::Object(m)
                            })
                            .collect(),
                    ),
                );
                put(
                    &mut obj,
                    "running",
                    Value::Array(
                        data.running
                            .iter()
                            .map(|x| {
                                let mut m = Map::new();
                                put(&mut m, "id", x.id.clone());
                                put(&mut m, "title", x.title.clone());
                                put(
                                    &mut m,
                                    "kind",
                                    match x.kind {
                                        RowKind::Session => "session",
                                        RowKind::Subagent => "subagent",
                                        RowKind::SideQuestion => "side_question",
                                        RowKind::Task => "task",
                                    },
                                );
                                if let Some(open_id) = &x.open_id {
                                    put(&mut m, "open_id", open_id.clone());
                                }
                                put(
                                    &mut m,
                                    "status",
                                    match x.state {
                                        RowState::Running => "running",
                                        RowState::Waiting => "waiting",
                                    },
                                );
                                Value::Object(m)
                            })
                            .collect(),
                    ),
                );
                put(
                    &mut obj,
                    "models",
                    Value::Array(
                        data.models
                            .iter()
                            .map(|x| {
                                let mut m = Map::new();
                                put(&mut m, "provider", x.provider.clone());
                                put(&mut m, "model", x.model.clone());
                                put(&mut m, "input", x.input);
                                put(&mut m, "output", x.output);
                                put(&mut m, "calls", x.calls);
                                Value::Object(m)
                            })
                            .collect(),
                    ),
                );
            }
        }
        Value::Object(obj)
    }

    /// One protocol line, `\n`-terminated, with no interior newline: serde
    /// escapes control characters and quotes inside `session`.
    pub(crate) fn to_line(&self) -> String {
        format!("{}\n", self.to_value())
    }

    /// Command name as it appears on the wire (for logs and `Send` errors).
    pub(crate) fn name(&self) -> &'static str {
        match self {
            Self::Open => "open",
            Self::Close => "close",
            Self::Theme(_) => "theme",
            Self::Lang(_) => "lang",
            Self::Data(_) => "data",
        }
    }
}

/// What the helper did on the user's behalf, reported on its stderr.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Action {
    Tasks,
    MainWindow,
    Quit,
    /// The panel hid itself (Escape): forget it was visible, send nothing.
    Dismiss,
    OpenTask(String),
    StopTask(String),
    OpenSession(String),
    OpenScheduleRun(String),
    StopSession(String),
}

const ACTION_PREFIX: &str = "helper: action ";
const OPEN_SESSION: &str = "open-session ";
const OPEN_SCHEDULE_RUN: &str = "open-schedule-run ";
const STOP_SESSION: &str = "stop-session ";
/// Longest id accepted on stderr; real ids are 32-char hex or uuids.
const MAX_ID_LEN: usize = 128;

/// Parse one stderr line of the helper. Only the exact `helper: action <name>`
/// forms count: Rune diagnostics, `helper: listening on …` and `helper: <parse
/// error>` are not actions, and a bare `action quit` (no prefix) is ignored so
/// a stray panic message can never quit the app. Ids are opaque but bounded:
/// no whitespace, ASCII word characters plus `-_.` only, non-empty.
pub(crate) fn parse_action(line: &str) -> Option<Action> {
    let name = line
        .trim_end_matches(['\r', '\n'])
        .strip_prefix(ACTION_PREFIX)?;
    if let Some(id) = name.strip_prefix("open-task ") {
        return valid_id(id).map(Action::OpenTask);
    }
    if let Some(id) = name.strip_prefix("stop-task ") {
        return valid_id(id).map(Action::StopTask);
    }
    if let Some(id) = name.strip_prefix(OPEN_SESSION) {
        return valid_id(id).map(Action::OpenSession);
    }
    if let Some(id) = name.strip_prefix(OPEN_SCHEDULE_RUN) {
        return valid_id(id).map(Action::OpenScheduleRun);
    }
    if let Some(id) = name.strip_prefix(STOP_SESSION) {
        return valid_id(id).map(Action::StopSession);
    }
    match name {
        "tasks" => Some(Action::Tasks),
        "main-window" => Some(Action::MainWindow),
        "quit" => Some(Action::Quit),
        "dismiss" => Some(Action::Dismiss),
        _ => None,
    }
}

fn valid_id(id: &str) -> Option<String> {
    if id.is_empty() || matches!(id, "." | "..") || id.len() > MAX_ID_LEN {
        return None;
    }
    let ok = id
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'));
    ok.then(|| id.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// The fixed-shape commands, byte for byte (what the helper's
    /// `protocol_command_set` test parses on the other side).
    #[test]
    fn open_close_theme_lang_encode_to_the_helper_wire_format() {
        assert_eq!(Command::Open.to_line(), "{\"cmd\":\"open\"}\n");
        assert_eq!(Command::Close.to_line(), "{\"cmd\":\"close\"}\n");
        assert_eq!(
            Command::Theme(Theme::Dark).to_line(),
            "{\"cmd\":\"theme\",\"theme\":\"dark\"}\n"
        );
        assert_eq!(
            Command::Theme(Theme::Light).to_line(),
            "{\"cmd\":\"theme\",\"theme\":\"light\"}\n"
        );
        assert_eq!(
            Command::Theme(Theme::PixelDesktop).to_line(),
            "{\"cmd\":\"theme\",\"theme\":\"pixel-desktop\"}\n"
        );
        assert_eq!(
            Command::Lang(Locale::En).to_line(),
            "{\"cmd\":\"lang\",\"lang\":\"en\"}\n"
        );
        assert_eq!(
            Command::Lang(Locale::Zh).to_line(),
            "{\"cmd\":\"lang\",\"lang\":\"zh\"}\n"
        );
    }

    /// The `data` payload must carry every field the helper's parser knows:
    /// a missing key would be defaulted on the helper side. Compared as parsed
    /// JSON (key order on the wire is irrelevant to the helper).
    #[test]
    fn data_carries_every_field_the_helper_renders() {
        let data = PanelData {
            status: RunStatus::Waiting,
            stale: true,
            session: "sess-42".into(),
            tokens: Tokens {
                input: 12_400,
                output: 3_910,
                calls: 27,
                cache_hit_ratio: Some(0.62),
                daily: vec![DayTokens {
                    date: "2026-12-20".into(),
                    input: 1_000,
                    output: 50,
                    calls: 4,
                }],
            },
            sessions: vec![SessionRow {
                id: "s1".into(),
                title: "T".into(),
                status: "chat".into(),
                model: "gpt".into(),
                agent: "dev".into(),
                updated: 1.5,
                schedule_run_id: None,
            }],
            running: vec![
                RunningRow {
                    id: "s1".into(),
                    title: "T".into(),
                    kind: RowKind::Session,
                    state: RowState::Waiting,
                    open_id: None,
                },
                RunningRow {
                    id: "t1".into(),
                    title: "pnpm test".into(),
                    kind: RowKind::Task,
                    state: RowState::Running,
                    open_id: None,
                },
            ],
            models: vec![ModelRow {
                provider: "openai".into(),
                model: "gpt".into(),
                input: 10,
                output: 5,
                calls: 2,
            }],
        };
        let value: Value = serde_json::from_str(Command::Data(data).to_line().trim_end()).unwrap();
        assert_eq!(
            value,
            json!({
                "cmd": "data",
                "status": "waiting",
                "stale": true,
                "session": "sess-42",
                "tokens": {"input": 12400, "output": 3910, "calls": 27, "cache_hit_ratio": 0.62,
                           "daily": [{"date": "2026-12-20", "input": 1000, "output": 50, "calls": 4}]},
                "sessions": [{"id": "s1", "title": "T", "status": "chat", "model": "gpt", "agent": "dev", "updated": 1.5}],
                "running": [{"id": "s1", "title": "T", "kind": "session", "status": "waiting"},
                            {"id": "t1", "title": "pnpm test", "kind": "task", "status": "running"}],
                "models": [{"provider": "openai", "model": "gpt", "input": 10, "output": 5, "calls": 2}]
            })
        );
    }

    /// No ratio → the key is absent (card shows `—`), never `null` or `0`.
    #[test]
    fn data_omits_a_missing_cache_ratio() {
        let value = Command::Data(PanelData::default()).to_value();
        assert_eq!(value["cmd"], "data");
        assert_eq!(value["status"], "idle");
        assert_eq!(value["session"], "");
        assert_eq!(value["tokens"]["input"], 0);
        assert_eq!(value["tokens"]["cache_hit_ratio"], Value::Null);
        assert!(value["tokens"].get("cache_hit_ratio").is_none());
        assert_eq!(value["tokens"]["daily"], json!([]));
        assert_eq!(value["sessions"], json!([]));
        assert_eq!(value["running"], json!([]));
        assert_eq!(value["models"], json!([]));
    }

    /// Titles are free text (frontend): they must not be able to break the
    /// one-line framing or inject a second command.
    #[test]
    fn free_text_cannot_break_line_framing() {
        let evil = "a\"b\\c\nd\n{\"cmd\":\"close\"}";
        let data = PanelData {
            session: evil.into(),
            sessions: vec![SessionRow {
                title: evil.into(),
                ..SessionRow::default()
            }],
            running: vec![RunningRow {
                title: evil.into(),
                ..RunningRow::default()
            }],
            ..PanelData::default()
        };
        let line = Command::Data(data).to_line();
        assert!(line.ends_with('\n'));
        assert_eq!(
            line.matches('\n').count(),
            1,
            "exactly one newline: {line:?}"
        );
        let parsed: Value = serde_json::from_str(line.trim_end()).unwrap();
        assert_eq!(parsed["session"], evil);
        assert_eq!(parsed["sessions"][0]["title"], evil);
        assert_eq!(parsed["running"][0]["title"], evil);
    }

    /// Today's token counts come from `/api/usage/overview` as u64 and can
    /// exceed 2^53 — they must stay integers on the wire (`as_u64` on the
    /// helper side, not a float).
    #[test]
    fn token_counts_stay_u64_on_the_wire() {
        let big = 9_005_199_254_740_993; // 2^53 + 1
        let data = PanelData {
            tokens: Tokens {
                input: big,
                output: 1,
                calls: u64::MAX,
                cache_hit_ratio: None,
                daily: Vec::new(),
            },
            ..PanelData::default()
        };
        let line = Command::Data(data).to_line();
        let parsed: Value = serde_json::from_str(line.trim_end()).unwrap();
        assert_eq!(parsed["tokens"]["input"].as_u64(), Some(big));
        assert_eq!(parsed["tokens"]["calls"].as_u64(), Some(u64::MAX));
        assert!(line.contains(&format!("\"input\":{big}")));
    }

    #[test]
    fn run_status_from_counts_and_from_the_running_report() {
        assert_eq!(RunStatus::from_running(0), RunStatus::Idle);
        assert_eq!(RunStatus::from_running(-1), RunStatus::Idle);
        assert_eq!(RunStatus::from_running(3), RunStatus::Running);
        let mut work = super::super::data::RunningWork::default();
        assert_eq!(RunStatus::from_work(&work), RunStatus::Idle);
        work.tasks.push(super::super::data::RunningTask {
            id: "t".into(),
            title: String::new(),
            command: String::new(),
        });
        assert_eq!(RunStatus::from_work(&work), RunStatus::Running);
        work.waiting.push(super::super::data::WaitingSession {
            id: "s".into(),
            ..Default::default()
        });
        assert_eq!(
            RunStatus::from_work(&work),
            RunStatus::Waiting,
            "a paused turn outranks a streaming one"
        );
    }

    #[test]
    fn locale_follows_shell_lang() {
        assert_eq!(Locale::from_shell_lang("zh"), Locale::Zh);
        assert_eq!(Locale::from_shell_lang("en"), Locale::En);
        assert_eq!(Locale::from_shell_lang(""), Locale::En);
        assert_eq!(Locale::default(), Locale::En);
    }

    /// Exactly the stderr lines `panel.rs` prints on a button press, and the
    /// dismiss the overlay reports on Escape; everything else on stderr is
    /// diagnostics. Ids pass through untouched; anything that could forge a
    /// different action (whitespace, extra words, junk) is rejected.
    #[test]
    fn action_lines_parse_only_the_exact_helper_form() {
        assert_eq!(parse_action("helper: action tasks\n"), Some(Action::Tasks));
        assert_eq!(
            parse_action("helper: action open-task t_123\n"),
            Some(Action::OpenTask("t_123".into()))
        );
        assert_eq!(
            parse_action("helper: action stop-task t_123\n"),
            Some(Action::StopTask("t_123".into()))
        );
        assert_eq!(parse_action("helper: action stop-task .."), None);
        assert_eq!(
            parse_action("helper: action main-window"),
            Some(Action::MainWindow)
        );
        assert_eq!(parse_action("helper: action quit\r\n"), Some(Action::Quit));
        assert_eq!(
            parse_action("helper: action dismiss\n"),
            Some(Action::Dismiss)
        );
        assert_eq!(
            parse_action("helper: action open-session abc-123\n"),
            Some(Action::OpenSession("abc-123".into()))
        );
        assert_eq!(
            parse_action("helper: action stop-session abc-123"),
            Some(Action::StopSession("abc-123".into()))
        );
        for noise in [
            "",
            "action quit",
            "helper: action",
            "helper: action quit now",
            "helper: action tasks extra",
            "helper: action Quit",
            "helper: listening on /tmp/x.sock",
            "helper: UnknownCmd(\"zz\")",
            "thread 'main' panicked at helper: action quit",
            "helper: action open-session",
            "helper: action open-session ",
            "helper: action open-session a b",
            "helper: action open-session a\nb",
            "helper: action open-session ../x",
            "helper: action open-session x;rm",
            "helper: action stop-session ",
            "helper: action stop-session 中文",
        ] {
            assert_eq!(parse_action(noise), None, "{noise:?}");
        }
        let long = "a".repeat(MAX_ID_LEN + 1);
        assert_eq!(
            parse_action(&format!("helper: action open-session {long}")),
            None
        );
        let max = "a".repeat(MAX_ID_LEN);
        assert_eq!(
            parse_action(&format!("helper: action open-session {max}")),
            Some(Action::OpenSession(max.clone()))
        );
    }
}
