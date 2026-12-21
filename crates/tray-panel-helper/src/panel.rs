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
use rune::{col, el, row, spacer, text, Color, Cx, El, Key, KeyEvent, ScrollSpec, Tx};
use rune_kit::shell::{TabItem, TabOrientation, TabOverflow, TabStrip};
use rune_kit::{
    Badge, BadgeVariant, Button, ButtonVariant, ControlSize, IconButton, IconButtonVariant, Kit,
    ListRow, Radius,
};
use rune_theme_opencode::icons as ic;

use crate::protocol::{Action, Data, DayTokens, Lang, RowKind, RowState, RunStatus, Theme, Tr};

/// Panel size in points. A menu-bar panel: narrow, no scrolling chrome, the
/// body list scrolls on its own.
pub const SIZE: (f32, f32) = (340.0, 380.0);
const TAB_HEIGHT: f32 = 26.0;
/// Rows shown per list; the shell already trims, this is the hard ceiling.
const MAX_ROWS: usize = 8;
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
fn tune_typography(mut k: Kit) -> Kit {
    k.ty.small = rune::TextStyle::new(12.0, 440.0).lh(16.0);
    k.ty.small_medium = rune::TextStyle::new(12.0, 530.0).lh(16.0);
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
            LIGHT.get_or_init(|| tune_typography(rune_theme_opencode::kit(false).clone()))
        }
        Theme::PixelDesktop => {
            static PIXEL: OnceLock<Kit> = OnceLock::new();
            PIXEL.get_or_init(|| {
                // OpenCode's light metrics (type scale, control sizes) with
                // Ginno's paper-and-ink colours: same layout, flat chrome.
                let mut k = tune_typography(rune_theme_opencode::kit(false).clone());
                k.c.bg_base = srgb(245, 242, 249);
                k.c.bg_deep = srgb(250, 249, 245);
                k.c.layer_01 = srgb(255, 254, 250);
                k.c.layer_02 = srgb(232, 226, 243);
                k.c.layer_03 = srgb(232, 226, 243);
                k.c.layer_04 = srgb(198, 190, 210);
                k.c.bg_button_neutral = srgb(255, 254, 250);
                k.c.text_base = srgb(37, 34, 56);
                k.c.text_muted = srgb(86, 78, 100);
                k.c.text_faint = srgb(101, 93, 114);
                k.c.text_accent = srgb(84, 66, 155);
                k.c.icon_base = srgb(37, 34, 56);
                k.c.icon_muted = srgb(86, 78, 100);
                k.c.icon_faint = srgb(101, 93, 114);
                k.c.icon_accent = srgb(84, 66, 155);
                k.c.border_base = srgb(198, 190, 210);
                k.c.border_muted = srgb(214, 208, 224);
                k.c.border_strong = srgb(137, 127, 153);
                k.c.bg_accent = srgb(84, 66, 155);
                k.radius = Radius {
                    xs: 1.0,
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

/// Format a token count compactly: `1.2k`, `3.4M`, plain below 1000.
pub fn fmt_tokens(n: u64) -> String {
    if n >= 1_000_000 {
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
fn tab_icon(tab: Tab) -> &'static rune::Icon {
    match tab {
        Tab::Running => &ic::TERMINAL,
        Tab::Sessions => &ic::COMMENT,
        Tab::Usage => &ic::WINDOW_ANALYTICS,
    }
}

// ---- view -----------------------------------------------------------------------

/// The panel's element tree. Keys are stable so headless `--script` and the
/// tests can target them: `panel`, `title`, `status`, `session`, `tabs`,
/// `t-running`/`t-sessions`/`t-usage` (TabStrip ids), `card-running`,
/// `running-<id>`, `stop-<id>`, `card-sessions`, `session-<id>`, `card-usage`,
/// `stat-input`, `stat-output`, `stat-calls`, `stat-cache`, `bar-<date>`,
/// `model-<n>`, `btn-tasks`, `btn-main-window`, `btn-quit`.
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
        .on_select(|s: &mut Panel, id: &str, _: &mut Tx| s.tab = Tab::parse(id))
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
        .padding(space::S3)
        .gap(space::S2)
        .radius(k.radius.xl)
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
                .child(spacer().key("spacer-actions"))
                .child(
                    Button::new(Tr("Quit", "退出").t(lang))
                        .variant(ButtonVariant::GhostMuted)
                        .control_size(ControlSize::Small)
                        .on_press(|s: &mut Panel| s.apply(Action::Quit))
                        .build(k)
                        .key("btn-quit"),
                ),
        )
}

/// A vertical viewport that takes the body's remaining height.
fn body(key: &str, k: &Kit) -> El {
    col()
        .key(key.to_owned())
        .w_full()
        .grow(1.0)
        .min_h(0.0)
        .gap(2.0)
        .padding(space::S1)
        .radius(k.radius.md)
        .fill(k.c.bg_deep)
        .scroll(ScrollSpec::default())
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
        let open_id = id.clone();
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
                .on_press(move |s: &mut Panel, _: &mut Tx| {
                    s.apply(Action::OpenSession(open_id.clone()))
                })
                .build(k),
        );
    }
    body
}

fn sessions_card(p: &Panel, k: &Kit) -> El {
    let lang = p.lang;
    let mut body = body("card-sessions", k);
    if p.data.sessions.is_empty() {
        return body.child(empty_state(Tr("No sessions yet", "还没有会话").t(lang), k));
    }
    for x in p.data.sessions.iter().take(MAX_ROWS) {
        let id = x.id.clone();
        let open_id = id.clone();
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
                .on_press(move |s: &mut Panel, _: &mut Tx| {
                    s.apply(Action::OpenSession(open_id.clone()))
                })
                .build(k),
        );
    }
    body
}

