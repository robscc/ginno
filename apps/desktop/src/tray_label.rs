//! Menubar two-line label (2026-12-26 tray upgrade).
//!
//! Layout (22pt tall, 2x bitmap → 44px):
//!
//! ```text
//! ┌─────────────────────┐
//! │ 🦆  ▶2 ⚙1          │  line 1: running sessions + background tasks
//! │     🔥1.2k/s        │  line 2: total (input+output) token throughput
//! └─────────────────────┘
//! ```
//!
//! Tauri's `TrayIcon::set_title` is single-line (`button.setTitle(NSString)`),
//! so the two-line block is rendered as a bitmap icon instead: CoreText draws
//! the two lines (color emoji supported) into an RGBA CGBitmapContext and the
//! duck icon is scaled into the left slot. The result is handed to
//! `tray.set_icon(Image::new_owned(...))`; tray-icon caps the NSImage height
//! at 22pt, so a 44px-tall bitmap maps 1:1 onto Retina pixels.
//!
//! Formatting (`TrayMetrics::lines`) is pure and unit-tested on every
//! platform; rendering is macOS-only and returns `None` elsewhere (caller
//! falls back to the legacy single-line title).

/// Metrics rendered in the menubar label.
#[derive(Debug, Clone, Copy, PartialEq, Default)]
pub(crate) struct TrayMetrics {
    /// Distinct sessions currently running a turn (incl. side questions).
    pub sessions: i64,
    /// Running background tasks (bg_run registry, detached included).
    pub tasks: i64,
    /// Rolling total (input + output) throughput, tokens/second.
    pub tok_s: f64,
}

/// The two text lines of the label (without the duck icon).
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct TrayLines {
    pub top: String,
    pub bottom: String,
}

/// Rendered icon bitmap (straight RGBA, top-down rows).
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct RenderedIcon {
    pub rgba: Vec<u8>,
    pub width: u32,
    pub height: u32,
}

/// Counts cap at 99+ so the menubar item never grows unbounded.
pub(crate) fn count_text(n: i64) -> String {
    if n >= 100 {
        "99+".to_string()
    } else {
        n.max(0).to_string()
    }
}

/// Throughput text: 0 stays "0" (idle keeps zeros per product decision
/// 2026-12-26), <1000 integer, <10000 one decimal "k", larger "k" rounded.
pub(crate) fn rate_text(tok_s: f64) -> String {
    if !tok_s.is_finite() || tok_s <= 0.0 {
        return "0".to_string();
    }
    let r = tok_s.round();
    if r >= 10_000.0 {
        format!("{:.0}k", r / 1000.0)
    } else if r >= 1_000.0 {
        format!("{:.1}k", r / 1000.0)
    } else {
        format!("{:.0}", r)
    }
}

impl TrayMetrics {
    /// Line 1: `▶N ⚙N`; line 2: `🔥N/s`.
    pub(crate) fn lines(&self) -> TrayLines {
        TrayLines {
            top: format!("▶{} ⚙{}", count_text(self.sessions), count_text(self.tasks)),
            bottom: format!("🔥{}/s", rate_text(self.tok_s)),
        }
    }
}

/// Render the two-line label (macOS only; `None` elsewhere / on failure).
///
/// `duck` = (rgba, width, height) of the app icon (straight alpha, as
/// returned by `Image::rgba()`); `dark` = current menubar appearance.
/// Current menubar appearance (true = dark). Must be called on the main
/// thread (AppKit); returns false when unavailable.
#[cfg(target_os = "macos")]
pub(crate) fn is_dark_appearance() -> bool {
    use objc2::MainThreadMarker;
    use objc2_app_kit::NSApplication;

    let Some(mtm) = MainThreadMarker::new() else {
        return false;
    };
    let app = NSApplication::sharedApplication(mtm);
    // Dark appearances are NSAppearanceNameDarkAqua / VibrantDark / *DarkAqua.
    app.effectiveAppearance()
        .name()
        .to_string()
        .contains("Dark")
}

