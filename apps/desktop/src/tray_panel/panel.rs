//! AppKit 层：非激活 NSPanel + 三套皮肤 + 一张真数据 KPI 卡（P0）。
//!
//! 形态选择有实证（2026-12-19 探针，同版本 objc2）：
//! - 非激活 NSPanel：显示后 `NSApp.isActive == false`，面板内首次点击直达视图；
//! - 全局鼠标监听：外部点击可感知，**不需要**辅助功能权限；
//! - NSPopover：无任何点击即把应用切到激活态（抢焦点）→ 弃用。
//!
//! 线程纪律：本文件带 `_on_main` 的函数只在主线程运行（入口统一走
//! `run_on_main_thread`）；HTTP 在后台线程（`data.rs`），结果回到主线程后才碰
//! NSView。`Retained` 不是 Send：跨线程只传 generation 与纯数据，不传对象。
//!
//! 坐标：AppKit 全局 = 逻辑点、左下角原点；Tauri `TrayIcon::rect()` = 物理像素、
//! 左上角原点（换算在 `geom`，单测钉住）。

use std::ptr::NonNull;
use std::sync::atomic::{AtomicBool, AtomicPtr, Ordering};
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};
use tauri::Manager;

use block2::RcBlock;
use objc2::rc::Allocated;
use objc2::rc::Retained;
use objc2::runtime::AnyObject;
use objc2::{
    define_class, msg_send, sel, ClassType, DefinedClass, MainThreadMarker, MainThreadOnly,
};
use objc2_app_kit::{NSEvent, NSView};
use objc2_foundation::{NSPoint, NSRect, NSSize, NSString};

use super::data::{self, Fetch, UsageOverview};
use super::fmt::{fmt_tokens, thousands};
use super::geom::{self, Frame, Screen};
use super::palette::{self, Chrome, Palette, Rgb, Skin};
use super::state::{Action, PanelState};
use super::ThemePreference;
use crate::common::shell_log;
use crate::shell_ui::{pick, shell_lang};

/// 面板内容宽（pt）。
const WIDTH: f64 = 340.0;
const PAD: f64 = 14.0;
/// 像素皮肤的硬偏移阴影：内容区在右 / 下各多留 2pt。
const SHADOW_OFFSET: f64 = 2.0;
/// 与托盘图标（菜单栏底）的间距。
const GAP: f64 = 4.0;
const HEADER_H: f64 = 44.0;
const TABS_H: f64 = 34.0;
const BODY_H: f64 = 96.0;
const FOOTER_H: f64 = 52.0;

// ---- 主线程独占的全局状态（STATE / SKIN 可被后台线程锁，仅存纯数据）---------

static STATE: Mutex<PanelState> = Mutex::new(PanelState::hidden());
static SKIN: Mutex<Option<Skin>> = Mutex::new(None);
static LAST_DATA: Mutex<Option<UsageOverview>> = Mutex::new(None);
static APP: Mutex<Option<tauri::AppHandle>> = Mutex::new(None);
/// 面板对象（已 retain，进程存续期间复用）。仅主线程读写。
static PANEL: AtomicPtr<AnyObject> = AtomicPtr::new(std::ptr::null_mut());
static MONITORS: AtomicBool = AtomicBool::new(false);

// ---- 入口 --------------------------------------------------------------------

/// 托盘左键。可从任意线程调用。
pub(crate) fn toggle(app: &tauri::AppHandle) {
    crate::common::shell_log(app, "tray_panel toggle requested");
    *APP.lock().unwrap_or_else(|p| p.into_inner()) = Some(app.clone());
    let app2 = app.clone();
    if let Err(error) = app.run_on_main_thread(move || unsafe { toggle_on_main(&app2) }) {
        crate::common::shell_log(
            app,
            &format!("tray_panel main-thread dispatch failed: {error}"),
        );
    }
}

/// 前端上报主题（`shell_set_theme` command）。可从任意线程调用。
pub(crate) fn set_theme(preference: ThemePreference, system_is_light: bool) {
    let skin = palette::resolve_skin(preference, system_is_light);
    *SKIN.lock().unwrap_or_else(|p| p.into_inner()) = Some(skin);
    // 面板正显示 → 立即换肤；否则下次打开生效。
    let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).clone() else {
        return;
    };
    let _ = app.run_on_main_thread(move || unsafe {
        if let Some(panel) = panel_ptr() {
            let visible: bool = msg_send![&*panel, isVisible];
            if visible {
                render(&panel, last_data());
            }
        }
    });
}

// ---- 主线程：开合 -------------------------------------------------------------

unsafe fn toggle_on_main(app: &tauri::AppHandle) {
    let now_ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0);
    let action = STATE
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .click(now_ms);
    crate::common::shell_log(app, &format!("tray_panel state action: {action:?}"));
    match action {
        Action::Open(generation) => open(app, generation),
        Action::Close => hide(),
    }
}