fn stat(k: &Kit, key: &'static str, label: &str, value: String) -> El {
    col()
        .key(format!("stat-box-{key}"))
        .grow(1.0)
        .min_w(0.0)
        .gap(2.0)
        .padding(space::S2)
        .radius(k.radius.sm)
        .fill(k.c.layer_01)
        .border(1.0, k.c.border_muted)
        .child(
            text(label)
                .key(format!("label-{key}"))
                .font(k.ty.text_xsmall)
                .color(k.c.text_faint)
                .truncate(),
        )
        .child(
            text(value)
                .key(key)
                .font(k.ty.body_medium)
                .color(k.c.text_base)
                .truncate(),
        )
}

/// 7-day strip: one bar per day, height by total tokens; labels are weekday
/// initials. Deterministic: the tallest day is the full height.
fn week_strip(days: &[DayTokens], k: &Kit, lang: Lang) -> El {
    let max = days.iter().map(DayTokens::total).max().unwrap_or(0).max(1) as f32;
    let mut strip = row().key("week").w_full().gap(4.0).items_end();
    let last = days.len().saturating_sub(1);
    if days.is_empty() {
        return strip.child(
            text(Tr("No usage data yet", "暂无用量数据").t(lang))
                .key("week-empty")
                .font(k.ty.text_xsmall)
                .color(k.c.text_faint),
        );
    }
    for (i, d) in days.iter().enumerate() {
        let h = 4.0 + 40.0 * (d.total() as f32 / max);
        let fill = if i == last {
            k.c.text_accent
        } else {
            k.c.layer_04
        };
        strip = strip.child(
            col()
                .key(format!("day-{}", d.date))
                .grow(1.0)
                .min_w(0.0)
                .gap(3.0)
                .items_center()
                .child(
                    el().key(format!("bar-{}", d.date))
                        .w_full()
                        .h(h)
                        .radius(2.0)
                        .fill(fill)
                        .label(format!("{} {}", d.date, fmt_tokens(d.total()))),
                )
                .child(
                    text(weekday(&d.date))
                        .key(format!("wd-{}", d.date))
                        .font(k.ty.text_xsmall)
                        .color(k.c.text_faint),
                ),
        );
    }
    strip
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
        .gap(space::S2)
        .padding(space::S1)
        .scroll(ScrollSpec::default());
    body = body
        .child(
            row()
                .key("kpi-1")
                .w_full()
                .gap(space::S2)
                .child(stat(
                    k,
                    "stat-input",
                    Tr("Input", "输入").t(lang),
                    fmt_tokens(t.input),
                ))
                .child(stat(
                    k,
                    "stat-output",
                    Tr("Output", "输出").t(lang),
                    fmt_tokens(t.output),
                )),
        )
        .child(
            row()
                .key("kpi-2")
                .w_full()
                .gap(space::S2)
                .child(stat(
                    k,
                    "stat-calls",
                    Tr("Calls", "请求").t(lang),
                    t.calls.to_string(),
                ))
                .child(stat(
                    k,
                    "stat-cache",
                    Tr("Cache hit", "缓存命中").t(lang),
                    cache,
                )),
        )
        .child(
            text(Tr("Last 7 days", "最近 7 天").t(lang))
                .key("week-title")
                .font(k.ty.text_xsmall_medium)
                .color(k.c.text_muted),
        )
        .child(week_strip(&t.daily, k, lang));
    if !p.data.models.is_empty() {
        body = body.child(
            text(Tr("Top models", "模型分布").t(lang))
                .key("models-title")
                .font(k.ty.text_xsmall_medium)
                .color(k.c.text_muted),
        );
        for (i, m) in p.data.models.iter().take(MAX_MODELS).enumerate() {
            let name = if m.model.is_empty() {
                m.provider.as_str()
            } else {
                m.model.as_str()
            };
            body = body.child(
                row()
                    .key(format!("model-{i}"))
                    .w_full()
                    .h(22.0)
                    .center_y()
                    .gap(space::S2)
                    .child(
                        text(title_or(name, "—"))
                            .key(format!("model-name-{i}"))
                            .font(k.ty.text_small)
                            .color(k.c.text_base)
                            .truncate()
                            .shrink(),
                    )
                    .child(spacer().key(format!("model-spacer-{i}")))
                    .child(
                        text(fmt_tokens(m.total()))
                            .key(format!("model-tokens-{i}"))
                            .font(k.ty.mono)
                            .color(k.c.text_muted),
                    ),
            );
        }
    }
    body
}
