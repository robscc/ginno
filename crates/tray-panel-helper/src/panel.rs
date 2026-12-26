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

use std::sync::OnceLock;

use rune::tok::space;
use rune::{col, el, row, spacer, text, Color, Cx, El, Key, KeyEvent, Tx};
use rune_kit::shell::{TabItem, TabOrientation, TabOverflow, TabStrip};
use rune_kit::{
    Badge, BadgeVariant, Button, ButtonVariant, ControlSize, IconButton, IconButtonVariant, Kit,
    LineChart, ListRow, Radius,
};
use rune_theme_opencode::icons as ic;

use crate::protocol::{Action, Data, DayTokens, Lang, RowKind, RowState, RunStatus, Theme, Tr};

/// Panel size in points. Every tab is designed to fit this surface without
/// an internal scroll view or clipped footer.
pub const SIZE: (f32, f32) = (340.0, 380.0);
const TAB_HEIGHT: f32 = 26.0;
/// Rows shown per list; the shell already trims, this is the hard ceiling.
/// Running rows carry a stop button and stay compact; sessions are a plain
/// scrollable list and mirror the shell's recent window.
const MAX_ROWS: usize = 4;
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

fn sample_session(id: &str, title: &str, model: &str, agent: &str) -> crate::protocol::SessionRow {
    crate::protocol::SessionRow {
        id: id.into(),
        title: title.into(),
        status: "chat".into(),
        model: model.into(),
        agent: agent.into(),
        updated: 1_734_691_200.0,
        schedule_run_id: None,
    }
}

fn sample_row(
    id: &str,
    title: &str,
    kind: RowKind,
    state: RowState,
) -> crate::protocol::RunningRow {
    crate::protocol::RunningRow {
        id: id.into(),
        title: title.into(),
        kind,
        state,
        open_id: None,
    }
}

fn sample_model(
    provider: &str,
    model: &str,
    input: u64,
    output: u64,
    calls: u64,
) -> crate::protocol::ModelRow {
    crate::protocol::ModelRow {
        provider: provider.into(),
        model: model.into(),
        input,
        output,
        calls,
    }
}

fn day(date: &str, input: u64, output: u64) -> DayTokens {
    DayTokens {
        date: date.into(),
        input,
        output,
        calls: 0,
    }
}

fn sample_week() -> Vec<DayTokens> {
    let totals = [3.1e6, 7.4e6, 2.2e6, 9.8e6, 5.5e6, 0.0, 16.3e6];
    [
        "2026-12-14",
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-19",
        "2026-12-20",
    ]
    .iter()
    .zip(totals)
    .map(|(date, total)| {
        let input = (total * 0.9) as u64;
        DayTokens {
            date: (*date).to_owned(),
            input,
            output: total as u64 - input,
            calls: (total / 400_000.0) as u64,
        }
    })
    .collect()
}

// ---- theme ---------------------------------------------------------------------

fn srgb(r: u8, g: u8, b: u8) -> Color {
    Color::srgb_u8(r, g, b)
}

/// The kit for a skin. Dark and light are OpenCode's resolved tokens; the
/// pixel skin is Ginno's paper-and-ink palette (`themes/pixel-desktop/theme.css`)
/// derived through the same OKLab pipeline so components stay accessible.
/// The panel is a compact menu-bar surface: OpenCode's 11pt `small` scale
/// reads cramped in Chinese on a 1x display (row titles / captions / button
/// labels), so lift it one point and drop the 0.05 tracking (it only helps
/// all-caps Latin, not mixed CJK). Everything else keeps OpenCode's metrics.
/// The panel reads as chrome, not as a document: keep every role at regular
/// weight (2026-12-21 feedback — titles, tab labels, row titles and buttons
/// were all rendering medium/semibold and the surface felt heavy).
fn tune_typography(mut k: Kit) -> Kit {
    for role in [
        &mut k.ty.ui,
        &mut k.ty.ui_medium,
        &mut k.ty.ui_compact,
        &mut k.ty.small,
        &mut k.ty.small_medium,
        &mut k.ty.body,
        &mut k.ty.body_medium,
        &mut k.ty.text_small,
        &mut k.ty.text_small_medium,
        &mut k.ty.text_xsmall,
        &mut k.ty.text_xsmall_medium,
        &mut k.ty.mono,
    ] {
        role.weight = 400.0;
    }
    k.ty.small = k.ty.small.lh(16.0);
    k.ty.small_medium = k.ty.small_medium.lh(16.0);
    k
}

