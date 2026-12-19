//! 纯几何：托盘矩形 → 面板位置。不碰 AppKit，全部可单测。
//!
//! 坐标口径（P0 探针实证）：
//! - tray-icon `rect()`：物理像素，左上角原点（相对主屏像素高翻转）；
//! - AppKit 全局：逻辑点，左下角原点，原点在主屏左下角。
//!
//! 探针实测往返误差 Δ=0.00（2560×1440 缩放 1；缩放 2 由单测钉住换算公式）。

/// AppKit 全局坐标系下的矩形（逻辑点，左下角原点）。
#[derive(Debug, Clone, Copy, PartialEq)]
pub(crate) struct Frame {
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
}

impl Frame {
    pub(crate) const fn new(x: f64, y: f64, w: f64, h: f64) -> Self {
        Self { x, y, w, h }
    }
    pub(crate) fn max_y(&self) -> f64 {
        self.y + self.h
    }
    pub(crate) fn center(&self) -> (f64, f64) {
        (self.x + self.w / 2.0, self.y + self.h / 2.0)
    }
    /// 含边界（半开区间，避免相邻屏幕共享边线时判到两块）。
    pub(crate) fn contains(&self, px: f64, py: f64) -> bool {
        px >= self.x && px < self.x + self.w && py >= self.y && py < self.y + self.h
    }
}

/// 一块屏幕：完整 frame + 可用区（去掉菜单栏 / Dock）。
#[derive(Debug, Clone, Copy)]
pub(crate) struct Screen {
    pub frame: Frame,
    pub visible: Frame,
}

/// tray-icon `rect()`（物理像素，左上角原点）→ AppKit 全局（逻辑点）。
///
/// `main_px_high` = 主屏 `frame.size.height * backingScaleFactor`（探针日志
/// 里的 `mainDisplayPxHigh`），即 tray-icon 翻转时用的那个数。
pub(crate) fn tray_rect_to_appkit(
    rect: (f64, f64, f64, f64),
    main_px_high: f64,
    scale: f64,
) -> Frame {
    let (x, y, w, h) = rect;
    let s = if scale > 0.0 { scale } else { 1.0 };
    Frame::new(x / s, (main_px_high - y - h) / s, w / s, h / s)
}

/// 面板贴着托盘图标、在菜单栏下方展开。规则：
/// - 取包含锚点中心的屏幕；没有则回退主屏（`screens[0]`）；一块都没有 → 原点。
/// - 水平居中于锚点，越界时贴 `visible` 左/右边。
/// - 顶边 = `visible.max_y − gap`；高度超过可用高时夹到可用高（内容区自行滚动）。
pub(crate) fn place(anchor: Frame, size: (f64, f64), screens: &[Screen], gap: f64) -> Frame {
    let (w, h) = size;
    let (cx, _) = anchor.center();
    let Some(screen) = pick_screen(anchor, screens) else {
        // 一块屏幕都没有（理论上的极端）：尺寸原样、不夹高度，位置放主屏原点上方。
        return Frame::new(cx - w / 2.0, 0.0, w, h);
    };
    let vis = screen.visible;
    let avail_h = (vis.h - gap * 2.0).max(0.0);
    let h = h.min(avail_h);
    let x = clamp(cx - w / 2.0, vis.x, (vis.x + vis.w - w).max(vis.x));
    Frame::new(x, vis.max_y() - gap - h, w, h)
}

fn pick_screen(anchor: Frame, screens: &[Screen]) -> Option<Screen> {
    let (cx, cy) = anchor.center();
    screens
        .iter()
        .copied()
        .find(|s| s.frame.contains(cx, cy))
        .or_else(|| screens.first().copied())
}