unsafe fn open(app: &tauri::AppHandle, generation: u64) {
    shell_log(
        app,
        &format!("tray_panel before panel lookup gen={generation}"),
    );
    if panel_ptr().is_none() {
        shell_log(app, "tray_panel before build_panel");
        let panel = build_panel();
        shell_log(app, "tray_panel after build_panel");
        PANEL.store(Retained::as_ptr(&panel) as *mut AnyObject, Ordering::SeqCst);
        std::mem::forget(panel); // 所有权转给 PANEL；与 pin 窗口同理常驻复用
        shell_log(app, "tray_panel before install_monitors");
        install_monitors();
        shell_log(app, "tray_panel after install_monitors");
    }
    let panel = panel_ptr().expect("panel just built");
    shell_log(app, "tray_panel before position");
    position(&panel);
    shell_log(app, "tray_panel after position");
    shell_log(app, "tray_panel before render");
    render(&panel, last_data()); // 骨架或上次数据，立即出现
    shell_log(app, "tray_panel after render");
    shell_log(app, "tray_panel before orderFrontRegardless");
    let _: () = msg_send![&*panel, orderFrontRegardless];
    let _: () = msg_send![&*panel, makeKeyWindow];
    shell_log(app, "tray_panel after orderFrontRegardless");
    let visible: bool = msg_send![&*panel, isVisible];
    shell_log(
        app,
        &format!(
            "tray_panel open gen={generation} skin={:?} visible={visible} monitors={}",
            current_skin(),
            MONITORS.load(Ordering::SeqCst),
        ),
    );

    let app = app.clone();
    std::thread::spawn(move || {
        let overview = data::fetch_overview(1);
        // 只在「仍是这一代、仍在打开中」时接受；Unavailable 不推进状态。
        let accepted = match &overview {
            Fetch::Ok(o) => {
                *LAST_DATA.lock().unwrap_or_else(|p| p.into_inner()) = Some(o.clone());
                STATE
                    .lock()
                    .unwrap_or_else(|p| p.into_inner())
                    .data_ready(generation)
            }
            Fetch::Unavailable => false,
        };
        let _ = app.run_on_main_thread(move || unsafe {
            if accepted {
                if let Some(panel) = panel_ptr() {
                    let visible: bool = msg_send![&*panel, isVisible];
                    if visible {
                        render(&panel, last_data());
                    }
                }
            }
        });
    });
}

unsafe fn hide() {
    if let Some(panel) = panel_ptr() {
        let was_visible: bool = msg_send![&*panel, isVisible];
        let _: () = msg_send![&*panel, orderOut: std::ptr::null::<AnyObject>()];
        let visible: bool = msg_send![&*panel, isVisible];
        if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).clone() {
            shell_log(
                &app,
                &format!("tray_panel orderOut was_visible={was_visible} visible={visible}"),
            );
        }
    }
    if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).clone() {
        shell_log(&app, "tray_panel hide");
    }
}

/// 外点 / 本应用其它窗口被点 / 跳转 / 退出前的收起。只在确实可见时才 orderOut。
unsafe fn dismiss() {
    if STATE.lock().unwrap_or_else(|p| p.into_inner()).dismiss() {
        hide();
    }
}

unsafe fn panel_ptr() -> Option<Retained<AnyObject>> {
    let raw = PANEL.load(Ordering::SeqCst);
    if raw.is_null() {
        None
    } else {
        Retained::retain(raw)
    }
}

fn last_data() -> Option<UsageOverview> {
    LAST_DATA.lock().unwrap_or_else(|p| p.into_inner()).clone()
}

unsafe fn current_skin() -> Skin {
    // 优先级：验收强制 > 前端上报 > 系统外观。
    forced_skin()
        .or_else(|| *SKIN.lock().unwrap_or_else(|p| p.into_inner()))
        .unwrap_or_else(|| palette::system_skin(system_is_light()))
}

/// 验收用强制皮肤：`GINNO_TRAY_PANEL_SKIN=dark|light|pixel`。真机验收矩阵要
/// 逐套皮肤截图，而主题偏好存在 webview 的 localStorage 里，自动化改它很绕；
/// 用环境变量启动即可。仅影响本面板；非法值忽略。
fn forced_skin() -> Option<Skin> {
    parse_forced_skin(&std::env::var("GINNO_TRAY_PANEL_SKIN").ok()?)
}

fn parse_forced_skin(v: &str) -> Option<Skin> {
    match v.trim() {
        "dark" => Some(Skin::Dark),
        "light" => Some(Skin::Light),
        "pixel" => Some(Skin::Pixel),
        _ => None,
    }
}

/// `NSApp.effectiveAppearance` 是否为浅色。Accessory 应用可能拿到
/// VibrantLight / VibrantDark，所以按「名字含 Dark」判定而不是只比 Aqua。
unsafe fn system_is_light() -> bool {
    let mtm = MainThreadMarker::new().expect("main thread");
    let app = objc2_app_kit::NSApplication::sharedApplication(mtm);
    let appearance: Option<Retained<AnyObject>> = msg_send![&*app, effectiveAppearance];
    let Some(appearance) = appearance else {
        return false;
    };
    let name: Retained<NSString> = msg_send![&*appearance, name];
    !name.to_string().contains("Dark")
}

// ---- 主线程：构建与定位 -------------------------------------------------------

/// 内容高度随皮肤：像素多 2pt 阴影边距。
fn content_height(p: Palette) -> f64 {
    HEADER_H
        + TABS_H
        + BODY_H
        + FOOTER_H
        + if p.chrome == Chrome::Flat {
            SHADOW_OFFSET
        } else {
            0.0
        }
}

