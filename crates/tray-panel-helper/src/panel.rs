//! Panel state and view. Pure and synchronous: `view` only reads `Panel`, so
//! headless `--snap` / `--tree` / `--script` runs are deterministic.
//!
//! OpenCode Desktop's way of building a Rune surface, reused here:
//!
//! | Technique | Where |
//! |---|---|
//! | One retained state struct, rebuilt view every frame, `El::on_press` closes over nothing but the state | [`Panel`], [`Panel::apply`] |
//! | Components and semantic tokens only, never hand-rolled colours | `rune_kit` (`Button`, `IconButton`, `ListRow`, `Badge`, `shell::TabStrip`) + `rune_theme_opencode::kit(dark)` |
//! | Stable element keys so rows keep their node identity across data updates | [`keyed`] rows: `running-<id>`, `session-<id>` |
//! | Escape closes the surface wherever focus is | `El::on_escape` on the root |
//!
//! The shell owns the data: this file never fetches anything. It receives a
//! [`Data`] summary (ids, titles, counts — no message bodies) over the socket.

mod sample;
mod theme;
mod view;

pub use view::view;

use rune::{Key, KeyEvent, Tx};
use rune_kit::BadgeVariant;

use sample::{day, sample_model, sample_row, sample_session, sample_week};

use crate::protocol::{Action, Data, Lang, RowKind, RowState, RunStatus, Theme, Tr};

/// The header, tabs and footer stay fixed while longer lists scroll.
pub const SIZE: (f32, f32) = (340.0, 380.0);
const TAB_HEIGHT: f32 = 26.0;
const MAX_SESSION_ROWS: usize = 12;
const MAX_MODELS: usize = 3;

/// Which tab is selected. `id` is the wire/a11y/tab-strip identity.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Tab {
    #[default]
    Running,
    Sessions,
    Usage,
}

impl Tab {
    pub const ALL: [(&'static str, Tab, Tr); 3] = [
        ("running", Tab::Running, Tr("Running", "运行")),
        ("sessions", Tab::Sessions, Tr("Sessions", "会话")),
        ("usage", Tab::Usage, Tr("Usage", "用量")),
    ];

    pub fn id(self) -> &'static str {
        Self::ALL
            .iter()
            .find(|(_, t, _)| *t == self)
            .map(|(id, _, _)| *id)
            .unwrap_or("running")
    }

    pub fn label(self, lang: Lang) -> &'static str {
        Self::ALL
            .iter()
            .find(|(_, t, _)| *t == self)
            .map(|(_, _, tr)| tr.t(lang))
            .unwrap_or("Running")
    }

    pub fn parse(id: &str) -> Self {
        Self::ALL
            .iter()
            .find(|(i, _, _)| *i == id)
            .map(|(_, t, _)| *t)
            .unwrap_or(Self::Running)
    }
}

pub struct Panel {
    pub theme: Theme,
    pub lang: Lang,
    pub tab: Tab,
    pub data: Data,
    /// Hovered x index of the 7-day trend chart (`None` = pointer off the plot).
    pub usage_hover: Option<usize>,
    /// Hovered category of the model distribution chart.
    pub model_hover: Option<usize>,
    /// Every press is appended here (tests assert on the sequence, not just the last).
    pub actions: Vec<Action>,
}

impl Default for Panel {
    fn default() -> Self {
        Self {
            theme: Theme::Dark,
            lang: Lang::En,
            tab: Tab::Running,
            data: Data::default(),
            usage_hover: None,
            model_hover: None,
            actions: Vec::new(),
        }
    }
}

/// Stable element key for a row: the row keeps its node (focus, hover, scroll
/// anchor) across data refreshes because the key is the row's id, never its
/// position in the list.
fn keyed(prefix: &str, id: &str) -> String {
    // Ids are opaque hex/uuid strings; anything exotic is still a valid key,
    // keys only need to be unique among siblings.
    format!("{prefix}-{id}")
}