fn clamp(v: f64, lo: f64, hi: f64) -> f64 {
    v.max(lo).min(hi)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 主屏 2560×1440（缩放 1），菜单栏 24pt。
    fn main_screen() -> Screen {
        Screen {
            frame: Frame::new(0.0, 0.0, 2560.0, 1440.0),
            visible: Frame::new(0.0, 0.0, 2560.0, 1416.0),
        }
    }

    const SIZE: (f64, f64) = (340.0, 420.0);

    #[test]
    fn l1_1_tray_top_right_places_panel_under_menubar() {
        let anchor = tray_rect_to_appkit((2400.0, 0.0, 40.0, 24.0), 1440.0, 1.0);
        assert_eq!(anchor, Frame::new(2400.0, 1416.0, 40.0, 24.0));
        let p = place(anchor, SIZE, &[main_screen()], 4.0);
        assert_eq!(p.max_y(), 1412.0); // 顶边 = visible 顶 − 4
        assert_eq!(p.x + p.w, 2560.0); // 340 宽放不下 → 贴右缘，不越界
    }

    #[test]
    fn l1_1b_tray_with_room_is_centered() {
        let anchor = tray_rect_to_appkit((1200.0, 0.0, 40.0, 24.0), 1440.0, 1.0);
        let p = place(anchor, SIZE, &[main_screen()], 4.0);
        assert_eq!(p.x + p.w / 2.0, 1220.0);
        assert_eq!(p.h, 420.0);
    }

    #[test]
    fn l1_2_tray_near_left_edge_sticks_to_screen_edge() {
        let anchor = Frame::new(0.0, 1416.0, 40.0, 24.0);
        let p = place(anchor, SIZE, &[main_screen()], 4.0);
        assert_eq!(p.x, 0.0);
        assert!(p.x >= 0.0);
    }

    #[test]
    fn l1_2b_tray_near_right_edge_sticks_to_right_edge() {
        let anchor = Frame::new(2530.0, 1416.0, 30.0, 24.0);
        let p = place(anchor, SIZE, &[main_screen()], 4.0);
        assert_eq!(p.x + p.w, 2560.0);
    }

    #[test]
    fn l1_3_secondary_display_uses_its_own_frame() {
        // 副屏在主屏左侧、比主屏矮：AppKit 里 x 为负、y 有偏移。
        let secondary = Screen {
            frame: Frame::new(-1920.0, 400.0, 1920.0, 1080.0),
            visible: Frame::new(-1920.0, 400.0, 1920.0, 1056.0),
        };
        let anchor = Frame::new(-60.0, 1432.0, 40.0, 24.0);
        let p = place(anchor, SIZE, &[main_screen(), secondary], 4.0);
        assert!(
            p.x >= -1920.0 && p.x + p.w <= 0.0,
            "panel must stay on the secondary: {p:?}"
        );
        assert_eq!(p.max_y(), secondary.visible.max_y() - 4.0);
    }

    #[test]
    fn l1_4_short_screen_clamps_height() {
        let tiny = Screen {
            frame: Frame::new(0.0, 0.0, 800.0, 300.0),
            visible: Frame::new(0.0, 0.0, 800.0, 276.0),
        };
        let anchor = Frame::new(400.0, 276.0, 40.0, 24.0);
        let p = place(anchor, SIZE, &[tiny], 4.0);
        assert_eq!(p.h, 276.0 - 8.0);
        assert_eq!(p.y, 4.0);
    }

    #[test]
    fn l1_5_retina_physical_pixels_match_logical_input() {
        // 同一个托盘位置：物理像素（缩放 2）与已换算好的逻辑点必须得到同一结果。
        let px = tray_rect_to_appkit((4800.0, 0.0, 80.0, 48.0), 2880.0, 2.0);
        let logical = Frame::new(2400.0, 1416.0, 40.0, 24.0);
        assert!((px.x - logical.x).abs() < 1e-9 && (px.y - logical.y).abs() < 1e-9);
        assert!((px.w - logical.w).abs() < 1e-9 && (px.h - logical.h).abs() < 1e-9);
    }

    #[test]
    fn l1_5b_zero_scale_does_not_divide_by_zero() {
        let f = tray_rect_to_appkit((100.0, 0.0, 40.0, 24.0), 1440.0, 0.0);
        assert!(f.x.is_finite() && f.y.is_finite());
    }

    #[test]
    fn l1_6_no_tray_rect_falls_back_without_panicking() {
        // 空屏幕表：不 panic，尺寸保持（不夹高度），水平仍居中于锚点。
        let none = place(Frame::new(2559.0, 1415.0, 1.0, 1.0), SIZE, &[], 4.0);
        assert_eq!((none.w, none.h), SIZE);
        assert_eq!(none.x + none.w / 2.0, 2559.5);
        assert!(none.x.is_finite() && none.y.is_finite());
        // 有屏幕但锚点不在任何屏幕内：取第一块（主屏）并贴其右上角。
        let fallback = place(
            Frame::new(9000.0, 9000.0, 1.0, 1.0),
            SIZE,
            &[main_screen()],
            4.0,
        );
        assert_eq!(fallback.x + fallback.w, 2560.0);
        assert_eq!(fallback.max_y(), 1412.0);
    }

    #[test]
    fn frame_contains_is_half_open() {
        let f = Frame::new(0.0, 0.0, 10.0, 10.0);
        assert!(f.contains(0.0, 0.0));
        assert!(!f.contains(10.0, 5.0));
    }
}