unsafe fn build_panel() -> Retained<AnyObject> {
    let mtm = MainThreadMarker::new().expect("main thread");
    let h = content_height(Palette::of(current_skin()));
    let rect = NSRect::new(
        NSPoint::new(0.0, 0.0),
        NSSize::new(WIDTH + SHADOW_OFFSET, h),
    );
    // styleMask = NSWindowStyleMaskNonactivatingPanel（0x80）| Borderless（0）；
    // backing = NSBackingStoreBuffered（2）。数值经探针实测。
    let panel: Retained<objc2_app_kit::NSPanel> = msg_send![
        objc2_app_kit::NSPanel::alloc(mtm),
        initWithContentRect: rect,
        styleMask: 0x80usize,
        backing: 2usize,
        defer: false,
    ];
    let _: () = msg_send![&*panel, setLevel: 101i64]; // NSPopUpMenuWindowLevel
                                                      // NSWindowCollectionBehaviorCanJoinAllSpaces（1）| FullScreenAuxiliary（256）
    let behavior: u64 = 1 | 256;
    let _: () = msg_send![&*panel, setCollectionBehavior: behavior];
    let _: () = msg_send![&*panel, setHidesOnDeactivate: false];
    // A nonactivating panel still needs to become the key window to route the
    // first click into custom NSView controls. Keep the panel style nonactivating
    // so the main app does not steal focus.
    let _: () = msg_send![&*panel, setBecomesKeyOnlyIfNeeded: false];
    let _: () = msg_send![&*panel, setReleasedWhenClosed: false];
    let _: () = msg_send![&*panel, setOpaque: false];
    let clear: Retained<AnyObject> = msg_send![objc2_app_kit::NSColor::class(), clearColor];
    let _: () = msg_send![&*panel, setBackgroundColor: &*clear];
    // 阴影全部自绘（像素 = 硬偏移；毛玻璃 = 系统材质自带层次），关掉系统窗口阴影。
    let _: () = msg_send![&*panel, setHasShadow: false];
    to_any(panel)
}

/// 子类句柄 → `NSObject` 句柄（只改静态类型，对象不变）。
fn to_any<T: objc2::Message + objc2::RefEncode>(r: Retained<T>) -> Retained<AnyObject> {
    // SAFETY: 同一对象，仅擦除静态类型；retain 计数由 into_raw / retain 转移保持平衡。
    let raw = Retained::into_raw(r) as *mut AnyObject;
    unsafe { Retained::retain(raw) }.expect("live object")
}

/// 把面板放到托盘图标下方。
unsafe fn position(panel: &Retained<AnyObject>) {
    let screens = screens();
    let Some(anchor) = tray_anchor(&screens) else {
        return;
    };
    let h = content_height(Palette::of(current_skin()));
    let flat_screens: Vec<Screen> = screens.iter().map(|s| s.screen).collect();
    let placed = geom::place(anchor, (WIDTH + SHADOW_OFFSET, h), &flat_screens, GAP);
    let rect = NSRect::new(
        NSPoint::new(placed.x, placed.y),
        NSSize::new(placed.w, placed.h),
    );
    let _: () = msg_send![panel, setFrame: rect, display: false];
}

/// Tauri 托盘矩形（物理像素，左上角）→ AppKit 全局（逻辑点）。
///
/// tray-icon 的翻转基准是主屏像素高；x/y 乘的是托盘所在窗口的缩放。先用主屏
/// 缩放换一次定位到屏幕，再用那块屏幕的缩放重算一次（缩放一致时结果不变）。
unsafe fn tray_anchor(screens: &[ScreenInfo]) -> Option<Frame> {
    let app = APP.lock().unwrap_or_else(|p| p.into_inner()).clone()?;
    let rect = app.tray_by_id("ginno-tray")?.rect().ok().flatten()?;
    let main = screens.first()?;
    // tray-icon 报的是物理像素；防御性地兼容逻辑点（按主屏缩放换算）。
    let s0 = main.scale;
    let (x, y) = match rect.position {
        tauri::Position::Physical(p) => (p.x as f64, p.y as f64),
        tauri::Position::Logical(p) => (p.x * s0, p.y * s0),
    };
    let (w, h) = match rect.size {
        tauri::Size::Physical(s) => (s.width as f64, s.height as f64),
        tauri::Size::Logical(s) => (s.width * s0, s.height * s0),
    };
    let px = (x, y, w, h);
    let main_px_high = main.screen.frame.h * main.scale;
    let first = geom::tray_rect_to_appkit(px, main_px_high, main.scale);
    let (cx, cy) = first.center();
    let scale = screens
        .iter()
        .find(|s| s.screen.frame.contains(cx, cy))
        .map(|s| s.scale)
        .unwrap_or(main.scale);
    Some(geom::tray_rect_to_appkit(px, main_px_high, scale))
}

struct ScreenInfo {
    screen: Screen,
    scale: f64,
}

unsafe fn screens() -> Vec<ScreenInfo> {
    let list: Retained<AnyObject> = msg_send![objc2_app_kit::NSScreen::class(), screens];
    let count: usize = msg_send![&*list, count];
    (0..count)
        .map(|i| {
            let s: Retained<AnyObject> = msg_send![&*list, objectAtIndex: i];
            let frame: NSRect = msg_send![&*s, frame];
            let visible: NSRect = msg_send![&*s, visibleFrame];
            let scale: f64 = msg_send![&*s, backingScaleFactor];
            ScreenInfo {
                screen: Screen {
                    frame: Frame::new(
                        frame.origin.x,
                        frame.origin.y,
                        frame.size.width,
                        frame.size.height,
                    ),
                    visible: Frame::new(
                        visible.origin.x,
                        visible.origin.y,
                        visible.size.width,
                        visible.size.height,
                    ),
                },
                scale,
            }
        })
        .collect()
}

// ---- 主线程：绘制 -------------------------------------------------------------