impl Panel {
    /// Named initial states for headless runs (`GINNO_TRAY_PANEL_SCENE=…`):
    /// an overlay owns its state, so Rune's `--scene` (which targets the host
    /// window's state) cannot reach it.
    pub fn scene(name: &str) -> Option<Self> {
        let mut p = Self::default();
        match name {
            "idle" | "default" | "en" => {}
            "running" => {
                p.set_running_sample();
                p.lang = Lang::En;
            }
            "zh" => {
                p.set_running_sample();
                p.lang = Lang::Zh;
            }
            "busy-zh" => {
                p.theme = Theme::Light;
                p.lang = Lang::Zh;
                p.data.status = RunStatus::Running;
                p.data.running = vec![
                    sample_row(
                        "c191cad0",
                        "工作区面板布局调整",
                        RowKind::Session,
                        RowState::Running,
                    ),
                    sample_row(
                        "6f173aec",
                        "会话回顾和断点恢复",
                        RowKind::Session,
                        RowState::Running,
                    ),
                    sample_row(
                        "t_42b830",
                        "运行桌面端回归测试",
                        RowKind::Task,
                        RowState::Running,
                    ),
                ];
                for i in 0..10 {
                    p.data.running.push(sample_row(
                        &format!("{i:02}470ef5"),
                        "核对项目的功能与测试覆盖",
                        RowKind::Subagent,
                        RowState::Running,
                    ));
                }
            }
            "waiting" => {
                p.data.status = RunStatus::Waiting;
                p.data.running = vec![sample_row(
                    "w",
                    "Review the migration plan?",
                    RowKind::Session,
                    RowState::Waiting,
                )];
                p.data.session = "sess-42".into();
            }
            "failed" => {
                p.data.status = RunStatus::Failed;
            }
            "sessions" => {
                p.set_running_sample();
                p.tab = Tab::Sessions;
            }
            "usage" => {
                p.set_running_sample();
                p.tab = Tab::Usage;
            }
            "light" => {
                p.set_running_sample();
                p.theme = Theme::Light;
            }
            "usage-light" => {
                p.set_running_sample();
                p.theme = Theme::Light;
                p.tab = Tab::Usage;
                // Realistic day totals so the y axis reads like production.
                p.data.tokens.daily = vec![
                    day("2026-12-15", 300_000_000, 120_000_000),
                    day("2026-12-16", 80_000_000, 60_000_000),
                    day("2026-12-17", 140_000_000, 90_000_000),
                    day("2026-12-18", 190_000_000, 80_000_000),
                    day("2026-12-19", 160_000_000, 70_000_000),
                    day("2026-12-20", 40_000_000, 30_000_000),
                    day("2026-12-21", 300_000_000, 145_000_000),
                ];
                p.data.tokens.input = 445_000_000;
                p.data.tokens.output = 770_100;
                p.data.tokens.calls = 1502;
                p.data.tokens.cache_hit_ratio = Some(0.96);
                p.data.models = vec![
                    sample_model(
                        "codex",
                        "codex/gpt-6.3-astra",
                        900_000_000,
                        234_900_000,
                        1200,
                    ),
                    sample_model("ccr", "ccr/deepseek-test", 300_000_000, 93_600_000, 300),
                ];
            }
            "pixel" => {
                p.set_running_sample();
                p.theme = Theme::PixelDesktop;
            }
            _ => return None,
        }
        Some(p)
    }

    fn set_running_sample(&mut self) {
        self.data.status = RunStatus::Running;
        self.data.session = "sess-42".into();
        self.data.tokens.input = 12_400;
        self.data.tokens.output = 3_910;
        self.data.tokens.calls = 27;
        self.data.tokens.cache_hit_ratio = Some(0.62);
        self.data.tokens.daily = sample_week();
        self.data.sessions = vec![
            sample_session("sess-42", "Tray panel P0", "gpt-5", "dev"),
            sample_session("sess-7", "", "claude", "review"),
            sample_session("sess-9", "Fix sidecar port", "deepseek", "dev"),
        ];
        self.data.running = vec![
            sample_row(
                "sess-42",
                "Tray panel P0",
                RowKind::Session,
                RowState::Running,
            ),
            sample_row("task-3", "pnpm test", RowKind::Task, RowState::Running),
        ];
        self.data.models = vec![
            sample_model("openai", "gpt-5", 10_000, 2_000, 20),
            sample_model("deepseek", "deepseek", 2_400, 1_910, 7),
        ];
    }

    /// Record what the user asked for and mirror it to stderr for the shell.
    pub fn apply(&mut self, action: Action) {
        eprint!("{}", action.line());
        self.actions.push(action);
    }

    /// Escape: the overlay hides itself and tells the shell so the shell's
    /// visibility mirror stays true to the screen.
    pub fn dismiss(&mut self, tx: &mut Tx) {
        self.apply(Action::Dismiss);
        tx.close_window();
    }

    /// `OverlaySpec::on_key`: Escape closes wherever focus is inside the panel.
    pub fn on_key(p: &mut Self, ev: &KeyEvent, tx: &mut Tx) -> bool {
        if matches!(ev.key, Key::Escape) {
            p.dismiss(tx);
            true
        } else {
            false
        }
    }
}

