//! Panel state and view. Pure and synchronous: `view` only reads `Panel`, so
//! headless `--snap` / `--tree` / `--script` runs are deterministic.
//!
//! Colours are Ginno's dark tokens (ported from `apps/desktop/src/tray_panel/
//! palette.rs`, `Skin::Dark`). The light theme is a stub with the same layout.

use rune::tok::{radius, space, type_};
use rune::{col, el, row, spacer, text, Color, Cx, El};

use crate::protocol::{Data, RunStatus, Theme};

/// Panel size in points — matches the tray panel's compact footprint.
pub const SIZE: (f32, f32) = (320.0, 360.0);

/// Which tab is selected.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tab {
    Usage,
    Sessions,
    Tasks,
    Routes,
}

impl Tab {
    pub const ALL: [(&'static str, Tab); 4] = [
        ("tab-usage", Tab::Usage),
        ("tab-sessions", Tab::Sessions),
        ("tab-tasks", Tab::Tasks),
        ("tab-routes", Tab::Routes),
    ];
    pub fn label(self) -> &'static str {
        match self {
            Tab::Usage => "Usage",
            Tab::Sessions => "Sessions",
            Tab::Tasks => "Tasks",
            Tab::Routes => "Routes",
        }
    }
}

/// Which button was pressed last. Mirrored to stderr so a headless `--script`
/// can assert on it without inspecting private state.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Action {
    Tasks,
    MainWindow,
    Quit,
}

pub struct Panel {
    pub theme: Theme,
    pub tab: Tab,
    pub data: Data,
    /// Every press is appended here (tests assert on the sequence, not just the last).
    pub actions: Vec<Action>,
}

impl Default for Panel {
    fn default() -> Self {
        Self {
            theme: Theme::Dark,
            tab: Tab::Usage,
            data: Data::default(),
            actions: Vec::new(),
        }
    }
}

impl Panel {
    /// Named initial states for headless runs (`GINNO_TRAY_PANEL_SCENE=running|light`):
    /// an overlay owns its state, so Rune's `--scene` (which targets the host
    /// window's state) cannot reach it.
    pub fn scene(name: &str) -> Option<Self> {
        let mut p = Self::default();
        match name {
            "idle" | "default" => {}
            "running" => {
                p.data.status = RunStatus::Running;
                p.data.session = "sess-42".into();
                p.data.tokens.input = 12_400;
                p.data.tokens.output = 3_910;
                p.data.tokens.calls = 27;
                p.data.tokens.cache_hit_ratio = Some(0.62);
            }
            "light" => {
                p.theme = Theme::Light;
                p.data.status = RunStatus::Waiting;
                p.data.session = "sess-42".into();
                p.data.tokens.input = 980;
                p.data.tokens.cache_hit_ratio = Some(0.41);
            }
            "tasks" => p.tab = Tab::Tasks,
            _ => return None,
        }
        Some(p)
    }

    pub fn apply(&mut self, action: Action) {
        self.actions.push(action);
        eprintln!(
            "helper: action {}",
            match action {
                Action::Tasks => "tasks",
                Action::MainWindow => "main-window",
                Action::Quit => "quit",
            }
        );
    }
}

struct Skin {
    panel: Color,
    card: Color,
    line: Color,
    txt: Color,
    muted: Color,
    faint: Color,
    accent_btn: Color,
    on_accent: Color,
    running: Color,
    waiting: Color,
}

fn srgb(r: u8, g: u8, b: u8) -> Color {
    Color::srgb_u8(r, g, b)
}

