//! 三套皮肤（暗 / 亮 / 像素）的调色板，数值原样移植自前端：
//! - 暗：`apps/web/src/app/globals.css` `:root`
//! - 亮：同文件 `html.light`
//! - 像素：`apps/web/src/themes/pixel-desktop/theme.css` `html.light.pixel-desktop`
//!
//! 改前端 token 时这里必须同步（键集合一致性由单测钉住）。

/// 外观模式：决定边框 / 阴影 / 圆角 / 动画的形态。控件只读这个，不读皮肤名。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Chrome {
    /// 系统毛玻璃材质 + 12pt 圆角 + 柔和层次（暗 / 亮）。
    Blurred,
    /// 纯色实底 + 1pt 实线框 + 2pt 圆角 + 硬偏移阴影（像素）。
    Flat,
}

/// sRGB 0–1。
#[derive(Debug, Clone, Copy, PartialEq)]
pub(crate) struct Rgb(pub f64, pub f64, pub f64, pub f64);

impl Rgb {
    /// 0–255 的 sRGB。
    pub(crate) const fn srgb(r: f64, g: f64, b: f64) -> Self {
        Self(r / 255.0, g / 255.0, b / 255.0, 1.0)
    }
    /// 十六进制字面量用：`Rgb::hex8(0x64, 0x5a, 0x76)`。
    pub(crate) const fn hex8(r: i32, g: i32, b: i32) -> Self {
        Self(r as f64 / 255.0, g as f64 / 255.0, b as f64 / 255.0, 1.0)
    }
    /// 相对亮度（WCAG）。
    fn luminance(&self) -> f64 {
        let f = |c: f64| {
            let c = c.clamp(0.0, 1.0);
            if c <= 0.03928 {
                c / 12.92
            } else {
                ((c + 0.055) / 1.055).powf(2.4)
            }
        };
        0.2126 * f(self.0) + 0.7152 * f(self.1) + 0.0722 * f(self.2)
    }
}

