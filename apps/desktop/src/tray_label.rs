//! Menubar two-line label (2026-12-26 tray upgrade).
//!
//! Layout (22pt tall, 2x bitmap → 44px):
//!
//! ```text
//! ┌─────────────────────┐
//! │ 🦆  🏃‍♀️2 ✨1        │  line 1: running sessions + background tasks
//! │     🔥1.2k/s        │  line 2: total (input+output) token throughput
//! └─────────────────────┘
//! ```
//!
//! 2026-12-27 二次调整（对齐 iStat Menus 菜单栏观感 + 数字再大一点）：
//! 数字/符号用 SF Pro「等宽数字」`monospacedDigitSystemFont` Semibold 12.5pt
//! （字宽对齐、笔画干净）；`/s` 单位用小号后缀字体 7.5pt（大号斜杠的上下伸出
//! 会顶破 22pt 两行高度）；emoji 收到 7pt。三套字体按字符分 run 共享基线。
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

/// 一行内字符的字体档位：数字/符号用大号数字字体；`/s` 单位用小号后缀字体
/// （大号 `/` 的上下伸出会顶破 22pt 两行高度）；emoji 及变体选择符 / ZWJ 用
/// emoji 字体。纯函数便于单测。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum FontRun {
    Number,
    Unit,
    Emoji,
}

pub(crate) fn font_run(ch: char) -> FontRun {
    if !ch.is_ascii() {
        FontRun::Emoji
    } else if ch == '/' || ch == 's' {
        FontRun::Unit
    } else {
        FontRun::Number
    }
}

impl TrayMetrics {
    /// Line 1: `🏃‍♀️N ✨N`; line 2: `🔥N/s`.
    pub(crate) fn lines(&self) -> TrayLines {
        TrayLines {
            top: format!(
                "🏃‍♀️{} ✨{}",
                count_text(self.sessions),
                count_text(self.tasks)
            ),
            bottom: format!("🔥{}/s", rate_text(self.tok_s)),
        }
    }
}