/// 整体重建内容树（P0 内容小，重建最简单且不留旧视图）。
/// `data == None` → 骨架占位；`Some` → 填数。
unsafe fn render(panel: &Retained<AnyObject>, data: Option<UsageOverview>) {
    let data = data.as_ref();
    let mtm = MainThreadMarker::new().expect("main thread");
    let skin = current_skin();
    let p = Palette::of(skin);
    let lang = APP
        .lock()
        .unwrap_or_else(|l| l.into_inner())
        .as_ref()
        .map(shell_lang)
        .unwrap_or("zh")
        .to_string();

    let flat = p.chrome == Chrome::Flat;
    let sh = if flat { SHADOW_OFFSET } else { 0.0 };
    let full = NSSize::new(WIDTH + sh, content_height(p));
    let _: () = msg_send![panel, setContentSize: full];
    let cv: Retained<AnyObject> = msg_send![panel, contentView];
    let subs: Retained<AnyObject> = msg_send![&*cv, subviews];
    let _: () = msg_send![&*subs, makeObjectsPerformSelector: sel!(removeFromSuperview)];

    // 背景：毛玻璃材质，或像素画布。
    let full_rect = NSRect::new(NSPoint::new(0.0, 0.0), full);
    if flat {
        let canvas = PanelCanvas::new(full_rect, skin);
        let _: () = msg_send![&*cv, addSubview: &*canvas];
    } else {
        let vev: Retained<objc2_app_kit::NSVisualEffectView> =
            msg_send![objc2_app_kit::NSVisualEffectView::alloc(mtm), initWithFrame: full_rect];
        let vev = to_any(vev);
        let _: () = msg_send![&*vev, setMaterial: 5usize]; // NSVisualEffectMaterialMenu
        let _: () = msg_send![&*vev, setBlendingMode: 0usize]; // BehindWindow
        let _: () = msg_send![&*vev, setState: 1usize]; // FollowsWindowActiveState → 激活态材质（面板不激活，Active 更清楚）
        let _: () = msg_send![&*vev, setWantsLayer: true];
        // A layer-backed view may still report a nullable layer before it is
        // attached to the window. Never send CALayer messages through a nil
        // object during the first render.
        let layer: Option<Retained<AnyObject>> = msg_send![&*vev, layer];
        if let Some(layer) = layer {
            let _: () = msg_send![&*layer, setCornerRadius: p.corner_radius()];
            let _: () = msg_send![&*layer, setMasksToBounds: true];
            let _: () = msg_send![&*layer, setBorderWidth: 1.0f64];
            let cg: Retained<AnyObject> = msg_send![&*color(p.line), CGColor];
            let _: () = msg_send![&*layer, setBorderColor: &*cg];
        }
        let appearance_name = if skin == Skin::Dark {
            "NSAppearanceNameDarkAqua"
        } else {
            "NSAppearanceNameAqua"
        };
        let n = NSString::from_str(appearance_name);
        let ap: Option<Retained<AnyObject>> =
            msg_send![objc2_app_kit::NSAppearance::class(), appearanceNamed: &*n];
        if let Some(ap) = ap {
            let _: () = msg_send![&*vev, setAppearance: &*ap];
        }
        let _: () = msg_send![&*cv, addSubview: &*vev];
    }

    // 内容宿主：盖在背景之上，占据「卡片」区域（像素皮肤让出右下 2pt 阴影边）。
    let host_rect = NSRect::new(
        NSPoint::new(0.0, sh),
        NSSize::new(WIDTH, content_height(p) - sh),
    );
    let host = PanelHost::new(host_rect);
    let host = to_any(host);
    let _: () = msg_send![&*cv, addSubview: &*host];
    let hh = host_rect.size.height;

    // 页眉
    label(
        &host,
        "Ginno",
        13.0,
        0.3,
        p.txt,
        p.title_uses_monospace(),
        PAD,
        hh - HEADER_H + 12.0,
        false,
    );
    let status = match data {
        None => pick(&lang, "Loading…", "加载中…").to_string(),
        Some(o) if o.today.calls == 0 => {
            pick(&lang, "Today · no calls", "今天 · 无调用").to_string()
        }
        Some(o) => format!(
            "{} · {} {}",
            pick(&lang, "Today", "今天"),
            thousands(o.today.calls),
            pick(&lang, "calls", "次调用")
        ),
    };
    label(
        &host,
        &status,
        12.0,
        0.0,
        p.muted,
        false,
        WIDTH - PAD,
        hh - HEADER_H + 13.0,
        true,
    );

    // 页签（P0：静态展示，默认「运行」高亮；可切换在 P1）
    let tabs = [
        ("Run", "运行"),
        ("Sessions", "会话"),
        ("Usage", "用量"),
        ("Routes", "路由"),
    ];
    let tw = (WIDTH - PAD * 2.0) / tabs.len() as f64;
    for (i, (en, zh)) in tabs.iter().enumerate() {
        let selected = i == 0;
        label(
            &host,
            pick(&lang, en, zh),
            12.0,
            if selected { 0.3 } else { 0.0 },
            if selected { p.txt } else { p.muted },
            false,
            PAD + tw * i as f64,
            hh - HEADER_H - TABS_H + 12.0,
            false,
        );
    }
    let tabs_bottom = hh - HEADER_H - TABS_H;
    add_fill(
        &host,
        NSRect::new(
            NSPoint::new(PAD, tabs_bottom),
            NSSize::new(WIDTH - PAD * 2.0, 1.0),
        ),
        p.line,
        0.0,
        None,
    );
    add_fill(
        &host,
        NSRect::new(NSPoint::new(PAD, tabs_bottom), NSSize::new(tw, 2.0)),
        p.accent,
        0.0,
        None,
    );

    // KPI 卡
    let card = NSRect::new(
        NSPoint::new(PAD, FOOTER_H + 10.0),
        NSSize::new(WIDTH - PAD * 2.0, BODY_H - 20.0),
    );
    let card_view = add_fill(
        &host,
        card,
        p.card,
        if flat { 2.0 } else { 8.0 },
        if flat { Some(p.line) } else { None },
    );
    let (title, value, sub) = match data {
        None => (
            pick(&lang, "Tokens · Today", "Token · 今天").to_string(),
            "…".to_string(),
            String::new(),
        ),
        Some(o) => (
            pick(&lang, "Tokens · Today", "Token · 今天").to_string(),
            fmt_tokens(o.today.input_tokens as f64),
            format!(
                "{} {} · {} {}",
                pick(&lang, "in", "输入"),
                fmt_tokens(o.today.input_tokens as f64),
                pick(&lang, "out", "输出"),
                fmt_tokens(o.today.output_tokens as f64)
            ),
        ),
    };
    let ch = card.size.height;
    label(
        &card_view,
        &title,
        11.0,
        0.0,
        p.muted,
        false,
        10.0,
        ch - 11.0 - 12.0,
        false,
    );
    label(
        &card_view,
        &value,
        17.0,
        0.3,
        p.txt,
        false,
        10.0,
        ch - 11.0 - 12.0 - 26.0,
        false,
    );
    if !sub.is_empty() {
        label(
            &card_view, &sub, 10.0, 0.0, p.muted, false, 10.0, 10.0, false,
        );
    }

    // 底栏
    add_fill(
        &host,
        NSRect::new(NSPoint::new(0.0, FOOTER_H), NSSize::new(WIDTH, 1.0)),
        p.line,
        0.0,
        None,
    );
    let buttons: [(ButtonKind, &str, &str, bool); 3] = [
        (ButtonKind::Tasks, "Tasks", "任务中心", false),
        (ButtonKind::Main, "Main Window", "主窗口", true),
        (ButtonKind::Quit, "Quit", "退出", false),
    ];
    let bw = (WIDTH - PAD * 2.0 - 16.0) / buttons.len() as f64;
    for (i, (kind, en, zh, primary)) in buttons.iter().enumerate() {
        let r = NSRect::new(
            NSPoint::new(PAD + (bw + 8.0) * i as f64, 10.0),
            NSSize::new(bw, 32.0),
        );
        let b = ButtonView::build(r, *kind, pick(&lang, en, zh), *primary, p);
        let _: () = msg_send![&*host, addSubview: &*b];
    }
}