/// Format a token count compactly: `1.2k`, `3.4M`, `1.1B` above 1024M,
/// and plain below 1000. Keep this shared by KPI, charts and model rows.
pub fn fmt_tokens(n: u64) -> String {
    const BILLION_THRESHOLD: u64 = 1_024 * 1_000_000;
    if n > BILLION_THRESHOLD {
        format!("{:.1}B", n as f64 / 1_000_000_000.0)
    } else if n >= 1_000_000 {
        format!("{:.1}M", n as f64 / 1_000_000.0)
    } else if n >= 1_000 {
        format!("{:.1}k", n as f64 / 1_000.0)
    } else {
        n.to_string()
    }
}

/// Weekday initial for an ISO `YYYY-MM-DD` (S/M/T/W/T/F/S), independent of the
/// locale calendar: the strip labels days the way the usage grid does.
pub fn weekday(date: &str) -> &'static str {
    let parts: Vec<i64> = date
        .split('-')
        .filter_map(|p| p.parse::<i64>().ok())
        .collect();
    let [y, m, d] = parts[..] else { return "·" };
    if !(1..=12).contains(&m) {
        return "·";
    }
    // Sakamoto's method; 0 = Sunday.
    let table = [0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4];
    let y = if m < 3 { y - 1 } else { y };
    let dow = (y + y / 4 - y / 100 + y / 400 + table[(m - 1) as usize] + d).rem_euclid(7);
    ["S", "M", "T", "W", "T", "F", "S"][dow as usize]
}

fn status_variant(status: RunStatus) -> BadgeVariant {
    match status {
        RunStatus::Idle => BadgeVariant::Neutral,
        RunStatus::Running => BadgeVariant::Success,
        RunStatus::Waiting => BadgeVariant::Warning,
        RunStatus::Failed => BadgeVariant::Danger,
    }
}

fn status_label(data: &Data, lang: Lang) -> String {
    if data.status == RunStatus::Failed {
        return Tr("Offline", "离线").t(lang).into();
    }
    let waiting = data
        .running
        .iter()
        .filter(|r| r.state == RowState::Waiting)
        .count();
    let active = data.running.len() - waiting;
    let running_label = Tr("Running", "运行中").t(lang);
    let waiting_label = Tr("Waiting", "待处理").t(lang);
    match (active, waiting) {
        (0, 0) => match data.status {
            RunStatus::Running => running_label,
            RunStatus::Waiting => waiting_label,
            _ => Tr("Idle", "空闲").t(lang),
        }
        .into(),
        (_, 0) => format!("{running_label} {active}"),
        _ => format!("{running_label} {active} · {waiting_label} {waiting}"),
    }
}

/// Leading icon for each tab. Without one TabStrip still reserves the 16pt
/// lead slot and draws an empty rounded placeholder box.
// Tab icons intentionally keep their own colour. `TabItem::icon` normally
// inherits the tab text colour, which made the light panel look flat. These
// are compact static SVGs so they remain pixel-stable and bundle-free.
static TAB_RUNNING: rune::Icon = rune::Icon::svg(
    "ginno-tab-running",
    r###"<svg viewBox="0 0 16 16"><rect x="2.25" y="2.25" width="11.5" height="11.5" rx="2" fill="#e5f4ec" stroke="#3f8a57"/><path d="M5 6l2 2-2 2M8.5 10h2.5" fill="none" stroke="#3f8a57" stroke-linecap="round" stroke-linejoin="round"/></svg>"###,
);
static TAB_SESSIONS: rune::Icon = rune::Icon::svg(
    "ginno-tab-sessions",
    r###"<svg viewBox="0 0 16 16"><path d="M2.5 3.25h11a1.5 1.5 0 0 1 1.5 1.5v5.5a1.5 1.5 0 0 1-1.5 1.5H8l-2.75 2v-2H2.5A1.5 1.5 0 0 1 1 10.25v-5.5a1.5 1.5 0 0 1 1.5-1.5Z" fill="#eee9ff" stroke="#7357c7"/><path d="M4.5 6.5h7M4.5 8.75h4" fill="none" stroke="#7357c7" stroke-linecap="round"/></svg>"###,
);
static TAB_USAGE: rune::Icon = rune::Icon::svg(
    "ginno-tab-usage",
    r###"<svg viewBox="0 0 16 16"><rect x="2.25" y="2.25" width="11.5" height="11.5" rx="2" fill="#fff2d7" stroke="#b87918"/><path d="M5 10.75V8.5M8 10.75V5.5M11 10.75V7" fill="none" stroke="#b87918" stroke-width="1.25" stroke-linecap="round"/></svg>"###,
);

fn tab_icon(tab: Tab) -> &'static rune::Icon {
    match tab {
        Tab::Running => &TAB_RUNNING,
        Tab::Sessions => &TAB_SESSIONS,
        Tab::Usage => &TAB_USAGE,
    }
}
