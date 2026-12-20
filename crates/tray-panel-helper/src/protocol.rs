//! The helper's line protocol — one JSON object per line, UTF-8, `\n`-terminated.
//!
//! ```text
//! {"cmd":"open"}                                  show the panel
//! {"cmd":"close"}                                 hide the panel
//! {"cmd":"theme","theme":"dark"|"light"}          switch palette
//! {"cmd":"data","status":"running","session":"…", "tokens":{"input":1,"output":2,"calls":3,"cache_hit_ratio":0.5}}
//! ```
//!
//! Parsing is a pure function so the protocol is unit-tested without a UI.
//! Unknown or malformed lines are reported on stderr (as `helper: …`) and never
//! kill the process: the host may be a newer Ginno sending fields this
//! prototype does not know yet.

use rune::rune_json::{self, Value};

/// Panel run status shown next to the title.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RunStatus {
    Idle,
    Running,
    Waiting,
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
    pub fn label(self) -> &'static str {
        match self {
            Self::Idle => "Idle",
            Self::Running => "Running",
            Self::Waiting => "Waiting",
            Self::Failed => "Failed",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Theme {
    Dark,
    Light,
    PixelDesktop,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Locale {
    #[default]
    Zh,
    En,
}

impl Locale {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "zh" | "zh-CN" => Some(Self::Zh),
            "en" | "en-US" => Some(Self::En),
            _ => None,
        }
    }
}

impl Theme {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "dark" => Some(Self::Dark),
            "light" => Some(Self::Light),
            "pixel-desktop" | "pixel" => Some(Self::PixelDesktop),
            _ => None,
        }
    }
}

/// Token usage card payload. Missing fields default to `0`; the card renders
/// `—` for a missing cache ratio rather than a fake `0%`.
#[derive(Debug, Clone, Copy, PartialEq, Default)]
pub struct Tokens {
    pub input: u64,
    pub output: u64,
    pub calls: u64,
    /// 0–1; `None` when the host did not send it.
    pub cache_hit_ratio: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct SessionRow {
    pub id: String,
    pub title: String,
    pub status: String,
    pub model: String,
    pub agent: String,
    pub updated: f64,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct RunningRow {
    pub id: String,
    pub title: String,
    pub kind: String,
    /// `running`, `waiting`, or `failed` controls the row status dot.
    pub status: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Data {
    pub status: RunStatus,
    pub session: String,
    pub locale: Locale,
    pub tokens: Tokens,
    pub sessions: Vec<SessionRow>,
    pub running: Vec<RunningRow>,
}

impl Default for Data {
    fn default() -> Self {
        Self {
            status: RunStatus::Idle,
            session: String::new(),
            locale: Locale::default(),
            tokens: Tokens::default(),
            sessions: Vec::new(),
            running: Vec::new(),
        }
    }
}

/// One parsed command.
#[derive(Debug, Clone, PartialEq)]
pub enum Command {
    Open,
    Close,
    Theme(Theme),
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
        "data" => Ok(Command::Data(parse_data(obj)?)),
        other => Err(ParseError::UnknownCmd(other.to_owned())),
    }
}

type Obj = [(String, Value)];

/// `Value::as_object` is a slice of pairs, not a map: a linear find is fine for
/// four-key protocol objects.
fn field<'a>(obj: &'a Obj, key: &str) -> Option<&'a Value> {
    obj.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

fn parse_session(v: &Value) -> Option<SessionRow> {
    let o = v.as_object()?;
    Some(SessionRow {
        id: field(o, "id")?.as_str()?.to_owned(),
        title: field(o, "title")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned(),
        status: field(o, "status")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned(),
        model: field(o, "model")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned(),
        agent: field(o, "agent")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned(),
        updated: field(o, "updated").and_then(Value::as_f64).unwrap_or(0.0),
    })
}
fn parse_running(v: &Value) -> Option<RunningRow> {
    let o = v.as_object()?;
    Some(RunningRow {
        id: field(o, "id")?.as_str()?.to_owned(),
        title: field(o, "title")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned(),
        kind: field(o, "kind")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned(),
        status: field(o, "status")
            .and_then(Value::as_str)
            .unwrap_or("running")
            .to_owned(),
    })
}

fn parse_data(obj: &Obj) -> Result<Data, ParseError> {
    let status = match field(obj, "status").and_then(Value::as_str) {
        None => RunStatus::Idle,
        Some(s) => RunStatus::parse(s).ok_or(ParseError::BadField("status"))?,
    };
    let session = field(obj, "session")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned();
    let locale = field(obj, "locale")
        .and_then(Value::as_str)
        .and_then(Locale::parse)
        .unwrap_or_default();
    let mut tokens = Tokens::default();
    if let Some(t) = field(obj, "tokens").and_then(Value::as_object) {
        let u = |k: &str| field(t, k).and_then(Value::as_u64).unwrap_or(0);
        tokens.input = u("input");
        tokens.output = u("output");
        tokens.calls = u("calls");
        tokens.cache_hit_ratio = field(t, "cache_hit_ratio").and_then(Value::as_f64);
    }
    let sessions = field(obj, "sessions")
        .and_then(Value::as_array)
        .map(|xs| xs.iter().filter_map(parse_session).collect())
        .unwrap_or_default();
    let running = field(obj, "running")
        .and_then(Value::as_array)
        .map(|xs| xs.iter().filter_map(parse_running).collect())
        .unwrap_or_default();
    Ok(Data {
        status,
        session,
        locale,
        tokens,
        sessions,
        running,
    })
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
                locale: Locale::Zh,
                tokens: Tokens {
                    input: 10,
                    output: 4,
                    calls: 2,
                    cache_hit_ratio: Some(0.5)
                },
                sessions: Vec::new(),
                running: Vec::new(),
            })
        );
        // `tokens` absent entirely → zeros and no ratio; `status` absent → idle.
        assert_eq!(
            parse_line(r#"{"cmd":"data"}"#).unwrap(),
            Command::Data(Data::default())
        );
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
            parse_line(r#"{"cmd":"theme","theme":"sepia"}"#),
            Err(ParseError::BadField("theme"))
        );
        assert_eq!(
            parse_line(r#"{"cmd":"data","status":"zap"}"#),
            Err(ParseError::BadField("status"))
        );
    }
}
