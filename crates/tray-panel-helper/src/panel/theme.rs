//! Skin kits for the panel: OpenCode's resolved tokens (dark / light) and
//! Ginno's paper-and-ink pixel palette, all through the same OKLab pipeline so
//! components stay accessible. Split out of `panel.rs` (2026-12 large-file
//! refactor) — behaviour unchanged.

use std::sync::OnceLock;

use rune::Color;
use rune_kit::{Kit, Radius};

use crate::protocol::Theme;

pub(super) fn srgb(r: u8, g: u8, b: u8) -> Color {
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

pub(super) fn kit(theme: Theme) -> &'static Kit {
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
