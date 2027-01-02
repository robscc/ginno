//! The helper's line protocol — one JSON object per line, UTF-8, `\n`-terminated.
//!
//! ```text
//! {"cmd":"open"}                                  show the panel
//! {"cmd":"close"}                                 hide the panel
//! {"cmd":"theme","theme":"dark"|"light"|"pixel-desktop"}   switch skin
//! {"cmd":"lang","lang":"en"|"zh"}                 switch labels
//! {"cmd":"data","status":"running","session":"…","agent":"…",
//!  "tokens":{"input":1,"output":2,"calls":3,"cache_hit_ratio":0.5,
//!            "daily":[{"date":"2026-12-20","input":1,"output":2,"calls":3}]},
//!  "sessions":[{"id":"…","title":"…","status":"chat","model":"…","agent":"…","updated":1734691200}],
//!  "running":[{"id":"…","title":"…","kind":"session"|"task","status":"running"|"waiting"}],
//!  "models":[{"provider":"…","model":"…","input":1,"output":2,"calls":3}]}
//! ```
//!
//! `data` carries a **summary only**: ids, titles, model and agent names, and
//! counts. Session bodies (messages, tool output) never travel this socket —
//! the panel is an overview, the main window is where content lives.
//!
//! Parsing is a pure function so the protocol is unit-tested without a UI.
//! Unknown or malformed lines are reported on stderr (as `helper: …`) and never
//! kill the process: the host may be a newer Ginno sending fields this helper
//! does not know yet.

use rune::rune_json::{self, Value};

/// Panel run status shown in the header. `Failed` means the shell could not
/// reach the sidecar — the panel says so instead of showing stale zeros.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum RunStatus {
    #[default]
    Idle,
    Running,
    /// A turn is paused on a question or a decision for the user.
    Waiting,
    /// The shell could not read the sidecar (not listening / request failed).
    Failed,
}

impl RunStatus {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "idle" => Some(Self::Idle),
            "running" => Some(Self::Running),
            "waiting" => Some(Self::Waiting),
            "failed" => Some(Self::Failed),
            _ => None,
        }
    }
    /// Wire name (also what `--tree` dumps carry for scripted checks).
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Idle => "idle",
            Self::Running => "running",
            Self::Waiting => "waiting",
            Self::Failed => "failed",
        }
    }
}

/// Skin. `PixelDesktop` is Ginno's paper-and-ink theme (always a light base).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Theme {
    #[default]
    Dark,
    Light,
    PixelDesktop,
}

impl Theme {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "dark" => Some(Self::Dark),
            "light" => Some(Self::Light),
            "pixel-desktop" => Some(Self::PixelDesktop),
            _ => None,
        }
    }
}

/// Label language. The helper defaults to English when the host never says.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Lang {
    #[default]
    En,
    Zh,
}

impl Lang {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "en" => Some(Self::En),
            "zh" => Some(Self::Zh),
            _ => None,
        }
    }
}

/// One label in both languages; `t(lang)` picks.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Tr(pub &'static str, pub &'static str);

impl Tr {
    pub fn t(self, lang: Lang) -> &'static str {
        match lang {
            Lang::En => self.0,
            Lang::Zh => self.1,
        }
    }
}

/// Token usage. Missing fields default to `0`; the card renders `—` for a
/// missing cache ratio rather than a fake `0%`.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct Tokens {
    pub input: u64,
    pub output: u64,
    pub calls: u64,
    /// 0–1; `None` when the host did not send it.
    pub cache_hit_ratio: Option<f64>,
    /// Trailing days ending today (the 7-day strip). Empty on an old sidecar.
    pub daily: Vec<DayTokens>,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct DayTokens {
    /// ISO date, `YYYY-MM-DD`.
    pub date: String,
    pub input: u64,
    pub output: u64,
    pub calls: u64,
}

impl DayTokens {
    pub fn total(&self) -> u64 {
        self.input + self.output
    }
}

/// A recent session (summary row).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct SessionRow {
    pub id: String,
    pub title: String,
    /// Session type as the sidecar reports it (`chat`, `agent`, …).
    pub status: String,
    pub model: String,
    pub agent: String,
    /// Epoch seconds of the last update, for a relative "2h" caption.
    pub updated: f64,
    pub schedule_run_id: Option<String>,
}

/// What a running row is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum RowKind {
    /// A session with a turn in flight.
    #[default]
    Session,
    Subagent,
    SideQuestion,
    /// A background command, including detached tasks.
    Task,
}

impl RowKind {
    fn parse(s: &str) -> Option<Self> {
        match s {
            "session" => Some(Self::Session),
            "subagent" => Some(Self::Subagent),
            "side_question" => Some(Self::SideQuestion),
            "task" => Some(Self::Task),
            _ => None,
        }
    }
}