#[cfg(not(target_os = "macos"))]
pub(crate) fn is_dark_appearance() -> bool {
    false
}

#[cfg(target_os = "macos")]
pub(crate) fn render(
    metrics: &TrayMetrics,
    duck: Option<(&[u8], u32, u32)>,
    dark: bool,
) -> Option<RenderedIcon> {
    imp::render(metrics, duck, dark)
}

#[cfg(not(target_os = "macos"))]
pub(crate) fn render(
    _metrics: &TrayMetrics,
    _duck: Option<(&[u8], u32, u32)>,
    _dark: bool,
) -> Option<RenderedIcon> {
    None
}

#[cfg(target_os = "macos")]
mod imp {
    use super::*;
    use core::ffi::c_void;

    use objc2_core_foundation::{
        kCFTypeDictionaryKeyCallBacks, kCFTypeDictionaryValueCallBacks, CFAttributedString,
        CFDictionary, CFRetained, CFString, CGAffineTransform,
    };
    use objc2_core_graphics::{
        CGBitmapContextCreate, CGColor, CGColorSpace, CGContext, CGImageAlphaInfo,
        CGImageByteOrderInfo,
    };
    use objc2_core_text::{
        kCTFontAttributeName, kCTForegroundColorAttributeName, CTFont, CTFontUIFontType, CTLine,
    };

    const SCALE: usize = 2;
    const H_PT: f64 = 22.0;
    const PAD_L: f64 = 2.0;
    const DUCK_PT: f64 = 18.0;
    const GAP: f64 = 4.0;
    const PAD_R: f64 = 3.0;
    const FONT_PT: f64 = 9.0;

    type Line = (CFRetained<CTLine>, f64, f64, f64);

    fn make_line(
        text: &str,
        font: &CFRetained<CTFont>,
        color: &CFRetained<CGColor>,
    ) -> Option<Line> {
        let cf_text = CFString::from_str(text);
        let mut keys: [*const c_void; 2] = [
            unsafe { kCTFontAttributeName as *const CFString as *const c_void },
            unsafe { kCTForegroundColorAttributeName as *const CFString as *const c_void },
        ];
        let mut values: [*const c_void; 2] = [
            CFRetained::as_ptr(font).as_ptr() as *const c_void,
            CFRetained::as_ptr(color).as_ptr() as *const c_void,
        ];
        let dict = unsafe {
            CFDictionary::new(
                None,
                keys.as_mut_ptr(),
                values.as_mut_ptr(),
                2,
                &kCFTypeDictionaryKeyCallBacks,
                &kCFTypeDictionaryValueCallBacks,
            )
        }?;
        let attr = unsafe { CFAttributedString::new(None, Some(&cf_text), Some(&dict)) }?;
        let line = unsafe { CTLine::with_attributed_string(&attr) };
        let mut ascent = 0.0;
        let mut descent = 0.0;
        let mut leading = 0.0;
        let width = unsafe { line.typographic_bounds(&mut ascent, &mut descent, &mut leading) };
        Some((line, width, ascent, descent))
    }

    pub(super) fn render(
        metrics: &TrayMetrics,
        duck: Option<(&[u8], u32, u32)>,
        dark: bool,
    ) -> Option<RenderedIcon> {
        render_lines(&metrics.lines(), duck, dark)
    }

