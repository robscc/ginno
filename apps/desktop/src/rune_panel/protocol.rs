//! Wire protocol the shell speaks to `ginno-tray-panel-helper`.
//!
//! The decoder is the helper's own `crates/tray-panel-helper/src/protocol.rs`
//! (copied unchanged from PR #629, commit 08103072): one JSON object per line,
//! UTF-8, `\n`-terminated; the socket answers one line, `ok` or `err …`.
//! This file is the encoder half — a pure function, so the exact bytes that go
//! on the socket are unit-tested here without a helper process (the helper
//! crate needs the 1.99.1 toolchain and Rune, which the desktop crate must not
//! pull in).
//!
//! ```text
//! {"cmd":"open"}                      show the panel
//! {"cmd":"close"}                     hide the panel
//! {"cmd":"theme","theme":"dark"}      dark | light
//! {"cmd":"data","status":"running","session":"sess-42",
//!  "tokens":{"input":12400,"output":3910,"calls":27,"cache_hit_ratio":0.62}}
//! ```
//!
//! There is deliberately **no** `quit` on the wire: the helper exits only when
//! the shell kills it (`RunePanel::stop`). Button presses travel the other
//! way, on the helper's stderr: `helper: action tasks|main-window|quit`.

use serde_json::{Map, Value};

/// Palette the Rune helper renders.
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
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum Locale {
    #[default]
    Zh,
    En,
}
impl Locale {
    fn as_str(self) -> &'static str {
        match self {
            Self::Zh => "zh",
            Self::En => "en",
        }
    }
}

/// Run status shown next to the title.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum RunStatus {
    #[default]
    Idle,
    Running,
    Waiting,
    Failed,
}
impl RunStatus {
    pub(crate) fn from_running(running: i64) -> Self {
        if running > 0 {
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

/// Token card payload. Every field may be absent on the wire; the helper
/// defaults to 0 and renders `—` when `cache_hit_ratio` is missing.
#[derive(Debug, Clone, Copy, PartialEq, Default)]
pub(crate) struct Tokens {
    pub input: u64,
    pub output: u64,
    pub calls: u64,
    /// 0–1; `None` → the card shows `—` rather than a fake 0%.
    pub cache_hit_ratio: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct SessionRow {
    pub id: String,
    pub title: String,
    pub status: String,
    pub model: String,
    pub agent: String,
    pub updated: f64,
}
#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct RunningRow {
    pub id: String,
    pub title: String,
    pub kind: String,
    pub status: String,
}

/// Everything the `data` command carries. Resent in full on every update: the
/// helper replaces its state with the payload, so a partial object would zero
/// the token card.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct PanelData {
    pub status: RunStatus,
    pub session: String,
    pub locale: Locale,
    pub tokens: Tokens,
    pub sessions: Vec<SessionRow>,
    pub running: Vec<RunningRow>,
}

impl PanelData {
    pub(crate) const EMPTY: Self = Self {
        status: RunStatus::Idle,
        session: String::new(),
        locale: Locale::Zh,
        tokens: Tokens {
            input: 0,
            output: 0,
            calls: 0,
            cache_hit_ratio: None,
        },
        sessions: Vec::new(),
        running: Vec::new(),
    };
}

impl Default for PanelData {
    fn default() -> Self {
        Self::EMPTY
    }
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
            Self::Data(data) => {
                put(&mut obj, "cmd", "data");
                put(&mut obj, "status", data.status.as_str());
                put(&mut obj, "session", data.session.clone());
                put(&mut obj, "locale", data.locale.as_str());
                let mut tokens = Map::new();
                put(&mut tokens, "input", data.tokens.input);
                put(&mut tokens, "output", data.tokens.output);
                put(&mut tokens, "calls", data.tokens.calls);
                if let Some(ratio) = data.tokens.cache_hit_ratio {
                    put(&mut tokens, "cache_hit_ratio", ratio);
                }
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
                                put(&mut m, "kind", x.kind.clone());
                                put(&mut m, "status", x.status.clone());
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
            Self::Data(_) => "data",
        }
    }
}

/// Button press reported by the helper on stderr.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Action {
    Tasks,
    MainWindow,
    Quit,
    Session(String),
    Task(String),
}