/// How a running row sits.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum RowState {
    /// Streaming / executing.
    #[default]
    Running,
    /// Paused on the user (question / decision).
    Waiting,
}

impl RowState {
    fn parse(s: &str) -> Option<Self> {
        match s {
            "running" => Some(Self::Running),
            "waiting" => Some(Self::Waiting),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct RunningRow {
    pub id: String,
    pub title: String,
    pub kind: RowKind,
    pub state: RowState,
    pub open_id: Option<String>,
}

/// Provider/model share of the usage window (`路由`: where the tokens went).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct ModelRow {
    pub provider: String,
    pub model: String,
    pub input: u64,
    pub output: u64,
    pub calls: u64,
}

impl ModelRow {
    pub fn total(&self) -> u64 {
        self.input + self.output
    }
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct Data {
    pub status: RunStatus,
    /// Some sections carry last-good data while their latest fetch failed.
    pub stale: bool,
    /// The session the main window shows (header caption); may be empty.
    pub session: String,
    pub tokens: Tokens,
    pub sessions: Vec<SessionRow>,
    pub running: Vec<RunningRow>,
    pub models: Vec<ModelRow>,
}

/// One parsed command.
#[derive(Debug, Clone, PartialEq)]
pub enum Command {
    Open,
    Close,
    Theme(Theme),
    Lang(Lang),
    Data(Data),
}

/// Why a line was rejected.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ParseError {
    NotJson,
    MissingCmd,
    UnknownCmd(String),
    BadField(&'static str),
}

/// Parse one protocol line (with or without the trailing newline).
pub fn parse_line(line: &str) -> Result<Command, ParseError> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return Err(ParseError::NotJson);
    }
    let value = rune_json::parse_owned(trimmed).map_err(|_| ParseError::NotJson)?;
    parse_value(&value)
}

/// Parse an already-decoded JSON object (shared by the stdin and socket paths).
pub fn parse_value(value: &Value) -> Result<Command, ParseError> {
    let obj: &[(String, Value)] = value.as_object().ok_or(ParseError::NotJson)?;
    let cmd = field(obj, "cmd")
        .and_then(Value::as_str)
        .ok_or(ParseError::MissingCmd)?;
    match cmd {
        "open" => Ok(Command::Open),
        "close" => Ok(Command::Close),
        "theme" => {
            let theme = field(obj, "theme")
                .and_then(Value::as_str)
                .and_then(Theme::parse)
                .ok_or(ParseError::BadField("theme"))?;
            Ok(Command::Theme(theme))
        }
        "lang" => {
            let lang = field(obj, "lang")
                .and_then(Value::as_str)
                .and_then(Lang::parse)
                .ok_or(ParseError::BadField("lang"))?;
            Ok(Command::Lang(lang))
        }
        "data" => Ok(Command::Data(parse_data(obj)?)),
        other => Err(ParseError::UnknownCmd(other.to_owned())),
    }
}

type Obj = [(String, Value)];

/// `Value::as_object` is a slice of pairs, not a map: a linear find is fine for
/// the handful of keys in a protocol object.
fn field<'a>(obj: &'a Obj, key: &str) -> Option<&'a Value> {
    obj.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

fn str_field(obj: &Obj, key: &str) -> String {
    field(obj, key)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned()
}

fn u64_field(obj: &Obj, key: &str) -> u64 {
    field(obj, key).and_then(Value::as_u64).unwrap_or(0)
}

fn parse_session(v: &Value) -> Option<SessionRow> {
    let o = v.as_object()?;
    Some(SessionRow {
        id: field(o, "id")?.as_str()?.to_owned(),
        title: str_field(o, "title"),
        status: str_field(o, "status"),
        model: str_field(o, "model"),
        agent: str_field(o, "agent"),
        updated: field(o, "updated").and_then(Value::as_f64).unwrap_or(0.0),
        schedule_run_id: field(o, "schedule_run_id")
            .and_then(Value::as_str)
            .map(str::to_owned),
    })
}

fn parse_running(v: &Value) -> Option<RunningRow> {
    let o = v.as_object()?;
    Some(RunningRow {
        id: field(o, "id")?.as_str()?.to_owned(),
        title: str_field(o, "title"),
        kind: field(o, "kind")
            .and_then(Value::as_str)
            .and_then(RowKind::parse)
            .unwrap_or_default(),
        state: field(o, "status")
            .and_then(Value::as_str)
            .and_then(RowState::parse)
            .unwrap_or_default(),
        open_id: field(o, "open_id")
            .and_then(Value::as_str)
            .map(str::to_owned),
    })
}