fn skin(theme: Theme) -> Skin {
    match theme {
        Theme::Dark => Skin {
            panel: srgb(14, 14, 21),
            card: srgb(21, 21, 29),
            line: srgb(38, 38, 50),
            txt: srgb(233, 233, 240),
            muted: srgb(154, 154, 166),
            faint: srgb(98, 98, 110),
            accent_btn: srgb(124, 58, 237),
            on_accent: srgb(255, 255, 255),
            running: srgb(52, 211, 153),
            waiting: srgb(245, 158, 11),
        },
        Theme::Light => Skin {
            panel: srgb(255, 255, 255),
            card: srgb(255, 255, 255),
            line: srgb(226, 226, 234),
            txt: srgb(23, 23, 30),
            muted: srgb(90, 90, 102),
            faint: srgb(130, 130, 142),
            accent_btn: srgb(124, 58, 237),
            on_accent: srgb(255, 255, 255),
            running: srgb(34, 127, 98),
            waiting: srgb(173, 87, 38),
        },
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

/// Shared by the real buttons and the tabs: the one place `on_press` is wired.
fn pressable(key: &'static str, label: &'static str, sk: &Skin, selected: bool) -> El {
    row()
        .key(key)
        .role("button")
        .label(label)
        .h(28.0)
        .px(space::S3)
        .center()
        .radius(radius::MD)
        .fill(if selected { sk.accent_btn } else { sk.card })
        .border(1.0, sk.line)
        .child(
            text(label)
                .font(type_::LABEL)
                .color(if selected { sk.on_accent } else { sk.txt }),
        )
}

/// The panel's element tree. Keys are stable so headless `--script` can target
/// them: `panel`, `title`, `status-dot`, `status`, `tab-usage`, `tab-tasks`,
/// `card-tokens`, `stat-input`, `stat-output`, `stat-calls`, `stat-cache`,
/// `btn-tasks`, `btn-main-window`, `btn-quit`.
pub fn view(p: &Panel, _: &mut Cx<Panel>) -> El {
    let sk = skin(p.theme);
    let status_color = match p.data.status {
        RunStatus::Idle => sk.faint,
        RunStatus::Running => sk.running,
        RunStatus::Waiting => sk.waiting,
    };
    let t = &p.data.tokens;
    let cache = t
        .cache_hit_ratio
        .map(|r| format!("{:.0}%", r * 100.0))
        .unwrap_or_else(|| "—".into());
    let session = if p.data.session.is_empty() {
        "no session".to_owned()
    } else {
        p.data.session.clone()
    };

    col()
        .key("panel")
        .w_full()
        .h_full()
        .padding(space::S3)
        .gap(space::S2)
        .radius(radius::LG)
        .fill(sk.panel)
        .border(1.0, sk.line)
        // Header: title + run status.
        .child(
            row()
                .key("header")
                .w_full()
                .gap(space::S2)
                .center_y()
                .child(text("Ginno").key("title").font(type_::TITLE).color(sk.txt))
                .child(
                    row()
                        .key("status")
                        .gap(space::S1)
                        .center_y()
                        .child(
                            el().key("status-dot")
                                .size(8.0, 8.0)
                                .radius(4.0)
                                .fill(status_color),
                        )
                        .child(
                            text(p.data.status.label())
                                .key("status-label")
                                .font(type_::LABEL)
                                .color(sk.muted),
                        ),
                )
                .child(spacer().key("spacer"))
                .child(
                    text(session)
                        .key("session")
                        .font(type_::LABEL)
                        .color(sk.faint),
                ),
        )
        // Tabs.
        .child(
            row()
                .key("tabs")
                .w_full()
                .gap(space::S2)
                .child(
                    pressable("tab-usage", Tab::Usage.label(), &sk, p.tab == Tab::Usage)
                        .on_press(|s: &mut Panel| s.tab = Tab::Usage),
                )
                .child(
                    pressable("tab-tasks", Tab::Tasks.label(), &sk, p.tab == Tab::Tasks)
                        .on_press(|s: &mut Panel| s.tab = Tab::Tasks),
                ),
        )
        // Body: usage, sessions, running tasks, or routes.
        .child(match p.tab {
            Tab::Usage => token_card(&sk, t.input, t.output, t.calls, &cache),
            Tab::Sessions => sessions_card(&sk, &p.data),
            Tab::Tasks => running_card(&sk, &p.data),
            Tab::Routes => el()
                .key("card-routes")
                .w_full()
                .h(112.0)
                .padding(space::S3)
                .radius(radius::MD)
                .fill(sk.card)
                .border(1.0, sk.line)
                .center()
                .child(text("Routes").font(type_::BODY).color(sk.muted)),
        })
        .child(spacer().key("spacer-body"))
        // Actions.
        .child(
            row()
                .key("actions")
                .w_full()
                .gap(space::S2)
                .child(
                    pressable("btn-tasks", "任务中心", &sk, false)
                        .on_press(|s: &mut Panel| s.apply(Action::Tasks)),
                )
                .child(
                    pressable("btn-main-window", "主窗口", &sk, false)
                        .on_press(|s: &mut Panel| s.apply(Action::MainWindow)),
                )
                .child(
                    pressable("btn-quit", "退出", &sk, false)
                        .on_press(|s: &mut Panel| s.apply(Action::Quit)),
                ),
        )
}

fn sessions_card(sk: &Skin, data: &Data) -> El {
    let mut c = col().key("card-sessions").w_full().gap(space::S1);
    for (i, x) in data.sessions.iter().take(4).enumerate() {
        c = c.child(
            row()
                .key(format!("session-{i}"))
                .w_full()
                .h(28.0)
                .center_y()
                .child(
                    text(if x.title.is_empty() {
                        x.id.clone()
                    } else {
                        x.title.clone()
                    })
                    .font(type_::LABEL)
                    .color(sk.txt),
                )
                .child(spacer())
                .child(
                    text(if x.model.is_empty() {
                        x.status.clone()
                    } else {
                        x.model.clone()
                    })
                    .font(type_::LABEL)
                    .color(sk.muted),
                ),
        );
    }
    if data.sessions.is_empty() {
        c = c.child(text("No sessions").font(type_::BODY).color(sk.muted));
    }
    c
}
fn running_card(sk: &Skin, data: &Data) -> El {
    let mut c = col().key("card-tasks").w_full().gap(space::S1);
    for (i, x) in data.running.iter().take(4).enumerate() {
        c = c.child(
            row()
                .key(format!("running-{i}"))
                .w_full()
                .h(28.0)
                .center_y()
                .child(el().size(7.0, 7.0).radius(4.0).fill(sk.running))
                .child(
                    text(if x.title.is_empty() {
                        x.id.clone()
                    } else {
                        x.title.clone()
                    })
                    .font(type_::LABEL)
                    .color(sk.txt),
                )
                .child(spacer())
                .child(text(x.kind.clone()).font(type_::LABEL).color(sk.muted)),
        );
    }
    if data.running.is_empty() {
        c = c.child(text("Nothing running").font(type_::BODY).color(sk.muted));
    }
    c
}

fn token_card(sk: &Skin, input: u64, output: u64, calls: u64, cache: &str) -> El {
    col()
        .key("card-tokens")
        .w_full()
        .h(112.0)
        .padding(space::S3)
        .gap(space::S2)
        .radius(radius::MD)
        .fill(sk.card)
        .border(1.0, sk.line)
        .child(
            text("Tokens")
                .key("card-title")
                .font(type_::SECTION)
                .color(sk.muted),
        )
        .child(stat_row(sk, "input", "Input", &fmt_tokens(input)))
        .child(stat_row(sk, "output", "Output", &fmt_tokens(output)))
        .child(
            row()
                .key("row-calls")
                .w_full()
                .center_y()
                .child(text("Calls").font(type_::LABEL).color(sk.muted))
                .child(spacer().key("spacer-calls"))
                .child(
                    text(calls.to_string())
                        .key("stat-calls")
                        .font(type_::LABEL)
                        .color(sk.txt),
                )
                .child(el().key("gap-calls").w(space::S3))
                .child(text("Cache").font(type_::LABEL).color(sk.muted))
                .child(el().key("gap-cache2").w(space::S1))
                .child(
                    text(cache.to_owned())
                        .key("stat-cache")
                        .font(type_::LABEL)
                        .color(sk.txt),
                ),
        )
}

fn stat_row(sk: &Skin, key: &'static str, label: &'static str, value: &str) -> El {
    row()
        .key(format!("row-{key}"))
        .w_full()
        .center_y()
        .child(text(label).font(type_::LABEL).color(sk.muted))
        .child(spacer().key(format!("spacer-{key}")))
        .child(
            text(value.to_owned())
                .key(format!("stat-{key}"))
                .font(type_::LABEL)
                .color(sk.txt),
        )
}
