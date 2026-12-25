//! Outside-click dismissal: which global mouse presses should hide the panel.
//!
//! Rune's overlay has no macOS outside-press delivery at the pinned revision
//! (`deliver_outside_press` is compiled out there), so the helper installs its
//! own `NSEvent` global monitor (`rune_host::platform::macos::MouseMonitors`)
//! and hides the overlay on a press anywhere outside this process. A global
//! monitor only reports events addressed to other applications — presses on
//! the panel itself are local events and never reach it — so any press it
//! reports is outside the panel; no hit-testing against the panel is needed.
//!
//! The one exception is the menu bar: the tray icon the panel hangs from
//! belongs to the shell (another process), and its click already toggles the
//! panel over the socket. Dismissing from here as well would race that toggle
//! (the shell may see the panel hidden and send `open`, reopening it), so
//! presses in a display's menu-bar band are left to the tray toggle.
//!
//! Pure decision logic so the menu-bar exception is unit-testable without a
//! window server.

/// One display in AppKit screen coordinates (points, origin at the bottom
/// left of the primary display): `frame` is the whole display, `visible`
/// excludes the menu bar and the Dock.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ScreenRect {
    pub frame: (f64, f64, f64, f64),
    pub visible: (f64, f64, f64, f64),
}

/// Top strip treated as the menu bar when "automatically hide the menu bar"
/// makes the visible frame reach the display top (the menu-bar band itself is
/// then not reserved in `visible`).
const AUTOHIDDEN_MENU_BAR_POINTS: f64 = 40.0;

/// Whether a global mouse press at `point` (screen coordinates) should hide a
/// visible panel.
///
/// A press in any display's menu-bar band is left to the shell's tray toggle;
/// everything else — another app, the desktop, a Dock icon, the shell's main
/// window — dismisses the panel. No readable displays → dismiss.
pub fn dismisses(point: (f64, f64), screens: &[ScreenRect]) -> bool {
    !screens.iter().any(|screen| in_menu_bar(point, screen))
}

fn contains(rect: (f64, f64, f64, f64), (x, y): (f64, f64)) -> bool {
    x >= rect.0 && x <= rect.0 + rect.2 && y >= rect.1 && y <= rect.1 + rect.3
}

/// Bottom edge of the menu bar in `screen`: the top of its visible frame, or
/// a fixed top strip when the visible frame reaches the screen top.
fn menu_bar_bottom(screen: &ScreenRect) -> f64 {
    let frame_top = screen.frame.1 + screen.frame.3;
    let visible_top = screen.visible.1 + screen.visible.3;
    // The visible frame never legitimately extends past the display; clamp it.
    let visible_top = visible_top.min(frame_top);
    if visible_top >= frame_top {
        frame_top - AUTOHIDDEN_MENU_BAR_POINTS
    } else {
        visible_top
    }
}

fn in_menu_bar(point: (f64, f64), screen: &ScreenRect) -> bool {
    contains(screen.frame, point) && point.1 > menu_bar_bottom(screen)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The MacBook-shaped layout used below: 1440×900 display, a 25-point
    /// menu bar at the top and a Dock at the bottom.
    fn screen() -> ScreenRect {
        ScreenRect {
            frame: (0.0, 0.0, 1440.0, 900.0),
            visible: (0.0, 60.0, 1440.0, 815.0),
        }
    }

    #[test]
    fn press_in_menu_bar_is_left_to_the_tray_toggle() {
        assert!(!dismisses((700.0, 880.0), &[screen()]));
        // Just above the visible frame's top edge is still the menu bar.
        assert!(!dismisses((700.0, 876.0), &[screen()]));
    }

    #[test]
    fn press_below_the_menu_bar_dismisses() {
        assert!(dismisses((700.0, 870.0), &[screen()]), "content area");
        assert!(dismisses((700.0, 40.0), &[screen()]), "Dock");
        assert!(
            dismisses((700.0, 875.0), &[screen()]),
            "menu bar boundary is exclusive"
        );
    }

    #[test]
    fn press_on_another_display_checks_that_displays_menu_bar() {
        let second = ScreenRect {
            frame: (1440.0, 0.0, 1920.0, 1080.0),
            visible: (1440.0, 0.0, 1920.0, 1055.0),
        };
        let screens = [screen(), second];
        assert!(!dismisses((1500.0, 1070.0), &screens), "second menu bar");
        assert!(dismisses((1500.0, 1040.0), &screens), "second content area");
        assert!(
            dismisses((1500.0, 890.0), &screens),
            "second screen, vertical"
        );
        // The menu bar of one display does not exempt the other's content.
        assert!(
            dismisses((700.0, 1070.0), &screens),
            "off-screen above primary"
        );
    }

    #[test]
    fn autohidden_menu_bar_uses_a_top_strip() {
        let autohide = ScreenRect {
            frame: (0.0, 0.0, 1440.0, 900.0),
            visible: (0.0, 0.0, 1440.0, 900.0),
        };
        assert!(
            !dismisses((700.0, 890.0), &[autohide]),
            "revealed menu bar strip"
        );
        assert!(dismisses((700.0, 700.0), &[autohide]), "content area");
        assert!(
            dismisses((700.0, 5.0), &[autohide]),
            "Dock never looks like a menu bar"
        );
    }

    #[test]
    fn press_outside_every_display_dismisses_and_unreadable_screens_too() {
        assert!(dismisses((5000.0, 500.0), &[screen()]));
        assert!(
            dismisses((700.0, 880.0), &[]),
            "no screens: fail open to dismissal"
        );
    }

    #[test]
    fn visible_frame_extending_past_frame_is_clamped() {
        let broken = ScreenRect {
            frame: (0.0, 0.0, 1440.0, 900.0),
            visible: (0.0, 0.0, 1440.0, 950.0),
        };
        assert!(!dismisses((700.0, 890.0), &[broken]));
        assert!(dismisses((700.0, 800.0), &[broken]));
    }
}