/// Render the two-line label (macOS only; `None` elsewhere / on failure).
///
/// `duck` = (rgba, width, height) of the app icon (straight alpha, as
/// returned by `Image::rgba()`); `dark` adjusts only the glyph edge.
/// App appearance hint for the edge (true = dark). Must be called on the main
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

    use objc2_app_kit::NSFont;
    use objc2_core_foundation::{
        kCFTypeDictionaryKeyCallBacks, kCFTypeDictionaryValueCallBacks, CFAttributedString,
        CFDictionary, CFMutableAttributedString, CFRange, CFRetained, CFString, CGAffineTransform,
    };
    use objc2_core_graphics::{
        CGBitmapContextCreate, CGColor, CGColorSpace, CGContext, CGImageAlphaInfo,
        CGImageByteOrderInfo,
    };
    use objc2_core_text::{kCTFontAttributeName, kCTForegroundColorAttributeName, CTFont, CTLine};

    const SCALE: usize = 2;
    const H_PT: f64 = 22.0;
    const PAD_L: f64 = 2.0;
    const DUCK_PT: f64 = 18.0;
    const GAP: f64 = 4.0;
    const PAD_R: f64 = 2.0;
    // 文本（数字/符号/空格）用 SF Pro 等宽数字 `monospacedDigitSystemFont` +
    // Semibold（0.3，略轻于 Bold 的厚重感，接近 iStat Menus 的清晰度）12.5pt；
    // `/s` 单位用小号后缀字体 7.5pt（大号 `/` 的上下伸出会把两行顶在一起）；
    // emoji 收到 7pt 与数字高度视觉平衡。菜单栏固定 22pt（44px@2x）：两行墨迹
    // 恰好各 21px + 2px 行间留白；13pt 起两行会贴在一起，12.5pt 为当前上限。
    const TEXT_PT: f64 = 12.5;
    const EMOJI_PT: f64 = 7.0;
    const UNIT_PT: f64 = 7.5;
    // 字重：Semibold（0.3）接近 iStat 的清晰度但不似 Bold 那么厚；调轻可用
    // NSFontWeightMedium（0.23）。
    const TEXT_WEIGHT: f64 = 0.3;
    const LINE_GAP_PT: f64 = 1.0;

    /// 一行字在真实位图上的墨迹框（位图像素，相对绘制原点与基线行）。
    #[derive(Clone, Copy)]
    struct InkBox {
        /// 最左着墨列相对绘制原点的偏移。
        left: i32,
        /// 着墨列数。
        width: i32,
        /// 最上着墨行相对基线行（负数：基线之上）。
        top: i32,
        /// 最下着墨行相对基线行。
        bottom: i32,
    }

    const INK_ALPHA: u8 = 16;
    const PROBE_W: usize = 320;
    const PROBE_H: usize = 64;
    const PROBE_X: i32 = 8;
    const PROBE_BASE_ROW: i32 = 48;

    fn attr_dict(font: &CTFont, color: &CFRetained<CGColor>) -> Option<CFRetained<CFDictionary>> {
        let mut keys: [*const c_void; 2] = [
            unsafe { kCTFontAttributeName as *const CFString as *const c_void },
            unsafe { kCTForegroundColorAttributeName as *const CFString as *const c_void },
        ];
        let mut values: [*const c_void; 2] = [
            (font as *const CTFont) as *const c_void,
            CFRetained::as_ptr(color).as_ptr() as *const c_void,
        ];
        unsafe {
            CFDictionary::new(
                None,
                keys.as_mut_ptr(),
                values.as_mut_ptr(),
                2,
                &kCFTypeDictionaryKeyCallBacks,
                &kCFTypeDictionaryValueCallBacks,
            )
        }
    }

    /// 建一行 CTLine：按 [`font_run`] 分档（数字/符号 → 大号数字字体；`/s`
    /// 单位 → 小号后缀字体；emoji → emoji 字体），各自成为连续 run 写入
    /// attributes。三套字体共享基线。
    fn make_line(
        text: &str,
        text_font: &CTFont,
        unit_font: &CTFont,
        emoji_font: &CTFont,
        color: &CFRetained<CGColor>,
    ) -> Option<CFRetained<CTLine>> {
        let cf_text = CFString::from_str(text);
        let mutable = CFMutableAttributedString::new(None, 0)?;
        unsafe {
            CFMutableAttributedString::replace_string(
                Some(&mutable),
                CFRange {
                    location: 0,
                    length: 0,
                },
                Some(&cf_text),
            );
        }
        let text_dict = attr_dict(text_font, color)?;
        let unit_dict = attr_dict(unit_font, color)?;
        let emoji_dict = attr_dict(emoji_font, color)?;
        let dict_for = |run: FontRun| match run {
            FontRun::Number => &text_dict,
            FontRun::Unit => &unit_dict,
            FontRun::Emoji => &emoji_dict,
        };
        let mut loc: isize = 0;
        let mut run_start: isize = 0;
        let mut run_kind = FontRun::Number;
        for (idx, ch) in text.chars().enumerate() {
            let kind = font_run(ch);
            if idx == 0 {
                run_kind = kind;
            } else if kind != run_kind {
                unsafe {
                    CFMutableAttributedString::set_attributes(
                        Some(&mutable),
                        CFRange {
                            location: run_start,
                            length: loc - run_start,
                        },
                        Some(dict_for(run_kind)),
                        false,
                    );
                }
                run_start = loc;
                run_kind = kind;
            }
            loc += ch.len_utf16() as isize;
        }
        if loc > run_start {
            unsafe {
                CFMutableAttributedString::set_attributes(
                    Some(&mutable),
                    CFRange {
                        location: run_start,
                        length: loc - run_start,
                    },
                    Some(dict_for(run_kind)),
                    false,
                );
            }
        }
        // CFMutableAttributedString is toll-free bridged to CFAttributedString.
        let attr: CFRetained<CFAttributedString> = unsafe { CFRetained::cast_unchecked(mutable) };
        Some(unsafe { CTLine::with_attributed_string(&attr) })
    }

    fn set_text_mode(ctx: &CGContext) {
        CGContext::set_should_antialias(Some(ctx), true);
        CGContext::set_allows_antialiasing(Some(ctx), true);
        CGContext::set_should_smooth_fonts(Some(ctx), false);
        CGContext::set_text_matrix(
            Some(ctx),
            CGAffineTransform {
                a: 1.0,
                b: 0.0,
                c: 0.0,
                d: 1.0,
                tx: 0.0,
                ty: 0.0,
            },
        );
    }

    /// 真的在临时位图上画一遍这一行，量出着墨像素的范围。
    ///
    /// CoreText 的 typographic / glyph-path bounds 对彩色 emoji 不准（emoji 的
    /// 侧边距与高度和普通字形完全不同，🏃‍♀️ 还是 ZWJ 序列），只有 rasterize 出来的
    /// 像素框才能让两行左边缘与上下留白真正对齐。
    fn measure_line(
        line: &CFRetained<CTLine>,
        space: &CFRetained<CGColorSpace>,
        bitmap_info: u32,
    ) -> Option<InkBox> {
        let mut buf = vec![0u8; PROBE_W * PROBE_H * 4];
        let ctx = unsafe {
            CGBitmapContextCreate(
                buf.as_mut_ptr() as *mut c_void,
                PROBE_W,
                PROBE_H,
                8,
                PROBE_W * 4,
                Some(space),
                bitmap_info,
            )
        }?;
        set_text_mode(&ctx);
        CGContext::set_text_position(
            Some(&ctx),
            PROBE_X as f64,
            (PROBE_H as i32 - PROBE_BASE_ROW) as f64,
        );
        unsafe { line.draw(&ctx) };
        CGContext::flush(Some(&ctx));
        let (mut xmin, mut xmax) = (i32::MAX, i32::MIN);
        let (mut ymin, mut ymax) = (i32::MAX, i32::MIN);
        for y in 0..PROBE_H {
            for x in 0..PROBE_W {
                if buf[(y * PROBE_W + x) * 4 + 3] > INK_ALPHA {
                    xmin = xmin.min(x as i32);
                    xmax = xmax.max(x as i32);
                    ymin = ymin.min(y as i32);
                    ymax = ymax.max(y as i32);
                }
            }
        }
        if xmin == i32::MAX {
            return None;
        }
        Some(InkBox {
            left: xmin - PROBE_X,
            width: xmax - xmin + 1,
            top: ymin - PROBE_BASE_ROW,
            bottom: ymax - PROBE_BASE_ROW,
        })
    }

    /// 一行排版的 advance 宽度（含字形间距，等宽数字下不随数字形状变化）。
    fn line_advance(line: &CFRetained<CTLine>) -> i32 {
        let (mut ascent, mut descent, mut leading) = (0.0, 0.0, 0.0);
        let width = unsafe { line.typographic_bounds(&mut ascent, &mut descent, &mut leading) };
        width.round() as i32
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
        // SF Pro with tabular (monospaced) digits at a tuned weight — iStat
        // Menus-like menubar typography. NSFont is toll-free bridged to CTFont.
        let text_ns = NSFont::monospacedDigitSystemFontOfSize_weight(TEXT_PT * s, TEXT_WEIGHT);
        let text_font: &CTFont = text_ns.as_ref();
        let unit_ns = NSFont::systemFontOfSize_weight(UNIT_PT * s, TEXT_WEIGHT);
        let unit_font: &CTFont = unit_ns.as_ref();
        let emoji_ns = NSFont::systemFontOfSize_weight(EMOJI_PT * s, 0.0);
        let emoji_font: &CTFont = emoji_ns.as_ref();
        // The app appearance can differ from the wallpaper under the menu bar.
        // Keep the foreground white and vary only the contrast of the keyline.
        let color = CGColor::new_generic_rgb(1.0, 1.0, 1.0, 1.0);

        let space = CGColorSpace::new_device_rgb()?;
        let bitmap_info =
            CGImageAlphaInfo::PremultipliedLast.0 | CGImageByteOrderInfo::Order32Big.0;

        let l1 = make_line(&lines.top, text_font, unit_font, emoji_font, &color)?;
        let l2 = make_line(&lines.bottom, text_font, unit_font, emoji_font, &color)?;
        let ink1 = measure_line(&l1, &space, bitmap_info)?;
        let ink2 = measure_line(&l2, &space, bitmap_info)?;
        // 宽度跟着实际文案走（自适应）：空闲态只有一两位数字时不留大片空白，
        // 数字变多再长出来。列宽用 advance 而不是墨迹宽度（等宽数字下墨迹宽度
        // 随 0/1/2 形状抖动），并保证不裁掉墨迹（emoji 可能略超出 advance）。
        let col_x = (PAD_L + DUCK_PT + GAP) * s; // 48px: duck slot + one gap
        let col_x = col_x.round() as i32;
        let col1 = line_advance(&l1).max(ink1.left + ink1.width) - ink1.left;
        let col2 = line_advance(&l2).max(ink2.left + ink2.width) - ink2.left;
        let text_w = col1.max(col2);
        let width = (col_x + text_w + (PAD_R * s).round() as i32).max(1) as usize;
        let height = (H_PT * s).round() as usize;
        if width == 0 || height == 0 {
            return None;
        }

        let mut buf = vec![0u8; width * height * 4];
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

        // 对齐：两行墨迹左边缘都落在 col_x；两行整块在 22pt 内垂直居中
        // （上下留白相等），行间固定 LINE_GAP_PT。基准用栅格墨迹框（emoji
        // 与普通字形共用同一套量法），基线取整像素避免亚像素发虚。
        // CoreGraphics user space is y-up (bitmap row 0 = top, row = h - y).
        let gap = (LINE_GAP_PT * s).round() as i32;
        let h1 = ink1.bottom - ink1.top + 1;
        let h2 = ink2.bottom - ink2.top + 1;
        let margin = ((height as i32 - (h1 + gap + h2)) / 2).max(0);
        let base1_row = margin - ink1.top;
        let base2_row = height as i32 - 1 - margin - ink2.bottom;
        let y1 = (height as i32 - base1_row) as f64;
        let y2 = (height as i32 - base2_row) as f64;
        let x1 = (col_x - ink1.left) as f64;
        let x2 = (col_x - ink2.left) as f64;

        set_text_mode(&ctx);
        CGContext::set_text_position(Some(&ctx), x2, y2);
        unsafe { l2.draw(&ctx) };
        CGContext::set_text_position(Some(&ctx), x1, y1);
        unsafe { l1.draw(&ctx) };
        CGContext::flush(Some(&ctx));

        // A one-device-pixel dark edge behind the white glyphs. Work in
        // premultiplied alpha before adding the full-color duck. Keep the gap
        // between rows transparent so the two tight lines remain separate.
        let alpha: Vec<u8> = buf.chunks_exact(4).map(|p| p[3]).collect();
        let strength = if dark { 100u32 } else { 190 };
        for (y, row) in buf.chunks_exact_mut(width * 4).enumerate() {
            if alpha[y * width..(y + 1) * width].iter().all(|&a| a == 0) {
                continue;
            }
            for (x, pixel) in row.chunks_exact_mut(4).enumerate().skip(1).take(width - 2) {
                let i = y * width + x;
                let mut adjacent = alpha[i - 1].max(alpha[i + 1]);
                if y > 0 {
                    adjacent = adjacent.max(alpha[i - width]);
                }
                if y + 1 < height {
                    adjacent = adjacent.max(alpha[i + width]);
                }
                let behind = u32::from(adjacent) * strength * u32::from(255 - pixel[3]);
                pixel[3] += (behind / (255 * 255)) as u8;
            }
        }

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
    fn text_symbols_use_text_font_and_emoji_use_emoji_font() {
        for ch in ['0', '9', '+', '.', 'k', ' '] {
            assert_eq!(font_run(ch), FontRun::Number, "{ch}");
        }
        for ch in ['/', 's'] {
            assert_eq!(font_run(ch), FontRun::Unit, "{ch}");
        }
        for ch in ['🏃', '✨', '🔥', '\u{fe0f}', '\u{200d}'] {
            assert_eq!(font_run(ch), FontRun::Emoji, "{ch}");
        }
    }

    #[test]
    fn lines_keep_zero_idle_and_show_both_metrics() {
        let idle = TrayMetrics::default().lines();
        assert_eq!(idle.top, "🏃‍♀️0 ✨0");
        assert_eq!(idle.bottom, "🔥0/s");
        let busy = TrayMetrics {
            sessions: 2,
            tasks: 1,
            tok_s: 1234.0,
        }
        .lines();
        assert_eq!(busy.top, "🏃‍♀️2 ✨1");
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
        // green) rather than the white text color — proves the CoreText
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
    fn ink_rows(img: &RenderedIcon) -> Vec<(usize, usize, usize, usize)> {
        // Rows carrying ink, grouped into bands: each band is
        // (top, bottom, leftmost_ink_col, rightmost_ink_col).
        let w = img.width as usize;
        let mut bands: Vec<(usize, usize, usize, usize)> = Vec::new();
        for y in 0..img.height as usize {
            let mut left = usize::MAX;
            let mut right = 0usize;
            for x in 0..w {
                if img.rgba[(y * w + x) * 4 + 3] > 40 {
                    left = left.min(x);
                    right = right.max(x);
                }
            }
            if left == usize::MAX {
                continue;
            }
            match bands.last_mut() {
                Some(last) if last.1 + 1 == y => {
                    last.1 = y;
                    last.2 = last.2.min(left);
                    last.3 = last.3.max(right);
                }
                _ => bands.push((y, y, left, right)),
            }
        }
        bands
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn two_lines_share_ink_left_edge_and_center_vertically() {
        let img = render(
            &TrayMetrics {
                sessions: 3,
                tasks: 0,
                tok_s: 1200.0,
            },
            None,
            true,
        )
        .unwrap();
        let bands = ink_rows(&img);
        assert_eq!(bands.len(), 2, "expected two text bands: {bands:?}");
        let (top_top, top_bottom, top_left, _) = bands[0];
        let (bottom_top, bottom_bottom, bottom_left, _) = bands[1];
        assert!(
            (top_left as i32 - bottom_left as i32).abs() <= 1,
            "left edges differ: top {top_left} bottom {bottom_left}"
        );
        let top_margin = top_top;
        let bottom_margin = img.height as usize - 1 - bottom_bottom;
        assert!(
            (top_margin as i32 - bottom_margin as i32).abs() <= 1,
            "margins differ: top {top_margin} bottom {bottom_margin}"
        );
        assert!(
            bottom_top > top_bottom,
            "lines touch: top ends {top_bottom}, bottom starts {bottom_top}"
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn width_follows_actual_caption() {
        let idle = render(&TrayMetrics::default(), None, true).unwrap();
        let mid = render(
            &TrayMetrics {
                sessions: 2,
                tasks: 1,
                tok_s: 42.0,
            },
            None,
            true,
        )
        .unwrap();
        let busy = render(
            &TrayMetrics {
                sessions: 99,
                tasks: 99,
                tok_s: 500_000.0,
            },
            None,
            true,
        )
        .unwrap();
        assert!(
            idle.width <= mid.width,
            "idle {} mid {}",
            idle.width,
            mid.width
        );
        assert!(
            mid.width < busy.width,
            "mid {} busy {}",
            mid.width,
            busy.width
        );
        // 自适应宽度下，空闲态不应比 duck 槽 + 两三个字宽太多（旧固定宽度更宽）。
        assert!(
            idle.width <= 135,
            "idle width {} still too wide",
            idle.width
        );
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
    fn both_appearances_keep_white_text_and_a_contrasting_edge() {
        let m = TrayMetrics {
            sessions: 2,
            tasks: 1,
            tok_s: 13000.0,
        };
        for dark in [true, false] {
            let img = render(&m, None, dark).expect("render");
            for line in img.rgba.chunks_exact(img.width as usize * 4 * 22) {
                let white = line
                    .chunks_exact(4)
                    .filter(|p| p[..3] == [255; 3] && p[3] == 255)
                    .count();
                assert!(white > 30, "white caption missing: {white}");
                assert!(line.chunks_exact(4).any(|p| p[..3] == [0; 3] && p[3] >= 80));
            }
        }
    }
}
