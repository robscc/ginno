//! Ginno tray panel helper — the Rune-rendered macOS menu-bar panel.
//!
//! The panel lives in a native non-activating overlay owned by this process;
//! the Ginno desktop shell drives it over a Unix socket with a line protocol
//! (`open` / `close` / `theme` / `lang` / `data`, see `protocol.rs`) and reads
//! button presses back from stderr (`helper: action …`). The shell never links
//! Rune and never draws the panel itself.

#![forbid(unsafe_code)]

pub mod outside;
pub mod panel;
pub mod protocol;