/// 左对齐标签：`y_top` 是文字顶边的位置（sizeToFit 后按实际高度落地）；
/// 右对齐：固定在 `x_right`，宽度 `RIGHT_W`。
/// 绘图辅助：参数多但都是同一标签的几何 / 字体属性，拆结构体只会更绕。
#[allow(clippy::too_many_arguments)]
unsafe fn label(
    parent: &Retained<AnyObject>,
    text: &str,
    size: f64,
    weight: f64,
    fg: Rgb,
    mono: bool,
    x: f64,
    y: f64,
    right: bool,
) {
    let s = NSString::from_str(text);
    let f: Retained<AnyObject> =
        msg_send![objc2_app_kit::NSTextField::class(), labelWithString: &*s];
    let font: Retained<AnyObject> = if mono {
        msg_send![objc2_app_kit::NSFont::class(), monospacedSystemFontOfSize: size, weight: weight]
    } else {
        msg_send![objc2_app_kit::NSFont::class(), systemFontOfSize: size, weight: weight]
    };
    let _: () = msg_send![&*f, setFont: &*font];
    let c = color(fg);
    let _: () = msg_send![&*f, setTextColor: &*c];
    let _: () = msg_send![&*f, setEditable: false];
    let _: () = msg_send![&*f, setSelectable: false];
    if right {
        const RIGHT_W: f64 = 200.0;
        let _: () = msg_send![&*f, setAlignment: 1usize]; // NSTextAlignmentRight
        let frame = NSRect::new(
            NSPoint::new(x - RIGHT_W, y),
            NSSize::new(RIGHT_W, size + 6.0),
        );
        let _: () = msg_send![&*f, setFrame: frame];
    } else {
        let _: () = msg_send![&*f, sizeToFit];
        let mut frame: NSRect = msg_send![&*f, frame];
        frame.origin = NSPoint::new(x, y + (size + 6.0) - frame.size.height);
        let _: () = msg_send![&*f, setFrame: frame];
    }
    let _: () = msg_send![parent, addSubview: &*f];
}

unsafe fn add_fill(
    parent: &Retained<AnyObject>,
    rect: NSRect,
    fill: Rgb,
    radius: f64,
    border: Option<Rgb>,
) -> Retained<AnyObject> {
    let v = FillView::new(rect, fill, radius, border);
    let _: () = msg_send![parent, addSubview: &*v];
    to_any(v)
}

unsafe fn color(c: Rgb) -> Retained<AnyObject> {
    msg_send![
        objc2_app_kit::NSColor::class(),
        colorWithSRGBRed: c.0, green: c.1, blue: c.2, alpha: c.3
    ]
}

unsafe fn fill_rect(r: NSRect, c: Rgb) {
    let _: () = msg_send![&*color(c), set];
    objc2_app_kit::NSRectFill(r);
}