fn parse_model(v: &Value) -> Option<ModelRow> {
    let o = v.as_object()?;
    Some(ModelRow {
        provider: str_field(o, "provider"),
        model: str_field(o, "model"),
        input: u64_field(o, "input"),
        output: u64_field(o, "output"),
        calls: u64_field(o, "calls"),
    })
}

fn parse_day(v: &Value) -> Option<DayTokens> {
    let o = v.as_object()?;
    Some(DayTokens {
        date: str_field(o, "date"),
        input: u64_field(o, "input"),
        output: u64_field(o, "output"),
        calls: u64_field(o, "calls"),
    })
}

fn parse_data(obj: &Obj) -> Result<Data, ParseError> {
    let status = match field(obj, "status").and_then(Value::as_str) {
        None => RunStatus::Idle,
        Some(s) => RunStatus::parse(s).ok_or(ParseError::BadField("status"))?,
    };
    let mut tokens = Tokens::default();
    if let Some(t) = field(obj, "tokens").and_then(Value::as_object) {
        tokens.input = u64_field(t, "input");
        tokens.output = u64_field(t, "output");
        tokens.calls = u64_field(t, "calls");
        tokens.cache_hit_ratio = field(t, "cache_hit_ratio").and_then(Value::as_f64);
        if let Some(days) = field(t, "daily").and_then(Value::as_array) {
            tokens.daily = days.iter().filter_map(parse_day).collect();
        }
    }
    let sessions = field(obj, "sessions")
        .and_then(Value::as_array)
        .map(|xs| xs.iter().filter_map(parse_session).collect())
        .unwrap_or_default();
    let running = field(obj, "running")
        .and_then(Value::as_array)
        .map(|xs| xs.iter().filter_map(parse_running).collect())
        .unwrap_or_default();
    let models = field(obj, "models")
        .and_then(Value::as_array)
        .map(|xs| xs.iter().filter_map(parse_model).collect())
        .unwrap_or_default();
    Ok(Data {
        status,
        stale: field(obj, "stale")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        session: str_field(obj, "session"),
        tokens,
        sessions,
        running,
        models,
    })
}

/// What the helper did on the user's behalf, mirrored to stderr for the shell:
/// `helper: action <name>`. Ids are opaque (`open-session <id>`): the shell
/// routes them to the same bridges as the tray menu and never parses them.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Action {
    Tasks,
    MainWindow,
    Quit,
    /// Escape (or a dismiss inside the panel) hid the overlay; the shell
    /// forgets it was visible so the next tray click opens instead of closing.
    Dismiss,
    OpenTask(String),
    StopTask(String),
    OpenSession(String),
    OpenScheduleRun(String),
    StopSession(String),
}

const ACTION_PREFIX: &str = "helper: action ";