const ACTION_PREFIX: &str = "helper: action ";

/// Parse one stderr line of the helper. Only the exact
/// `helper: action <name>` form counts: Rune diagnostics,
/// `helper: listening on …` and `helper: <parse error>` are not actions, and
/// a bare `action quit` (no prefix) is ignored so a stray panic message can
/// never quit the app.
pub(crate) fn parse_action(line: &str) -> Option<Action> {
    let name = line
        .trim_end_matches(['\r', '\n'])
        .strip_prefix(ACTION_PREFIX)?;
    match name {
        "tasks" => Some(Action::Tasks),
        "main-window" => Some(Action::MainWindow),
        "quit" => Some(Action::Quit),
        session if session.starts_with("session ") && session.len() > "session ".len() => {
            Some(Action::Session(session["session ".len()..].to_owned()))
        }
        task if task.starts_with("task ") && task.len() > "task ".len() => {
            Some(Action::Task(task["task ".len()..].to_owned()))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// The three fixed-shape commands, byte for byte (what the helper's
    /// `protocol_command_set` test parses on the other side).
    #[test]
    fn open_close_theme_encode_to_the_helper_wire_format() {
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
    }

    /// The `data` payload must carry every field the helper's parser knows:
    /// a missing key would be defaulted to 0 on the helper side. Compared as
    /// parsed JSON (key order on the wire is irrelevant to the helper).
    #[test]
    fn data_carries_status_session_and_every_token_field() {
        let data = PanelData {
            status: RunStatus::Running,
            session: "sess-42".into(),
            locale: Locale::Zh,
            tokens: Tokens {
                input: 12_400,
                output: 3_910,
                calls: 27,
                cache_hit_ratio: Some(0.62),
            },
            sessions: Vec::new(),
            running: Vec::new(),
        };
        let line = Command::Data(data).to_line();
        let value: Value = serde_json::from_str(line.trim_end()).unwrap();
        assert_eq!(
            value,
            json!({
                "cmd": "data",
                "status": "running",
                "session": "sess-42",
                "locale": "en",
                "tokens": {"input": 12400, "output": 3910, "calls": 27, "cache_hit_ratio": 0.62},
                "sessions": [],
                "running": []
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
    }

    /// `session` is free text (frontend titles): it must not be able to break
    /// the one-line framing or inject a second command.
    #[test]
    fn session_text_cannot_break_line_framing() {
        let data = PanelData {
            session: "a\"b\\c\nd\n{\"cmd\":\"close\"}".into(),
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
        assert_eq!(parsed["session"], "a\"b\\c\nd\n{\"cmd\":\"close\"}");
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
    fn run_status_follows_the_running_count() {
        assert_eq!(RunStatus::from_running(0), RunStatus::Idle);
        assert_eq!(RunStatus::from_running(-1), RunStatus::Idle);
        assert_eq!(RunStatus::from_running(3), RunStatus::Running);
    }

    /// Exactly the stderr lines `panel.rs` prints on a button press. The
    /// helper's `--script` run showed `helper: action tasks|main-window|quit`
    /// in that order; everything else on stderr is diagnostics.
    #[test]
    fn action_lines_parse_only_the_exact_helper_form() {
        assert_eq!(parse_action("helper: action tasks\n"), Some(Action::Tasks));
        assert_eq!(
            parse_action("helper: action main-window"),
            Some(Action::MainWindow)
        );
        assert_eq!(parse_action("helper: action quit\r\n"), Some(Action::Quit));
        assert_eq!(
            parse_action("helper: action session sess-42"),
            Some(Action::Session("sess-42".into()))
        );
        assert_eq!(
            parse_action("helper: action task task-7"),
            Some(Action::Task("task-7".into()))
        );
        for noise in [
            "",
            "action quit",
            "helper: action",
            "helper: action quit now",
            "helper: action tasks extra",
            "helper: listening on /tmp/x.sock",
            "helper: UnknownCmd(\"zz\")",
            "thread 'main' panicked at helper: action quit",
            "helper: action Quit",
        ] {
            assert_eq!(parse_action(noise), None, "{noise:?}");
        }
    }
}