/// WCAG 对比度（≥ 4.5 为正文达标，≥ 3.0 为图形达标）。P0 仅单测调用；
/// P2 的图表配色检查会在运行时用到。
#[allow(dead_code)]
pub(crate) fn contrast(a: Rgb, b: Rgb) -> f64 {
    let (la, lb) = (a.luminance(), b.luminance());
    let (hi, lo) = if la >= lb { (la, lb) } else { (lb, la) };
    (hi + 0.05) / (lo + 0.05)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Skin {
    Dark,
    Light,
    Pixel,
}

/// 字段按三套皮肤整体保留（含 P1/P2 才用到的 base / faint / running / waiting），
/// 保证调色板与前端 token 一一对应、单测可整体校验。
#[allow(dead_code)]
#[derive(Debug, Clone, Copy)]
pub(crate) struct Palette {
    pub skin: Skin,
    pub chrome: Chrome,
    pub base: Rgb,
    pub panel: Rgb,
    pub card: Rgb,
    pub card2: Rgb,
    pub line: Rgb,
    pub line2: Rgb,
    pub txt: Rgb,
    pub muted: Rgb,
    pub faint: Rgb,
    pub accent: Rgb,
    /// 运行状态点。像素皮肤下**只作图形**：#227f62 对像素底 4.43:1 < 4.5。
    pub running: Rgb,
    /// 待决策。文字可用（像素底 4.55:1）。
    pub waiting: Rgb,
    /// 主按钮底色。暗色下 **不能**直接用 `accent`：白字对 `#8b5cf6` 只有
    /// 4.23:1（单测抓到的），降一档到 violet-600 `#7c3aed` → 5.70:1。
    pub accent_btn: Rgb,
    /// 按钮上的前景色（白）。
    pub on_accent: Rgb,
    /// 仅像素皮肤：实线框 / 硬阴影 / 页签选中底线。
    pub frame: Option<Rgb>,
    pub shadow: Option<Rgb>,
}

impl Palette {
    pub(crate) const fn of(skin: Skin) -> Self {
        match skin {
            Skin::Dark => Self {
                skin,
                chrome: Chrome::Blurred,
                base: Rgb::srgb(10.0, 10.0, 15.0),
                panel: Rgb::srgb(14.0, 14.0, 21.0),
                card: Rgb::srgb(21.0, 21.0, 29.0),
                card2: Rgb::srgb(27.0, 27.0, 37.0),
                line: Rgb::srgb(38.0, 38.0, 50.0),
                line2: Rgb::srgb(52.0, 52.0, 63.0),
                txt: Rgb::srgb(233.0, 233.0, 240.0),
                muted: Rgb::srgb(154.0, 154.0, 166.0),
                faint: Rgb::srgb(98.0, 98.0, 110.0),
                accent: Rgb::srgb(139.0, 92.0, 246.0),
                accent_btn: Rgb::hex8(0x7c, 0x3a, 0xed),
                // operation-state running 暗色取值之一（#34d399）。
                running: Rgb::hex8(0x34, 0xd3, 0x99),
                waiting: Rgb::hex8(0xf5, 0x9e, 0x0b),
                on_accent: Rgb::srgb(255.0, 255.0, 255.0),
                frame: None,
                shadow: None,
            },
            Skin::Light => Self {
                skin,
                chrome: Chrome::Blurred,
                base: Rgb::srgb(248.0, 248.0, 250.0),
                panel: Rgb::srgb(255.0, 255.0, 255.0),
                card: Rgb::srgb(255.0, 255.0, 255.0),
                card2: Rgb::srgb(243.0, 243.0, 247.0),
                line: Rgb::srgb(226.0, 226.0, 234.0),
                line2: Rgb::srgb(212.0, 212.0, 222.0),
                txt: Rgb::srgb(23.0, 23.0, 30.0),
                muted: Rgb::srgb(90.0, 90.0, 102.0),
                faint: Rgb::srgb(130.0, 130.0, 142.0),
                accent: Rgb::srgb(124.0, 58.0, 237.0),
                accent_btn: Rgb::srgb(124.0, 58.0, 237.0),
                // operation-state running 浅色取值（#227f62）。
                running: Rgb::hex8(0x22, 0x7f, 0x62),
                // operation-state waiting 浅色取值（#ad5726）。
                waiting: Rgb::hex8(0xad, 0x57, 0x26),
                on_accent: Rgb::srgb(255.0, 255.0, 255.0),
                frame: None,
                shadow: None,
            },
            Skin::Pixel => Self {
                skin,
                chrome: Chrome::Flat,
                base: Rgb::srgb(250.0, 249.0, 245.0),
                panel: Rgb::srgb(245.0, 242.0, 249.0),
                card: Rgb::srgb(255.0, 254.0, 250.0),
                card2: Rgb::srgb(232.0, 226.0, 243.0),
                line: Rgb::srgb(198.0, 190.0, 210.0),
                line2: Rgb::srgb(137.0, 127.0, 153.0),
                txt: Rgb::srgb(37.0, 34.0, 56.0),
                muted: Rgb::srgb(86.0, 78.0, 100.0),
                faint: Rgb::srgb(101.0, 93.0, 114.0),
                accent: Rgb::srgb(84.0, 66.0, 155.0),
                accent_btn: Rgb::srgb(84.0, 66.0, 155.0),
                running: Rgb::hex8(0x22, 0x7f, 0x62),
                waiting: Rgb::hex8(0xad, 0x57, 0x26),
                on_accent: Rgb::srgb(255.0, 255.0, 255.0),
                frame: Some(Rgb::hex8(0x64, 0x5a, 0x76)),
                shadow: Some(Rgb::hex8(0x82, 0x76, 0x8e)),
            },
        }
    }

    /// 像素皮肤用等宽字体（与 web 端品牌行范围一致），其余系统字体。
    pub(crate) fn title_uses_monospace(self) -> bool {
        self.chrome == Chrome::Flat
    }

    /// 圆角半径（pt）。
    pub(crate) fn corner_radius(self) -> f64 {
        match self.chrome {
            Chrome::Blurred => 12.0,
            Chrome::Flat => 2.0,
        }
    }
}

/// 主题归约：偏好 + 系统是否为浅色 → 皮肤。
///
/// - `pixel` 恒为 Pixel（浅色底，与前端 `resolveTheme` 一致）；
/// - `system` 由 `system_is_light` 决定。
pub(crate) fn resolve_skin(pref: ThemePreference, system_is_light: bool) -> Skin {
    match pref {
        ThemePreference::PixelDesktop => Skin::Pixel,
        ThemePreference::Light => Skin::Light,
        ThemePreference::Dark => Skin::Dark,
        ThemePreference::System => system_skin(system_is_light),
    }
}

/// 未上报前的回退：只看系统外观。
pub(crate) fn system_skin(system_is_light: bool) -> Skin {
    if system_is_light {
        Skin::Light
    } else {
        Skin::Dark
    }
}

use crate::tray_panel::ThemePreference;

#[cfg(test)]
mod tests {
    use super::*;

    const ALL: [Skin; 3] = [Skin::Dark, Skin::Light, Skin::Pixel];

    fn c(a: Rgb, b: Rgb) -> f64 {
        (contrast(a, b) * 100.0).round() / 100.0
    }

    #[test]
    fn l1_10_text_colors_meet_4_5_on_panel() {
        for skin in ALL {
            let p = Palette::of(skin);
            assert!(
                c(p.txt, p.panel) >= 4.5,
                "{skin:?} txt {:.2}",
                c(p.txt, p.panel)
            );
            assert!(
                c(p.muted, p.panel) >= 4.5,
                "{skin:?} muted {:.2}",
                c(p.muted, p.panel)
            );
            assert!(c(p.txt, p.card) >= 4.5, "{skin:?} txt on card");
            assert!(
                c(p.on_accent, p.accent_btn) >= 4.5,
                "{skin:?} white on accent_btn {:.2}",
                c(p.on_accent, p.accent_btn)
            );
            assert!(
                c(p.accent, p.panel) >= 3.0,
                "{skin:?} accent as graphic on panel"
            );
        }
    }

    #[test]
    fn l1_11_faint_is_decoration_only_in_blurred_skins() {
        // 钉住事实：暗 3.20 / 亮 3.80 低于 4.5 → faint 不得承载信息文字。
        let d = Palette::of(Skin::Dark);
        let l = Palette::of(Skin::Light);
        assert!(
            (c(d.faint, d.panel) - 3.2).abs() < 0.05,
            "{:.2}",
            c(d.faint, d.panel)
        );
        assert!(
            (c(l.faint, l.panel) - 3.8).abs() < 0.05,
            "{:.2}",
            c(l.faint, l.panel)
        );
        assert!(c(d.faint, d.panel) >= 3.0, "still fine for graphics");
    }

    #[test]
    fn l1_12_status_colors_meet_their_bar() {
        for skin in ALL {
            let p = Palette::of(skin);
            // 待决策会用作文字 → 4.5。
            assert!(
                c(p.waiting, p.panel) >= 4.5,
                "{skin:?} waiting {:.2}",
                c(p.waiting, p.panel)
            );
            // 运行点只作图形 → 3.0。
            assert!(
                c(p.running, p.panel) >= 3.0,
                "{skin:?} running {:.2}",
                c(p.running, p.panel)
            );
        }
        // 像素皮肤的运行绿不到文字门槛——这就是它只能当图形的原因。
        let px = Palette::of(Skin::Pixel);
        assert!((c(px.running, px.panel) - 4.43).abs() < 0.05);
        assert!(c(px.running, px.panel) < 4.5);
    }

    #[test]
    fn l1_13_chrome_extras_only_on_pixel() {
        for skin in ALL {
            let p = Palette::of(skin);
            let flat = skin == Skin::Pixel;
            assert_eq!(p.chrome == Chrome::Flat, flat);
            assert_eq!(p.frame.is_some(), flat);
            assert_eq!(p.shadow.is_some(), flat);
            assert_eq!(p.corner_radius(), if flat { 2.0 } else { 12.0 });
            assert_eq!(p.title_uses_monospace(), flat);
        }
    }

    #[test]
    fn l1_13b_dark_accent_is_not_usable_as_button_bg_but_accent_btn_is() {
        // 钉住事实与修法：暗色 accent 白字 4.23 不达标，accent_btn 5.70 达标。
        let d = Palette::of(Skin::Dark);
        assert!((c(d.on_accent, d.accent) - 4.23).abs() < 0.05);
        assert!(c(d.on_accent, d.accent) < 4.5);
        assert!((c(d.on_accent, d.accent_btn) - 5.70).abs() < 0.05);
    }

    #[test]
    fn l1_13c_txt_polarity_per_skin() {
        // 防复制粘贴串色：暗色正文必须是浅色，亮/像素正文必须是深色。
        let sum = |c: Rgb| c.0 + c.1 + c.2;
        assert!(sum(Palette::of(Skin::Dark).txt) > 2.0);
        assert!(sum(Palette::of(Skin::Light).txt) < 0.5);
        assert!(sum(Palette::of(Skin::Pixel).txt) < 0.5);
    }

    #[test]
    fn l1_14_pixel_palette_matches_theme_css_exactly() {
        let p = Palette::of(Skin::Pixel);
        assert_eq!(p.panel, Rgb::srgb(245.0, 242.0, 249.0));
        assert_eq!(p.txt, Rgb::srgb(37.0, 34.0, 56.0));
        assert_eq!(p.accent, Rgb::srgb(84.0, 66.0, 155.0));
        assert_eq!(p.frame, Some(Rgb::hex8(0x64, 0x5a, 0x76)));
        assert_eq!(p.shadow, Some(Rgb::hex8(0x82, 0x76, 0x8e)));
    }

    #[test]
    fn l1_5_skin_resolution() {
        use ThemePreference::*;
        assert_eq!(resolve_skin(PixelDesktop, false), Skin::Pixel);
        assert_eq!(resolve_skin(PixelDesktop, true), Skin::Pixel);
        assert_eq!(resolve_skin(Light, false), Skin::Light);
        assert_eq!(resolve_skin(Dark, true), Skin::Dark);
        assert_eq!(resolve_skin(System, true), Skin::Light);
        assert_eq!(resolve_skin(System, false), Skin::Dark);
        assert_eq!(system_skin(true), Skin::Light);
    }
}