unsafe fn stroke_rounded(r: NSRect, radius: f64, fill: Rgb, border: Option<Rgb>) {
    let path: Retained<AnyObject> = msg_send![objc2_app_kit::NSBezierPath::class(), bezierPathWithRoundedRect: r, xRadius: radius, yRadius: radius];
    let _: () = msg_send![&*color(fill), set];
    let _: () = msg_send![&path, fill];
    if let Some(b) = border {
        let _: () = msg_send![&path, setLineWidth: 1.0f64];
        let _: () = msg_send![&*color(b), set];
        let _: () = msg_send![&path, stroke];
    }
}

// ---- 主线程：监听 -------------------------------------------------------------

/// 外点关闭。全局监听只看「本应用之外」的点击；本应用其它窗口（主窗口、悬浮窗）
/// 的点击走本地监听——点到面板以外的任何窗口都收起。两者都不需要辅助功能权限
/// （只有键盘监听才需要）。block 必须常驻，否则监听失效。
unsafe fn install_monitors() {
    if MONITORS.swap(true, Ordering::SeqCst) {
        return;
    }
    let mask: u64 = (1 << 1) | (1 << 3); // LeftMouseDown | RightMouseDown
    let global: RcBlock<dyn Fn(NonNull<NSEvent>)> = RcBlock::new(|_| unsafe { dismiss() });
    let _gm: *mut AnyObject =
        msg_send![NSEvent::class(), addGlobalMonitorForEventsMatchingMask: mask, handler: &*global];
    let local: RcBlock<dyn Fn(NonNull<NSEvent>) -> *mut AnyObject> =
        RcBlock::new(|e: NonNull<NSEvent>| -> *mut AnyObject {
            unsafe {
                let ev: &NSEvent = e.as_ref();
                let panel = panel_ptr();
                let window: Option<Retained<AnyObject>> = msg_send![ev, window];
                // Nonactivating panels can deliver their first click with a
                // nil event.window. Treat that as an in-panel candidate and let
                // hit-testing route it to the control. Dismiss only when AppKit
                // explicitly identifies a different window.
                if let (Some(panel), Some(window)) = (&panel, &window) {
                    if !std::ptr::eq(Retained::as_ptr(panel), Retained::as_ptr(window)) {
                        dismiss();
                    }
                }
            }
            e.as_ptr().cast::<AnyObject>()
        });
    let _lm: *mut AnyObject =
        msg_send![NSEvent::class(), addLocalMonitorForEventsMatchingMask: mask, handler: &*local];
    // 监听器常驻，block 必须同样常驻：有意泄漏（进程生命周期，一次性 2 个对象）。
    std::mem::forget((global, local));
    if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).clone() {
        shell_log(&app, "tray_panel monitors installed");
    }
}

// ---- 自定义视图 ---------------------------------------------------------------

/// 内容宿主必须接收非激活面板的首击，否则本地外点监听会先收起面板。
struct HostIvars;

define_class!(
    #[unsafe(super(NSView))]
    #[ivars = HostIvars]
    struct PanelHost;

    impl PanelHost {
        #[unsafe(method_id(initWithFrame:))]
        fn init_with_frame(this: Allocated<Self>, frame: NSRect) -> Retained<Self> {
            let this = this.set_ivars(HostIvars);
            unsafe { msg_send![super(this), initWithFrame: frame] }
        }

        #[unsafe(method(acceptsFirstMouse))]
        fn accepts_first_mouse(&self) -> bool {
            true
        }
    }
);

impl PanelHost {
    unsafe fn new(rect: NSRect) -> Retained<Self> {
        let mtm = MainThreadMarker::new().expect("main thread");
        msg_send![PanelHost::alloc(mtm), initWithFrame: rect]
    }
}

/// 像素皮肤的根画布：纯色实底 + 1pt 实线框 + 2pt 圆角 + 右下 2pt 硬偏移阴影。
struct CanvasIvars {
    skin: Skin,
}

thread_local! {
    /// 构造参数只能经 ObjC 的 `initWithFrame:` 进入实例，而选择子不能带 Rust 参数：
    /// 主线程上先入队，类内的 init 取走。三者都只在主线程使用。
    static PENDING_CANVAS: std::cell::RefCell<Option<CanvasIvars>> = const { std::cell::RefCell::new(None) };
    static PENDING_FILL: std::cell::RefCell<Option<FillIvars>> = const { std::cell::RefCell::new(None) };
    static PENDING_BUTTON: std::cell::RefCell<Option<ButtonIvars>> = const { std::cell::RefCell::new(None) };
}

define_class!(
    // SAFETY: NSView 没有额外的子类化要求；不实现 Drop。
    #[unsafe(super(NSView))]
    #[ivars = CanvasIvars]
    struct PanelCanvas;

    impl PanelCanvas {
        #[unsafe(method_id(initWithFrame:))]
        fn init_with_frame(this: Allocated<Self>, frame: NSRect) -> Retained<Self> {
            let ivars = PENDING_CANVAS.with(|p| p.borrow_mut().take()).expect("PanelCanvas ivars queued");
            let this = this.set_ivars(ivars);
            unsafe { msg_send![super(this), initWithFrame: frame] }
        }

        #[unsafe(method(drawRect:))]
        fn draw(&self, _dirty: NSRect) {
            unsafe {
                let p = Palette::of(self.ivars().skin);
                let b: NSRect = msg_send![self, bounds];
                let w = b.size.width - SHADOW_OFFSET;
                let h = b.size.height - SHADOW_OFFSET;
                fill_rect(NSRect::new(NSPoint::new(SHADOW_OFFSET, 0.0), NSSize::new(w, h)), p.shadow.unwrap_or(p.line2));
                let card = NSRect::new(NSPoint::new(0.0, SHADOW_OFFSET), NSSize::new(w, h));
                // 先填满再描圆角边：硬阴影风格下直角实底 + 圆角描边即像素外观。
                stroke_rounded(card, p.corner_radius(), p.panel, p.frame);
            }
        }

        #[unsafe(method(isOpaque))]
        fn is_opaque(&self) -> bool {
            false
        }
    }
);