    pub(super) fn render_lines(
        lines: &TrayLines,
        duck: Option<(&[u8], u32, u32)>,
        dark: bool,
    ) -> Option<RenderedIcon> {
        // CGBitmapContext user units are PIXELS (not points): every geometry
        // constant below is scaled by SCALE so 22pt renders as 44px.
        let s = SCALE as f64;
        let font = unsafe {
            CTFont::new_ui_font_for_language(CTFontUIFontType::System, FONT_PT * s, None)
        }?;
        // Yellow text: bright yellow on the dark menubar, deeper amber on the
        // light one (plain yellow would be unreadable there).
        let (r, g, b) = if dark {
            (1.0, 0.84, 0.0)
        } else {
            (0.78, 0.52, 0.0)
        };
        let color = CGColor::new_generic_rgb(r, g, b, 1.0);

        let (l1, w1, a1, _d1) = make_line(&lines.top, &font, &color)?;
        let (l2, w2, _a2, d2) = make_line(&lines.bottom, &font, &color)?;
        let text_w = w1.max(w2);
        let width = (((PAD_L + DUCK_PT + GAP) * s) + text_w + PAD_R * s).ceil() as usize;
        let height = (H_PT * s).round() as usize;
        if width == 0 || height == 0 {
            return None;
        }

        let mut buf = vec![0u8; width * height * 4];
        let space = CGColorSpace::new_device_rgb()?;
        let bitmap_info =
            CGImageAlphaInfo::PremultipliedLast.0 | CGImageByteOrderInfo::Order32Big.0;
        let ctx = unsafe {
            CGBitmapContextCreate(
                buf.as_mut_ptr() as *mut c_void,
                width,
                height,
                8,
                width * 4,
                Some(&space),
                bitmap_info,
            )
        }?;

        // CoreGraphics user space is y-up (bitmap row 0 = top, i.e. row = h - y).
        let x_text = (PAD_L + DUCK_PT + GAP) * s;
        let top_pad = 0.6 * s;
        let bottom_pad = 1.4 * s;
        let y1 = H_PT * s - top_pad - a1;
        let y2 = bottom_pad + d2;

        CGContext::set_should_antialias(Some(&ctx), true);
        CGContext::set_allows_antialiasing(Some(&ctx), true);
        CGContext::set_should_smooth_fonts(Some(&ctx), false);
        CGContext::set_text_matrix(
            Some(&ctx),
            CGAffineTransform {
                a: 1.0,
                b: 0.0,
                c: 0.0,
                d: 1.0,
                tx: 0.0,
                ty: 0.0,
            },
        );
        CGContext::set_text_position(Some(&ctx), x_text, y2);
        unsafe { l2.draw(&ctx) };
        CGContext::set_text_position(Some(&ctx), x_text, y1);
        unsafe { l1.draw(&ctx) };
        CGContext::flush(Some(&ctx));

        // Duck icon in the left slot (premultiplied into the same buffer).
        // CGBitmapContext memory is top-down: memory row 0 is CG y = height-1
        // (the top of the image). Duck pixels are top-down too, so their top
        // row lands in the lowest memory row of the slot — row = y_lo + dy.
        if let Some((src, sw, sh)) = duck {
            let dst_px = (DUCK_PT * SCALE as f64).round() as u32;
            let scaled = scale_rgba_premul(src, sw, sh, dst_px, dst_px);
            let x0 = (PAD_L * SCALE as f64).round() as usize;
            let y_lo_px = (((H_PT - DUCK_PT) / 2.0) * SCALE as f64).round() as usize;
            for dy in 0..dst_px as usize {
                let row = y_lo_px + dy;
                if row >= height {
                    continue;
                }
                for dx in 0..dst_px as usize {
                    let col = x0 + dx;
                    if col >= width {
                        continue;
                    }
                    let si = (dy * dst_px as usize + dx) * 4;
                    let di = (row * width + col) * 4;
                    buf[di..di + 4].copy_from_slice(&scaled[si..si + 4]);
                }
            }
        }

        // Bitmap context stores premultiplied RGBA; Tauri's Image (PNG) wants
        // straight alpha.
        for px in buf.chunks_exact_mut(4) {
            let a = px[3];
            if a > 0 && a < 255 {
                px[0] = ((px[0] as u32 * 255) / a as u32).min(255) as u8;
                px[1] = ((px[1] as u32 * 255) / a as u32).min(255) as u8;
                px[2] = ((px[2] as u32 * 255) / a as u32).min(255) as u8;
            }
        }
        Some(RenderedIcon {
            rgba: buf,
            width: width as u32,
            height: height as u32,
        })
    }

