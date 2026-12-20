//! Panel state and view. Pure and synchronous: `view` only reads `Panel`, so
//! headless `--snap` / `--tree` / `--script` runs are deterministic.
//!
//! Colours are Ginno's dark tokens (ported from the shell's former objc2
//! `tray_panel/palette.rs`, `Skin::Dark`; that panel was removed on 2026-12-20,
//! this file is now the only copy). The light theme is a stub with the same layout.

use rune::tok::{radius, space, type_};
use rune::{col, el, row, spacer, text, Color, Cx, El};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::protocol::{Data, Locale, RunStatus, Theme};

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
    pub fn label(self, locale: Locale) -> &'static str {
        match (self, locale) {
            (Tab::Usage, Locale::Zh) => "用量",
            (Tab::Sessions, Locale::Zh) => "会话",
            (Tab::Tasks, Locale::Zh) => "运行中",
            (Tab::Routes, Locale::Zh) => "路由",
            (Tab::Usage, Locale::En) => "Usage",
            (Tab::Sessions, Locale::En) => "Sessions",
            (Tab::Tasks, Locale::En) => "Tasks",
            (Tab::Routes, Locale::En) => "Routes",
        }
    }
}

/// Which button was pressed last. Mirrored to stderr so a headless `--script`
/// can assert on it without inspecting private state.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Action {
    Tasks,
    MainWindow,
    Quit,
    Session(String),
    Task(String),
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
            tab: Tab::Tasks,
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
            "pixel" => {
                p.theme = Theme::PixelDesktop;
                p.tab = Tab::Usage;
                p.data.locale = Locale::En;
                p.data.status = RunStatus::Running;
                p.data.tokens.input = 12_400;
                p.data.tokens.output = 3_910;
                p.data.tokens.calls = 27;
                p.data.tokens.cache_hit_ratio = Some(0.62);
            }
            "tasks" => p.tab = Tab::Tasks,
            _ => return None,
        }
        Some(p)
    }

    pub fn apply(&mut self, action: Action) {
        let message = match &action {
            Action::Tasks => "tasks".to_owned(),
            Action::MainWindow => "main-window".to_owned(),
            Action::Quit => "quit".to_owned(),
            Action::Session(id) => format!("session {id}"),
            Action::Task(id) => format!("task {id}"),
        };
        self.actions.push(action);
        eprintln!("helper: action {message}");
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
        Theme::PixelDesktop => Skin {
            panel: srgb(245, 242, 249),
            card: srgb(255, 254, 250),
            line: srgb(137, 127, 153),
            txt: srgb(37, 34, 56),
            muted: srgb(86, 78, 100),
            faint: srgb(101, 93, 114),
            accent_btn: srgb(84, 66, 155),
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
/// `btn-tasks`, `btn-main-window`.
pub fn view(p: &Panel, _: &mut Cx<Panel>) -> El {
    let sk = skin(p.theme);
    let status_color = match p.data.status {
        RunStatus::Idle => sk.faint,
        RunStatus::Running => sk.running,
        RunStatus::Waiting => sk.waiting,
        RunStatus::Failed => srgb(239, 68, 68),
    };
    let t = &p.data.tokens;
    let cache = t
        .cache_hit_ratio
        .map(|r| format!("{:.0}%", r * 100.0))
        .unwrap_or_else(|| "—".into());
    let locale = p.data.locale;
    let status_label = match (p.data.status, locale) {
        (RunStatus::Idle, Locale::Zh) => "空闲",
        (RunStatus::Running, Locale::Zh) => "运行中",
        (RunStatus::Waiting, Locale::Zh) => "等待中",
        (RunStatus::Idle, Locale::En) => "Idle",
        (RunStatus::Running, Locale::En) => "Running",
        (RunStatus::Waiting, Locale::En) => "Waiting",
        (RunStatus::Failed, Locale::Zh) => "失败",
        (RunStatus::Failed, Locale::En) => "Failed",
    };
    let session = if p.data.session.is_empty() {
        match locale {
            Locale::Zh => "无会话",
            Locale::En => "No session",
        }
        .to_owned()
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
                            text(status_label)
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
                    pressable(
                        "tab-usage",
                        Tab::Usage.label(locale),
                        &sk,
                        p.tab == Tab::Usage,
                    )
                    .on_press(|s: &mut Panel| s.tab = Tab::Usage),
                )
                .child(
                    pressable(
                        "tab-sessions",
                        Tab::Sessions.label(locale),
                        &sk,
                        p.tab == Tab::Sessions,
                    )
                    .on_press(|s: &mut Panel| s.tab = Tab::Sessions),
                )
                .child(
                    pressable(
                        "tab-tasks",
                        Tab::Tasks.label(locale),
                        &sk,
                        p.tab == Tab::Tasks,
                    )
                    .on_press(|s: &mut Panel| s.tab = Tab::Tasks),
                ),
        )
        // Body: usage, sessions, running tasks, or routes.
        .child(match p.tab {
            Tab::Usage => token_card(&sk, t.input, t.output, t.calls, &cache, locale),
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
                    pressable(
                        "btn-tasks",
                        if locale == Locale::Zh {
                            "任务中心"
                        } else {
                            "Tasks"
                        },
                        &sk,
                        false,
                    )
                    .on_press(|s: &mut Panel| s.apply(Action::Tasks)),
                )
                .child(
                    pressable(
                        "btn-main-window",
                        if locale == Locale::Zh {
                            "主窗口"
                        } else {
                            "Main window"
                        },
                        &sk,
                        false,
                    )
                    .on_press(|s: &mut Panel| s.apply(Action::MainWindow)),
                ),
        )
}

fn updated_label(timestamp: f64) -> String {
    if timestamp <= 0.0 {
        return "—".into();
    }
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(timestamp);
    let age = (now - timestamp).max(0.0);
    if age < 60.0 {
        "刚刚".into()
    } else if age < 3_600.0 {
        format!("{}分钟前", (age / 60.0).floor() as u64)
    } else if age < 86_400.0 {
        format!("{}小时前", (age / 3_600.0).floor() as u64)
    } else {
        format!("{}天前", (age / 86_400.0).floor() as u64)
    }
}

fn sessions_card(sk: &Skin, data: &Data) -> El {
    let mut c = col()
        .key("card-sessions")
        .label("No recent sessions")
        .w_full()
        .gap(space::S1);
    for (i, x) in data.sessions.iter().take(5).enumerate() {
        let id = x.id.clone();
        let title = if x.title.is_empty() {
            x.id.clone()
        } else {
            x.title.clone()
        };
        let summary = if !x.agent.is_empty() {
            x.agent.clone()
        } else if !x.model.is_empty() {
            x.model.clone()
        } else {
            "agent".into()
        };
        let updated = updated_label(x.updated);
        c = c.child(
            row()
                .key(format!("session-{i}"))
                .role("button")
                .label(title.clone())
                .w_full()
                .h(34.0)
                .center_y()
                .on_press(move |s: &mut Panel| s.apply(Action::Session(id.clone())))
                .child(
                    col()
                        .gap(space::S1)
                        .child(text(title).font(type_::LABEL).color(sk.txt))
                        .child(
                            text(format!("{} · {}", x.status, updated))
                                .font(type_::LABEL)
                                .color(sk.faint),
                        ),
                )
                .child(spacer())
                .child(text(summary).font(type_::LABEL).color(sk.muted)),
        );
    }
    if data.sessions.is_empty() {
        c = c.child(text("No recent sessions").font(type_::BODY).color(sk.muted));
    }
    c
}

fn running_card(sk: &Skin, data: &Data) -> El {
    let mut c = col().key("card-tasks").w_full().gap(space::S1);
    for (i, x) in data.running.iter().take(4).enumerate() {
        c = c.child(
            row()
                .key(format!("running-{i}"))
                .role("button")
                .label({
                    let label = if x.title.is_empty() { &x.id } else { &x.title };
                    label.clone()
                })
                .w_full()
                .h(28.0)
                .center_y()
                .child(
                    el().size(7.0, 7.0)
                        .radius(4.0)
                        .fill(match x.status.as_str() {
                            "waiting" => sk.waiting,
                            "failed" => srgb(239, 68, 68),
                            _ => sk.running,
                        }),
                )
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
                .child(text(x.status.clone()).font(type_::LABEL).color(sk.muted))
                .on_press({
                    let id = x.id.clone();
                    let is_session = x.kind == "session";
                    move |s: &mut Panel| {
                        s.apply(if is_session {
                            Action::Session(id.clone())
                        } else {
                            Action::Task(id.clone())
                        })
                    }
                }),
        );
    }
    if data.running.is_empty() {
        c = c.child(text("Nothing running").font(type_::BODY).color(sk.muted));
    }
    c
}

fn token_card(sk: &Skin, input: u64, output: u64, calls: u64, cache: &str, locale: Locale) -> El {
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
            text(if locale == Locale::Zh {
                "用量"
            } else {
                "Usage"
            })
            .key("card-title")
            .font(type_::SECTION)
            .color(sk.muted),
        )
        .child(stat_row(
            sk,
            "input",
            if locale == Locale::Zh {
                "输入"
            } else {
                "Input"
            },
            &fmt_tokens(input),
        ))
        .child(stat_row(
            sk,
            "output",
            if locale == Locale::Zh {
                "输出"
            } else {
                "Output"
            },
            &fmt_tokens(output),
        ))
        .child(
            row()
                .key("row-calls")
                .w_full()
                .center_y()
                .child(
                    text(if locale == Locale::Zh {
                        "调用次数"
                    } else {
                        "Calls"
                    })
                    .font(type_::LABEL)
                    .color(sk.muted),
                )
                .child(spacer().key("spacer-calls"))
                .child(
                    text(calls.to_string())
                        .key("stat-calls")
                        .font(type_::LABEL)
                        .color(sk.txt),
                )
                .child(el().key("gap-calls").w(space::S3))
                .child(
                    text(if locale == Locale::Zh {
                        "缓存命中率"
                    } else {
                        "Cache hit"
                    })
                    .font(type_::LABEL)
                    .color(sk.muted),
                )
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