/// Pixel Desktop uses the compact tray scale from the HTML reference. Keep
/// Chinese labels readable while removing the extra document-sized whitespace.
fn tune_pixel_typography(mut k: Kit) -> Kit {
    k = tune_typography(k);
    k.ty.ui = rune::TextStyle::new(11.0, 400.0).lh(15.0);
    k.ty.ui_medium = rune::TextStyle::new(11.0, 400.0).lh(15.0);
    k.ty.ui_compact = rune::TextStyle::new(10.0, 400.0).lh(14.0);
    k.ty.small = rune::TextStyle::new(11.0, 400.0).lh(15.0);
    k.ty.small_medium = rune::TextStyle::new(11.0, 400.0).lh(15.0);
    k.ty.body = rune::TextStyle::new(12.0, 400.0).lh(16.0);
    k.ty.body_medium = rune::TextStyle::new(12.0, 400.0).lh(16.0);
    k.ty.text_small = rune::TextStyle::new(11.0, 400.0).lh(15.0);
    k.ty.text_small_medium = rune::TextStyle::new(11.0, 400.0).lh(15.0);
    k.ty.text_xsmall = rune::TextStyle::new(10.0, 400.0).lh(14.0);
    k.ty.text_xsmall_medium = rune::TextStyle::new(10.0, 400.0).lh(14.0);
    k
}