    /// Bilinear scale with premultiplied alpha (transparent edges stay clean).
    fn scale_rgba_premul(src: &[u8], sw: u32, sh: u32, dw: u32, dh: u32) -> Vec<u8> {
        let mut out = vec![0u8; (dw * dh * 4) as usize];
        if sw == 0 || sh == 0 || dw == 0 || dh == 0 {
            return out;
        }
        let sample = |x: u32, y: u32| -> [f64; 4] {
            let i = ((y.min(sh - 1) * sw + x.min(sw - 1)) * 4) as usize;
            let a = src[i + 3] as f64 / 255.0;
            [
                src[i] as f64 * a,
                src[i + 1] as f64 * a,
                src[i + 2] as f64 * a,
                src[i + 3] as f64,
            ]
        };
        for dy in 0..dh {
            for dx in 0..dw {
                let fx = (dx as f64 + 0.5) * sw as f64 / dw as f64 - 0.5;
                let fy = (dy as f64 + 0.5) * sh as f64 / dh as f64 - 0.5;
                let x0 = fx.floor().max(0.0) as u32;
                let y0 = fy.floor().max(0.0) as u32;
                let x1 = (x0 + 1).min(sw - 1);
                let y1 = (y0 + 1).min(sh - 1);
                let tx = (fx - fx.floor()).clamp(0.0, 1.0);
                let ty = (fy - fy.floor()).clamp(0.0, 1.0);
                let p00 = sample(x0, y0);
                let p10 = sample(x1, y0);
                let p01 = sample(x0, y1);
                let p11 = sample(x1, y1);
                let mut px = [0u8; 4];
                for c in 0..4 {
                    let top = p00[c] * (1.0 - tx) + p10[c] * tx;
                    let bot = p01[c] * (1.0 - tx) + p11[c] * tx;
                    let v = top * (1.0 - ty) + bot * ty;
                    px[c] = v.round().clamp(0.0, 255.0) as u8;
                }
                let i = ((dy * dw + dx) * 4) as usize;
                out[i..i + 4].copy_from_slice(&px);
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn count_and_rate_formatting() {
        assert_eq!(count_text(0), "0");
        assert_eq!(count_text(7), "7");
        assert_eq!(count_text(99), "99");
        assert_eq!(count_text(100), "99+");
        assert_eq!(count_text(1234), "99+");
        assert_eq!(count_text(-3), "0");
        assert_eq!(rate_text(0.0), "0");
        assert_eq!(rate_text(f64::NAN), "0");
        assert_eq!(rate_text(42.4), "42");
        assert_eq!(rate_text(999.5), "1.0k");
        assert_eq!(rate_text(1234.0), "1.2k");
        assert_eq!(rate_text(47_000.0), "47k");
    }

    #[test]
    fn lines_keep_zero_idle_and_show_both_metrics() {
        let idle = TrayMetrics::default().lines();
        assert_eq!(idle.top, "▶0 ⚙0");
        assert_eq!(idle.bottom, "🔥0/s");
        let busy = TrayMetrics {
            sessions: 2,
            tasks: 1,
            tok_s: 1234.0,
        }
        .lines();
        assert_eq!(busy.top, "▶2 ⚙1");
        assert_eq!(busy.bottom, "🔥1.2k/s");
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn renders_two_line_bitmap_with_expected_height() {
        let m = TrayMetrics {
            sessions: 2,
            tasks: 1,
            tok_s: 1234.0,
        };
        let img = render(&m, None, true).expect("render");
        assert_eq!(img.height, 44);
        assert!(img.width >= 60 && img.width <= 200, "width {}", img.width);
        assert_eq!(img.rgba.len(), (img.width * img.height * 4) as usize);
        // Top half (line 1) and bottom half (line 2) both carry opaque pixels.
        let half = (img.height / 2) as usize;
        let row_has_ink = |row: usize| {
            (0..img.width as usize).any(|x| img.rgba[(row * img.width as usize + x) * 4 + 3] > 40)
        };
        assert!((0..half).any(row_has_ink), "top line empty");
        assert!(
            (half..img.height as usize).any(row_has_ink),
            "bottom line empty"
        );
        // Emoji 🔥 in line 2 (bottom half) is drawn in color (red/orange, low
        // green) rather than the yellow text color — proves the CoreText
        // color-emoji fallback works.
        let mut warm = 0usize;
        for row in half..img.height as usize {
            for x in 0..img.width as usize {
                let i = (row * img.width as usize + x) * 4;
                if img.rgba[i] > 180
                    && img.rgba[i + 1] < 140
                    && img.rgba[i + 2] < 90
                    && img.rgba[i + 3] > 100
                {
                    warm += 1;
                }
            }
        }
        assert!(warm > 10, "no color emoji pixels in bottom line ({warm})");
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn renders_duck_in_left_slot() {
        // 36x36 solid blue duck; must land in the left slot (x 4..40 px),
        // leaving the text column (x >= 48) free of duck pixels.
        let duck = vec![
            0u8, 0, 255, 255, // rgba repeated below
        ]
        .repeat(36 * 36);
        let img = render(&TrayMetrics::default(), Some((&duck, 36, 36)), true).unwrap();
        let w = img.width as usize;
        let px = |x: usize, y: usize| {
            let i = (y * w + x) * 4;
            (
                img.rgba[i],
                img.rgba[i + 1],
                img.rgba[i + 2],
                img.rgba[i + 3],
            )
        };
        // Center of the duck slot (logical 2..20pt → px 4..40, y 4..40).
        assert_eq!(px(20, 20), (0, 0, 255, 255));
        // Left/top padding stays transparent.
        assert_eq!(px(0, 20).3, 0);
        assert_eq!(px(20, 0).3, 0);
        // Duck slot bottom edge at px 40, then gap before text (x >= 48).
        assert_eq!(px(20, 40).3, 0);
        // Text column has visible ink somewhere in the top half.
        let ink = (0..(img.height as usize / 2)).any(|y| (48..w).any(|x| px(x, y).3 > 40));
        assert!(ink, "no text ink right of the duck slot");
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn duck_keeps_top_down_orientation() {
        // 36x36 duck: top half red, bottom half green. The rendered slot must
        // stay top-down (red above green) — the icon must not be flipped.
        let mut duck = Vec::with_capacity(36 * 36 * 4);
        for y in 0..36 {
            let (r, g) = if y < 18 { (255u8, 0u8) } else { (0u8, 255u8) };
            for _ in 0..36 {
                duck.extend_from_slice(&[r, g, 0, 255]);
            }
        }
        let img = render(&TrayMetrics::default(), Some((&duck, 36, 36)), true).unwrap();
        let w = img.width as usize;
        let px = |x: usize, y: usize| {
            let i = (y * w + x) * 4;
            (img.rgba[i], img.rgba[i + 1], img.rgba[i + 2])
        };
        // Slot spans px rows 4..40 (18pt @2x centered in 44px): top rows red,
        // bottom rows green.
        let top = px(20, 10);
        let bottom = px(20, 34);
        assert!(top.0 > 200 && top.1 < 60, "duck top not red: {:?}", top);
        assert!(
            bottom.1 > 200 && bottom.0 < 60,
            "duck bottom not green: {:?}",
            bottom
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn dark_and_light_render_different_text_colors() {
        let m = TrayMetrics::default();
        let dark = render(&m, None, true).expect("dark");
        let light = render(&m, None, false).expect("light");
        assert_eq!((dark.width, dark.height), (light.width, light.height));
        assert_ne!(dark.rgba, light.rgba);
    }
}