impl PanelCanvas {
    unsafe fn new(rect: NSRect, skin: Skin) -> Retained<Self> {
        let mtm = MainThreadMarker::new().expect("main thread");
        PENDING_CANVAS.with(|p| *p.borrow_mut() = Some(CanvasIvars { skin }));
        msg_send![PanelCanvas::alloc(mtm), initWithFrame: rect]
    }
}

/// 纯色圆角矩形（分隔线 / 页签下划线 / KPI 卡底）。
struct FillIvars {
    fill: Rgb,
    radius: f64,
    border: Option<Rgb>,
}

define_class!(
    // SAFETY: NSView 没有额外的子类化要求；不实现 Drop。
    #[unsafe(super(NSView))]
    #[ivars = FillIvars]
    struct FillView;

    impl FillView {
        #[unsafe(method_id(initWithFrame:))]
        fn init_with_frame(this: Allocated<Self>, frame: NSRect) -> Retained<Self> {
            let ivars = PENDING_FILL.with(|p| p.borrow_mut().take()).expect("FillView ivars queued");
            let this = this.set_ivars(ivars);
            unsafe { msg_send![super(this), initWithFrame: frame] }
        }

        #[unsafe(method(drawRect:))]
        fn draw(&self, _dirty: NSRect) {
            unsafe {
                let b: NSRect = msg_send![self, bounds];
                let i = self.ivars();
                // 内缩 0.5pt，让 1pt 描边完整落在像素上。
                let r = NSRect::new(NSPoint::new(0.5, 0.5), NSSize::new(b.size.width - 1.0, b.size.height - 1.0));
                if i.border.is_some() || i.radius > 0.0 {
                    stroke_rounded(r, i.radius, i.fill, i.border);
                } else {
                    fill_rect(b, i.fill);
                }
            }
        }

        #[unsafe(method(isOpaque))]
        fn is_opaque(&self) -> bool {
            true
        }

        /// 空白区域也吞掉鼠标：不让点击穿到下面的窗口。
        #[unsafe(method(mouseDown:))]
        fn mouse_down(&self, _e: &NSEvent) {}
    }
);

