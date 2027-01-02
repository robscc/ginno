//! The panel's element tree: one pure `view` over `Panel` plus the per-tab
//! cards it renders. Split out of `panel.rs` (2026-12 large-file refactor) —
//! behaviour unchanged.

use rune::tok::space;
use rune::{col, el, row, spacer, text, Cx, El, Tx};
use rune_kit::shell::{TabItem, TabOrientation, TabOverflow, TabStrip};
use rune_kit::{
    Badge, BadgeVariant, Button, ButtonVariant, ControlSize, IconButton, IconButtonVariant, Kit,
    LineChart, ListRow,
};
use rune_theme_opencode::icons as ic;

use super::theme::{kit, srgb};
use super::{
    fmt_tokens, keyed, status_label, status_variant, tab_icon, weekday, Panel, Tab, MAX_MODELS,
    MAX_SESSION_ROWS, SIZE, TAB_HEIGHT,
};
use crate::protocol::{Action, Lang, RowKind, RowState, RunStatus, Tr};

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
    let status = status_label(&p.data, lang);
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
            Badge::new(status.clone())
                .variant(status_variant(p.data.status))
                .a11y_label(status)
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
        RowKind::Subagent => Tr("Subagent", "子代理").t(lang),
        RowKind::SideQuestion => Tr("Side question", "侧问").t(lang),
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
        if p.data.status == RunStatus::Running {
            return body.child(empty_state(Tr("Refreshing…", "正在刷新…").t(lang), k));
        }
        return body.child(empty_state(
            Tr("Nothing running", "没有运行中的任务").t(lang),
            k,
        ));
    }
    body = body.scroll(rune::ScrollSpec {
        stick_bottom: false,
    });
    for x in &p.data.running {
        let title = title_or(&x.title, &x.id);
        let id = x.id.clone();
        let open_id = x.open_id.clone().unwrap_or_else(|| id.clone());
        let open_action = if x.kind == RowKind::Task {
            Action::OpenTask(id.clone())
        } else if x.open_id.is_some() {
            Action::OpenScheduleRun(open_id.clone())
        } else {
            Action::OpenSession(open_id.clone())
        };
        let kind = kind_caption(x.kind, lang);
        let short_id: String = id.chars().take(8).collect();
        let caption = match x.state {
            RowState::Waiting => {
                format!("{} · {kind} · #{short_id}", Tr("Waiting", "待处理").t(lang))
            }
            RowState::Running => format!("{kind} · #{short_id}"),
        };
        let mut item = ListRow::new(title)
            .key(keyed("running", &id))
            .description(caption)
            .leading(state_dot(x.state, k))
            .control_size(ControlSize::Small)
            .on_press(move |s: &mut Panel, _: &mut Tx| s.apply(open_action.clone()));
        // Side questions have their own control inside the conversation. The
        // generic session stop endpoint would target a different operation.
        if x.kind != RowKind::SideQuestion {
            let stop_action = if x.kind == RowKind::Task {
                Action::StopTask(id.clone())
            } else {
                Action::StopSession(id.clone())
            };
            let stop = IconButton::new(&ic::STOP)
                .label(Tr("Stop", "停止").t(lang))
                .variant(IconButtonVariant::GhostMuted)
                .control_size(ControlSize::Small)
                .on_press(move |s: &mut Panel, _: &mut Tx| s.apply(stop_action.clone()))
                .build(k)
                .key(keyed("stop", &id));
            item = item.trailing(stop);
        }
        body = body.child(item.build(k));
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