fn kit(theme: Theme) -> &'static Kit {
    match theme {
        Theme::Dark => {
            static DARK: OnceLock<Kit> = OnceLock::new();
            DARK.get_or_init(|| tune_typography(rune_theme_opencode::kit(true).clone()))
        }
        Theme::Light => {
            static LIGHT: OnceLock<Kit> = OnceLock::new();
            LIGHT.get_or_init(|| {
                // design-mocks/tray-panel-optimized.html palette: paper-white
                // panel, grey KPI tiles without borders, one warm amber accent
                // for charts and the active tab, neutral grey chrome.
                let mut k = tune_typography(rune_theme_opencode::kit(false).clone());
                k.c.bg_base = srgb(255, 255, 255);
                k.c.bg_deep = srgb(247, 247, 246);
                k.c.layer_01 = srgb(247, 247, 246);
                k.c.layer_02 = srgb(238, 238, 236);
                k.c.layer_03 = srgb(232, 232, 230);
                k.c.layer_04 = srgb(200, 200, 195);
                k.c.bg_button_neutral = srgb(255, 255, 255);
                k.c.text_base = srgb(32, 32, 31);
                k.c.text_muted = srgb(121, 121, 117);
                k.c.text_faint = srgb(150, 150, 145);
                k.c.text_accent = srgb(154, 107, 18);
                k.c.icon_base = srgb(32, 32, 31);
                k.c.icon_muted = srgb(121, 121, 117);
                k.c.icon_faint = srgb(150, 150, 145);
                k.c.icon_accent = srgb(154, 107, 18);
                k.c.border_muted = srgb(237, 237, 235);
                k.c.border_base = srgb(229, 229, 225);
                k.c.border_strong = srgb(200, 200, 195);
                k.c.border_weak = srgb(237, 237, 235);
                k.c.bg_accent = srgb(184, 135, 44);

                k.c.hover = srgb(238, 238, 236);
                k.c.pressed = srgb(232, 232, 230);
                k.c.surface_base = srgb(255, 255, 255);
                k.c.surface_weak = srgb(247, 247, 246);
                k.c.surface_hover = srgb(238, 238, 236);
                k.c.surface_raised = srgb(255, 255, 255);
                k.c.text_strong = srgb(32, 32, 31);
                k.c.text_weak = srgb(121, 121, 117);
                k.c.success.fg = srgb(63, 138, 87);
                k.c.success.icon = srgb(63, 138, 87);
                k.radius = Radius {
                    xs: 4.0,
                    sm: 6.0,
                    md: 8.0,
                    lg: 10.0,
                    xl: 11.0,
                };
                k
            })
        }
        Theme::PixelDesktop => {
            static PIXEL: OnceLock<Kit> = OnceLock::new();
            PIXEL.get_or_init(|| {
                // OpenCode's light metrics (type scale, control sizes) with
                // Ginno's paper-and-ink colours: same layout, flat chrome.
                let mut k = tune_pixel_typography(rune_theme_opencode::kit(false).clone());
                k.c.bg_base = srgb(251, 250, 247);
                k.c.bg_deep = srgb(240, 237, 246);
                k.c.layer_01 = srgb(243, 240, 250);
                k.c.layer_02 = srgb(229, 226, 237);
                k.c.layer_03 = srgb(229, 226, 237);
                k.c.layer_04 = srgb(120, 115, 139);
                k.c.bg_button_neutral = srgb(251, 250, 247);
                k.c.text_base = srgb(37, 34, 56);
                k.c.text_muted = srgb(98, 93, 114);
                k.c.text_faint = srgb(139, 134, 151);
                k.c.text_accent = srgb(84, 66, 155);
                k.c.icon_base = srgb(37, 34, 56);
                k.c.icon_muted = srgb(86, 78, 100);
                k.c.icon_faint = srgb(101, 93, 114);
                k.c.icon_accent = srgb(84, 66, 155);
                k.c.border_base = srgb(120, 115, 139);
                k.c.border_muted = srgb(199, 193, 212);
                k.c.border_strong = srgb(72, 64, 92);
                k.c.bg_accent = srgb(84, 66, 155);
                k.radius = Radius {
                    xs: 0.0,
                    sm: 2.0,
                    md: 2.0,
                    lg: 2.0,
                    xl: 2.0,
                };
                k
            })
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

fn status_label(status: RunStatus, lang: Lang) -> &'static str {
    match status {
        RunStatus::Idle => Tr("Idle", "空闲").t(lang),
        RunStatus::Running => Tr("Running", "运行中").t(lang),
        RunStatus::Waiting => Tr("Waiting", "待决策").t(lang),
        RunStatus::Failed => Tr("Offline", "离线").t(lang),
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

// ---- view -----------------------------------------------------------------------

/// The panel's element tree. Keys are stable so headless `--script` and the
/// tests can target them: `panel`, `title`, `status`, `session`, `tabs`,
/// `t-running`/`t-sessions`/`t-usage` (TabStrip ids), `card-running`,
/// `running-<id>`, `stop-<id>`, `card-sessions`, `session-<id>`, `card-usage`,
/// `stat-input`, `stat-output`, `stat-calls`, `stat-cache`, `bar-<date>`,
/// `model-<n>`, `btn-tasks`, `btn-main-window`.
pub fn view(p: &Panel, _: &mut Cx<Panel>) -> El {
    let k = kit(p.theme);
    let c = &k.c;
    let lang = p.lang;

    let strip = TabStrip::new("tabs", TabOrientation::Horizontal)
        .tabs(Tab::ALL.iter().map(|(id, tab, tr)| {
            TabItem::<Panel>::new(*id, tr.t(lang))
                .icon(tab_icon(*tab))
                .closable(false)
        }))
        .active(Some(p.tab.id()))
        .row_height(TAB_HEIGHT)
        // The strip cannot see its parent's width from inside the view; hand it
        // the body width so three short tabs share the row instead of each
        // taking the 224pt titlebar maximum and scrolling sideways.
        .viewport_width(Some(SIZE.0 - 2.0 * space::S3))
        .overflow(TabOverflow::ShrinkThenScroll {
            min_width: 72.0,
            max_width: 104.0,
            pinned_width: 36.0,
            fade_width: 16.0,
        })
        .on_select(|s: &mut Panel, id: &str, _: &mut Tx| {
            s.tab = Tab::parse(id);
            // Hover state belongs to the tab it was taken on; never carry a
            // stale index into a chart with a different band count.
            s.usage_hover = None;
            s.model_hover = None;
        })
        .build(k);

    // Header: brand + run status, then the session the main window shows when
    // the shell knows one (no caption element otherwise — a placeholder would
    // read like state).
    let mut header = row()
        .key("header")
        .w_full()
        .gap(space::S2)
        .center_y()
        .child(
            text("Ginno")
                .key("title")
                .font(k.ty.body_medium)
                .color(c.text_base),
        )
        .child(
            Badge::new(status_label(p.data.status, lang))
                .variant(status_variant(p.data.status))
                .a11y_label(status_label(p.data.status, lang))
                .build(k)
                .key("status"),
        )
        .child(spacer().key("spacer-header"));
    if p.data.stale {
        header = header.child(
            Badge::new(Tr("Stale", "数据过期").t(lang))
                .variant(BadgeVariant::Warning)
                .a11y_label(Tr("Showing last known data", "显示上次成功的数据").t(lang))
                .build(k)
                .key("stale"),
        );
    }
    if !p.data.session.is_empty() {
        header = header.child(
            text(p.data.session.clone())
                .key("session")
                .font(k.ty.text_xsmall)
                .color(c.text_faint)
                .truncate()
                .shrink(),
        );
    }

    col()
        .key("panel")
        .w_full()
        .h_full()
        .padding(12.0)
        .gap(8.0)
        .radius(k.radius.lg)
        .fill(c.bg_base)
        .border(1.0, c.border_base)
        .on_escape(|s: &mut Panel, tx: &mut Tx| s.dismiss(tx))
        .child(header)
        .child(strip)
        .child(match p.tab {
            Tab::Running => running_card(p, k),
            Tab::Sessions => sessions_card(p, k),
            Tab::Usage => usage_card(p, k),
        })
        // Actions: the same three bridges as the tray menu.
        .child(
            row()
                .key("actions")
                .w_full()
                .gap(space::S2)
                .center_y()
                .child(
                    Button::new(Tr("Tasks", "任务中心").t(lang))
                        .variant(ButtonVariant::Neutral)
                        .control_size(ControlSize::Small)
                        .on_press(|s: &mut Panel| s.apply(Action::Tasks))
                        .build(k)
                        .key("btn-tasks"),
                )
                .child(
                    Button::new(Tr("Main window", "主窗口").t(lang))
                        .variant(ButtonVariant::Ghost)
                        .control_size(ControlSize::Small)
                        .on_press(|s: &mut Panel| s.apply(Action::MainWindow))
                        .build(k)
                        .key("btn-main-window"),
                )
                .child(spacer().key("spacer-actions")),
        )
}

/// A vertical viewport that takes the body's remaining height.
fn body(key: &str, k: &Kit) -> El {
    col()
        .key(key.to_owned())
        .w_full()
        .grow(1.0)
        .min_h(0.0)
        .gap(1.0)
        .padding(space::S1)
        .radius(k.radius.md)
        .fill(k.c.bg_deep)
}

fn empty_state(text_: &str, k: &Kit) -> El {
    el().key("empty")
        .w_full()
        .grow(1.0)
        .min_h(72.0)
        .center()
        .child(
            text(text_.to_owned())
                .key("empty-text")
                .font(k.ty.text_small)
                .color(k.c.text_faint),
        )
}

/// Row dot: running = success, waiting = warning.
fn state_dot(state: RowState, k: &Kit) -> El {
    let color = match state {
        RowState::Running => k.c.success.icon,
        RowState::Waiting => k.c.warning.icon,
    };
    el().key("dot")
        .size(7.0, 7.0)
        .radius(4.0)
        .fill(color)
        .a11y_hidden()
}

fn kind_caption(kind: RowKind, lang: Lang) -> &'static str {
    match kind {
        RowKind::Session => Tr("Session", "会话").t(lang),
        RowKind::Task => Tr("Background task", "后台任务").t(lang),
    }
}

fn title_or(text_: &str, fallback: &str) -> String {
    if text_.trim().is_empty() {
        fallback.to_owned()
    } else {
        text_.to_owned()
    }
}

fn running_card(p: &Panel, k: &Kit) -> El {
    let lang = p.lang;
    let mut body = body("card-running", k);
    if p.data.status == RunStatus::Failed {
        return body.child(
            el().key("offline")
                .w_full()
                .padding(space::S2)
                .gap(space::S1)
                .radius(k.radius.sm)
                .fill(k.c.danger.bg)
                .border(1.0, k.c.danger.border)
                .child(
                    text(Tr("Runtime not responding", "运行时未响应").t(lang))
                        .key("offline-title")
                        .font(k.ty.text_small_medium)
                        .color(k.c.danger.fg),
                )
                .child(
                    text(
                        Tr(
                            "Is the Ginno sidecar running? Retry from the tray.",
                            "Ginno 运行时是否在跑？可点托盘重试。",
                        )
                        .t(lang),
                    )
                    .key("offline-hint")
                    .font(k.ty.text_xsmall)
                    .color(k.c.text_muted),
                ),
        );
    }
    if p.data.running.is_empty() {
        return body.child(empty_state(
            Tr("Nothing running", "没有运行中的任务").t(lang),
            k,
        ));
    }
    for x in p.data.running.iter().take(MAX_ROWS) {
        let title = title_or(&x.title, &x.id);
        let id = x.id.clone();
        let open_id = x.open_id.clone().unwrap_or_else(|| id.clone());
        let open_action = if x.open_id.is_some() {
            Action::OpenScheduleRun(open_id.clone())
        } else {
            Action::OpenSession(open_id.clone())
        };
        let stop_id = id.clone();
        let stop_key = keyed("stop", &id);
        let stop = IconButton::new(&ic::STOP)
            .label(Tr("Stop", "停止").t(lang))
            .variant(IconButtonVariant::GhostMuted)
            .control_size(ControlSize::Small)
            .on_press(move |s: &mut Panel, _: &mut Tx| {
                s.apply(Action::StopSession(stop_id.clone()))
            })
            .build(k)
            .key(stop_key);
        body = body.child(
            ListRow::new(title)
                .key(keyed("running", &id))
                .description(kind_caption(x.kind, lang))
                .leading(state_dot(x.state, k))
                .trailing(stop)
                .control_size(ControlSize::Small)
                .on_press(move |s: &mut Panel, _: &mut Tx| s.apply(open_action.clone()))
                .build(k),
        );
    }
    body
}

fn sessions_card(p: &Panel, k: &Kit) -> El {
    let lang = p.lang;
    let mut body = body("card-sessions", k).scroll(rune::ScrollSpec {
        stick_bottom: false,
    });
    if p.data.sessions.is_empty() {
        return body.child(empty_state(Tr("No sessions yet", "还没有会话").t(lang), k));
    }
    for x in p.data.sessions.iter().take(MAX_SESSION_ROWS) {
        let id = x.id.clone();
        let open_id = x.schedule_run_id.clone().unwrap_or_else(|| id.clone());
        let open_action = if x.schedule_run_id.is_some() {
            Action::OpenScheduleRun(open_id.clone())
        } else {
            Action::OpenSession(open_id.clone())
        };
        let title = title_or(&x.title, Tr("(untitled)", "（未命名）").t(lang));
        let caption = if !x.model.is_empty() && !x.agent.is_empty() {
            format!("{} · {}", x.model, x.agent)
        } else if !x.model.is_empty() {
            x.model.clone()
        } else {
            x.agent.clone()
        };
        body = body.child(
            ListRow::new(title)
                .key(keyed("session", &id))
                .description(caption)
                .leading(
                    rune::icon(&ic::COMMENT, 13.0)
                        .key("icon")
                        .color(k.c.icon_muted)
                        .a11y_hidden(),
                )
                .control_size(ControlSize::Small)
                .on_press(move |s: &mut Panel, _: &mut Tx| s.apply(open_action.clone()))
                .build(k),
        );
    }
    body
}

/// `exact` is the unabbreviated count; it rides on the tile as a tooltip so a
/// compact `457.7M` never hides the real number (2026-12-21 feedback).
fn stat(k: &Kit, key: &'static str, label: &str, value: String, exact: String) -> El {
    // Prototype tile: grey fill, no border, label over a regular-weight value
    // sized so `457.7M` fits a quarter of the 316pt row without truncating.
    col()
        .key(format!("stat-box-{key}"))
        .grow(1.0)
        .min_w(0.0)
        .gap(1.0)
        .padding(space::S1)
        .radius(k.radius.sm)
        .fill(k.c.layer_01)
        .help(format!("{label} {exact}"))
        .child(
            text(label)
                .key(format!("label-{key}"))
                .font(k.ty.text_xsmall)
                .color(k.c.text_muted)
                .truncate(),
        )
        .child(
            text(value)
                .key(key)
                .font(rune::TextStyle::new(12.0, 400.0).lh(15.0))
                .color(k.c.text_base)
                .truncate(),
        )
}

/// Section caption above a chart.
fn chart_title(key: &'static str, label: &str, k: &Kit) -> El {
    text(label)
        .key(key)
        .font(k.ty.text_xsmall_medium)
        .color(k.c.text_muted)
}

/// 7-day trend: one line through the daily totals, hover reads the day out.
/// `LineChart` draws grid, ticks, points and the readout itself; the chart
/// fills the card width while staying inside the fixed panel surface.
fn week_chart(p: &Panel, k: &Kit, lang: Lang) -> El {
    let daily = &p.data.tokens.daily;
    if daily.is_empty() {
        return text(Tr("No usage data yet", "暂无用量数据").t(lang))
            .key("week-empty")
            .font(k.ty.text_xsmall)
            .color(k.c.text_faint);
    }
    let labels: Vec<String> = daily.iter().map(|d| weekday(&d.date).to_owned()).collect();
    let values: Vec<f32> = daily.iter().map(|d| d.total() as f32).collect();
    LineChart::new("week-chart")
        .label(Tr("Last 7 days token usage", "最近 7 天 token 用量").t(lang))
        .labels(labels)
        .series_colored(Tr("tokens", "tokens").t(lang), values, k.c.bg_accent)
        .height(48.0)
        .max_x_labels(7)
        .line_width(2.0)
        .format(|v| fmt_tokens(v.max(0.0) as u64))
        .hovered(p.usage_hover)
        .on_hover(|s: &mut Panel, i| s.usage_hover = i)
        .build(k)
}

/// Model distribution as horizontal bars: name, bar, value in one row each.
fn models_chart(p: &Panel, k: &Kit, lang: Lang) -> Option<El> {
    if p.data.models.is_empty() {
        return None;
    }
    let models: Vec<_> = p.data.models.iter().take(MAX_MODELS).collect();
    let max = models.iter().map(|m| m.total()).max().unwrap_or(1).max(1) as f32;
    // Three restrained colours match the HTML prototype while keeping text
    // and the track neutral. The bar is a real Rune layout node, so it stays
    // crisp at any scale and remains easier to tune than a chart screenshot.
    let palette = [srgb(184, 135, 44), srgb(109, 91, 190), srgb(63, 138, 87)];
    let mut body = col()
        .key("models-chart")
        .w_full()
        .gap(2.0)
        .label(Tr("Top models", "模型分布").t(lang));
    for (i, model) in models.iter().enumerate() {
        let total = model.total();
        let name = title_or(&model.model, &model.provider);
        let width = ((total as f32 / max) * 100.0).clamp(4.0, 100.0);
        let mut bar = el()
            .key(format!("model-bar-{i}"))
            .h(5.0)
            .w(width)
            .radius(3.0)
            .fill(palette[i % palette.len()]);
        if p.model_hover.is_some_and(|hover| hover != i) {
            bar = bar.opacity(0.38);
        }
        body = body.child(
            row()
                .key(format!("models-chart-band-{i}"))
                .label(format!("{name}: {}", fmt_tokens(total)))
                .help(format!("{name} · {total} tokens"))
                .w_full()
                .h(18.0)
                .center_y()
                .gap(7.0)
                .on_hover(move |s: &mut Panel| s.model_hover = Some(i))
                .child(
                    text(name)
                        .key(format!("model-name-{i}"))
                        .w(92.0)
                        .font(k.ty.text_xsmall)
                        .color(k.c.text_muted)
                        .truncate(),
                )
                .child(
                    el().key(format!("model-track-{i}"))
                        .grow(1.0)
                        .h(5.0)
                        .radius(3.0)
                        .fill(k.c.layer_02)
                        .child(bar),
                )
                .child(
                    text(fmt_tokens(total))
                        .key(format!("model-tokens-{i}"))
                        .w(38.0)
                        .font(k.ty.mono)
                        .color(k.c.text_faint)
                        .align(rune::Align::End),
                ),
        );
    }
    Some(body)
}

fn usage_card(p: &Panel, k: &Kit) -> El {
    let lang = p.lang;
    let t = &p.data.tokens;
    let cache = t
        .cache_hit_ratio
        .map(|r| format!("{:.0}%", r * 100.0))
        .unwrap_or_else(|| "—".into());
    let mut body = col()
        .key("card-usage")
        .w_full()
        .grow(1.0)
        .min_h(0.0)
        .gap(4.0);
    // Four KPIs share one row: the usage tab must fit trend + models inside
    // the 380pt panel without scrolling the charts out of view.
    body = body
        .child(
            row()
                .key("kpi-row")
                .w_full()
                .gap(space::S1)
                .child(stat(
                    k,
                    "stat-input",
                    Tr("In", "输入").t(lang),
                    fmt_tokens(t.input),
                    t.input.to_string(),
                ))
                .child(stat(
                    k,
                    "stat-output",
                    Tr("Out", "输出").t(lang),
                    fmt_tokens(t.output),
                    t.output.to_string(),
                ))
                .child(stat(
                    k,
                    "stat-calls",
                    Tr("Calls", "请求").t(lang),
                    t.calls.to_string(),
                    t.calls.to_string(),
                ))
                .child(stat(
                    k,
                    "stat-cache",
                    Tr("Cache", "缓存").t(lang),
                    cache.clone(),
                    cache,
                )),
        )
        .child(chart_title(
            "week-title",
            Tr("Last 7 days", "最近 7 天").t(lang),
            k,
        ))
        .child(week_chart(p, k, lang));
    if let Some(models) = models_chart(p, k, lang) {
        body = body.child(chart_title(
            "models-title",
            Tr("Top models", "模型分布").t(lang),
            k,
        ));
        body = body.child(models);
    }
    body
}