impl FillView {
    unsafe fn new(rect: NSRect, fill: Rgb, radius: f64, border: Option<Rgb>) -> Retained<Self> {
        let mtm = MainThreadMarker::new().expect("main thread");
        PENDING_FILL.with(|p| {
            *p.borrow_mut() = Some(FillIvars {
                fill,
                radius,
                border,
            })
        });
        msg_send![FillView::alloc(mtm), initWithFrame: rect]
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ButtonKind {
    Tasks,
    Main,
    Quit,
}

struct ButtonIvars {
    kind: ButtonKind,
    fill: Rgb,
    radius: f64,
    /// 毛玻璃皮肤：1pt 线框；像素皮肤：None（由硬阴影界定）。
    border: Option<Rgb>,
    /// 仅像素皮肤。
    shadow: Option<Rgb>,
    pressed: std::sync::atomic::AtomicBool,
}

define_class!(
    // SAFETY: NSView 没有额外的子类化要求；不实现 Drop。Cell 只在主线程读写。
    #[unsafe(super(NSView))]
    #[ivars = ButtonIvars]
    struct ButtonView;

    impl ButtonView {
        #[unsafe(method_id(initWithFrame:))]
        fn init_with_frame(this: Allocated<Self>, frame: NSRect) -> Retained<Self> {
            let ivars = PENDING_BUTTON.with(|p| p.borrow_mut().take()).expect("ButtonView ivars queued");
            let this = this.set_ivars(ivars);
            unsafe { msg_send![super(this), initWithFrame: frame] }
        }

        #[unsafe(method(drawRect:))]
        fn draw(&self, _dirty: NSRect) {
            unsafe {
                let b: NSRect = msg_send![self, bounds];
                let i = self.ivars();
                let pressed = i.pressed.load(Ordering::SeqCst);
                let ox = if pressed { 1.0 } else { 0.0 };
                if let Some(s) = i.shadow {
                    fill_rect(NSRect::new(NSPoint::new(2.0, 0.0), NSSize::new(b.size.width - 2.0, b.size.height - 2.0)), s);
                }
                let r = NSRect::new(NSPoint::new(ox, b.size.height - 2.0 - ox), NSSize::new(b.size.width - 2.0, b.size.height - 2.0));
                if i.shadow.is_some() {
                    // 像素：硬阴影 + 实底 + 顶部内高光；按下时整体右下移 1pt。
                    fill_rect(r, i.fill);
                    if !pressed {
                        fill_rect(NSRect::new(NSPoint::new(r.origin.x + 1.0, r.origin.y + r.size.height - 2.0), NSSize::new(r.size.width - 2.0, 1.0)), Rgb(1.0, 1.0, 1.0, 0.35));
                    }
                } else {
                    stroke_rounded(NSRect::new(NSPoint::new(0.5, 0.5), NSSize::new(b.size.width - 1.0, b.size.height - 1.0)), i.radius, i.fill, i.border);
                }
            }
        }

        #[unsafe(method(isOpaque))]
        fn is_opaque(&self) -> bool {
            false
        }

        #[unsafe(method(mouseDown:))]
        fn mouse_down(&self, _e: &NSEvent) {
            unsafe {
                if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).clone() {
                    shell_log(&app, &format!("tray_panel button mouseDown kind={:?}", self.ivars().kind as u8));
                }
                self.ivars().pressed.store(true, Ordering::SeqCst);
                let _: () = msg_send![self, setNeedsDisplay: true];
                dispatch(self.ivars().kind);
                self.ivars().pressed.store(false, Ordering::SeqCst);
                let _: () = msg_send![self, setNeedsDisplay: true];
            }
        }

        /// 非激活面板里的「首次点击」必须被本视图接受，而不是只用来激活。
        #[unsafe(method(acceptsFirstMouse))]
        fn accepts_first_mouse(&self) -> bool {
            true
        }
    }
);

impl ButtonView {
    unsafe fn build(
        rect: NSRect,
        kind: ButtonKind,
        title: &str,
        primary: bool,
        p: Palette,
    ) -> Retained<NSView> {
        let mtm = MainThreadMarker::new().expect("main thread");
        let flat = p.chrome == Chrome::Flat;
        let (fill, fg) = if primary {
            (p.accent_btn, p.on_accent)
        } else {
            (p.card2, p.txt)
        };
        let ivars = ButtonIvars {
            kind,
            fill,
            radius: if flat { 2.0 } else { 6.0 },
            border: if flat { None } else { Some(p.line) },
            shadow: if flat { p.shadow } else { None },
            pressed: std::sync::atomic::AtomicBool::new(false),
        };
        PENDING_BUTTON.with(|p| *p.borrow_mut() = Some(ivars));
        let view: Retained<Self> = msg_send![ButtonView::alloc(mtm), initWithFrame: rect];
        let view_any = to_any(view);
        // 文字由子标签负责（系统字体渲染，抗锯齿交给系统；像素皮肤按 web 口径只给标题用等宽）。
        label(
            &view_any,
            title,
            12.0,
            if primary { 0.3 } else { 0.0 },
            fg,
            false,
            0.0,
            0.0,
            false,
        );
        // 居中标签。
        let subs: Retained<AnyObject> = msg_send![&*view_any, subviews];
        // `firstObject` is nullable at the Objective-C boundary. Do not materialize
        // nil as a non-null Retained object because that would make the next `frame`
        // message undefined and can terminate the desktop process during render.
        let first: Option<Retained<AnyObject>> = msg_send![&*subs, firstObject];
        if let Some(first) = first {
            let tf: NSRect = msg_send![&*first, frame];
            let _: () = msg_send![&*first, setFrameOrigin: NSPoint::new((rect.size.width - tf.size.width) / 2.0, (rect.size.height - tf.size.height) / 2.0 + 1.0)];
        }
        // 自定义视图必须自己回 NSView 型句柄供 addSubview 使用。
        unsafe fn as_view(v: Retained<AnyObject>) -> Retained<NSView> {
            let raw = Retained::into_raw(v) as *mut NSView;
            unsafe { Retained::retain(raw) }.expect("live view")
        }
        as_view(view_any)
    }
}

/// 底栏按钮 → 与右键菜单完全相同的调用链（见 `tray.rs`）。
unsafe fn dispatch(kind: ButtonKind) {
    if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).clone() {
        shell_log(&app, &format!("tray_panel dispatch kind={kind:?}"));
    }
    let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).clone() else {
        return;
    };
    // 先收起面板，再执行动作（顺序与右键菜单一致：不让面板盖住目标窗口）。
    dismiss();
    match kind {
        ButtonKind::Tasks => crate::notify::focus_and_open(&app, "tasks-overview", ""),
        ButtonKind::Main => {
            if let Some(w) = app.get_webview_window("main") {
                let _ = w.show();
                let _ = w.unminimize();
                let _ = w.set_focus();
                crate::common::sync_dock_policy(&app);
            }
        }
        // app.exit 触发 ExitRequested（退出确认门）再 Exit（结束 sidecar）——与 ⌘Q 同路。
        ButtonKind::Quit => app.exit(0),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn l1_26_content_height_only_grows_for_pixel() {
        let blurred = content_height(Palette::of(Skin::Dark));
        assert_eq!(blurred, HEADER_H + TABS_H + BODY_H + FOOTER_H);
        assert_eq!(content_height(Palette::of(Skin::Light)), blurred);
        assert_eq!(
            content_height(Palette::of(Skin::Pixel)),
            blurred + SHADOW_OFFSET
        );
    }

    #[test]
    fn l1_28_forced_skin_env_parsing() {
        assert_eq!(parse_forced_skin("dark"), Some(Skin::Dark));
        assert_eq!(parse_forced_skin(" light "), Some(Skin::Light));
        assert_eq!(parse_forced_skin("pixel"), Some(Skin::Pixel));
        assert_eq!(parse_forced_skin(""), None);
        assert_eq!(parse_forced_skin("pixel-desktop"), None); // 只认皮肤名，不认偏好名
    }

    #[test]
    fn l1_27_panel_width_fits_min_display() {
        // 最窄的 Mac 逻辑宽度 1024：面板 + 阴影远小于屏宽。
        assert!(WIDTH + SHADOW_OFFSET < 1024.0);
    }
}