impl Action {
    /// The exact stderr line the shell parses (`helper: action …`). One
    /// newline, ids as they are — session ids are opaque hex/uuid strings.
    pub fn line(&self) -> String {
        let body = match self {
            Self::Tasks => "tasks".to_owned(),
            Self::MainWindow => "main-window".to_owned(),
            Self::Quit => "quit".to_owned(),
            Self::Dismiss => "dismiss".to_owned(),
            Self::OpenTask(id) => format!("open-task {id}"),
            Self::StopTask(id) => format!("stop-task {id}"),
            Self::OpenSession(id) => format!("open-session {id}"),
            Self::OpenScheduleRun(id) => format!("open-schedule-run {id}"),
            Self::StopSession(id) => format!("stop-session {id}"),
        };
        format!("{ACTION_PREFIX}{body}\n")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_every_command() {
        assert_eq!(parse_line(r#"{"cmd":"open"}"#).unwrap(), Command::Open);
        assert_eq!(parse_line("{\"cmd\":\"close\"}\n").unwrap(), Command::Close);
        assert_eq!(
            parse_line(r#"{"cmd":"theme","theme":"light"}"#).unwrap(),
            Command::Theme(Theme::Light)
        );
        assert_eq!(
            parse_line(r#"{"cmd":"theme","theme":"pixel-desktop"}"#).unwrap(),
            Command::Theme(Theme::PixelDesktop)
        );
        assert_eq!(
            parse_line(r#"{"cmd":"lang","lang":"zh"}"#).unwrap(),
            Command::Lang(Lang::Zh)
        );
    }

    #[test]
    fn parses_data_with_defaults_for_missing_fields() {
        let cmd = parse_line(
            r#"{"cmd":"data","status":"running","session":"abc","tokens":{"input":10,"output":4,"calls":2,"cache_hit_ratio":0.5}}"#,
        )
        .unwrap();
        assert_eq!(
            cmd,
            Command::Data(Data {
                status: RunStatus::Running,
                session: "abc".into(),
                tokens: Tokens {
                    input: 10,
                    output: 4,
                    calls: 2,
                    cache_hit_ratio: Some(0.5),
                    daily: Vec::new(),
                },
                ..Data::default()
            })
        );
        // `tokens` absent entirely → zeros and no ratio; `status` absent → idle.
        assert_eq!(
            parse_line(r#"{"cmd":"data"}"#).unwrap(),
            Command::Data(Data::default())
        );
        // Old shell without `stale` → false; new shell's stale flag survives.
        assert_eq!(
            parse_line(r#"{"cmd":"data","stale":true}"#).unwrap(),
            Command::Data(Data {
                stale: true,
                ..Data::default()
            })
        );
    }

    #[test]
    fn parses_daily_sessions_running_and_models() {
        let cmd = parse_line(
            r#"{"cmd":"data","status":"waiting",
                "tokens":{"input":1,"output":2,"calls":3,"daily":[{"date":"2026-12-20","input":1,"output":2,"calls":3},{"date":"2026-12-19","input":0,"output":0,"calls":0}]},
                "sessions":[{"id":"s1","title":"T","status":"chat","model":"gpt","agent":"dev","updated":1734691200.5}],
                "running":[{"id":"s1","title":"T","kind":"session","status":"waiting"},{"id":"t1","title":"pnpm test","kind":"task","status":"running"}],
                "models":[{"provider":"openai","model":"gpt","input":10,"output":5,"calls":2}]}"#,
        )
        .unwrap();
        let Command::Data(d) = cmd else {
            panic!("not data")
        };
        assert_eq!(d.status, RunStatus::Waiting);
        assert_eq!(d.tokens.daily.len(), 2);
        assert_eq!(d.tokens.daily[1].total(), 0);
        let s = &d.sessions[0];
        assert_eq!(
            (s.id.as_str(), s.model.as_str(), s.agent.as_str()),
            ("s1", "gpt", "dev")
        );
        assert_eq!(s.updated, 1734691200.5);
        assert_eq!(d.running[0].kind, RowKind::Session);
        assert_eq!(d.running[0].state, RowState::Waiting);
        assert_eq!(d.running[1].kind, RowKind::Task);
        assert_eq!(d.running[1].state, RowState::Running);
        assert_eq!(d.models[0].total(), 15);
        // Rows without an id cannot be keyed stably; they are dropped, not indexed.
        let cmd = parse_line(r#"{"cmd":"data","running":[{"title":"no id"}]}"#).unwrap();
        let Command::Data(d) = cmd else {
            panic!("not data")
        };
        assert!(d.running.is_empty());
    }

    #[test]
    fn rejects_malformed_lines() {
        assert_eq!(parse_line("open"), Err(ParseError::NotJson));
        assert_eq!(parse_line(""), Err(ParseError::NotJson));
        assert_eq!(
            parse_line(r#"{"theme":"dark"}"#),
            Err(ParseError::MissingCmd)
        );
        assert_eq!(
            parse_line(r#"{"cmd":"nope"}"#),
            Err(ParseError::UnknownCmd("nope".into()))
        );
        assert_eq!(
            parse_line(r#"{"cmd":"theme","theme":"neon"}"#),
            Err(ParseError::BadField("theme"))
        );
        assert_eq!(
            parse_line(r#"{"cmd":"lang","lang":"fr"}"#),
            Err(ParseError::BadField("lang"))
        );
        assert_eq!(
            parse_line(r#"{"cmd":"data","status":"zap"}"#),
            Err(ParseError::BadField("status"))
        );
    }

    /// Every action round-trips through the exact stderr form the shell's
    /// `parse_action` accepts; ids pass through unchanged.
    #[test]
    fn action_lines_are_the_shell_wire_format() {
        assert_eq!(Action::Tasks.line(), "helper: action tasks\n");
        assert_eq!(Action::MainWindow.line(), "helper: action main-window\n");
        assert_eq!(Action::Quit.line(), "helper: action quit\n");
        assert_eq!(Action::Dismiss.line(), "helper: action dismiss\n");
        assert_eq!(
            Action::OpenSession("abc-123".into()).line(),
            "helper: action open-session abc-123\n"
        );
        assert_eq!(
            Action::StopSession("abc-123".into()).line(),
            "helper: action stop-session abc-123\n"
        );
    }

    #[test]
    fn status_names_round_trip() {
        for s in [
            RunStatus::Idle,
            RunStatus::Running,
            RunStatus::Waiting,
            RunStatus::Failed,
        ] {
            assert_eq!(RunStatus::parse(s.as_str()), Some(s));
        }
        assert_eq!(Lang::parse("en"), Some(Lang::En));
        assert_eq!(Lang::parse("de"), None);
        assert_eq!(Tr("Running", "运行中").t(Lang::En), "Running");
        assert_eq!(Tr("Running", "运行中").t(Lang::Zh), "运行中");
    }
}
