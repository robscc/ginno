//! Ginno tray panel helper prototype.
//!
//! A Rune-rendered dark panel (title + run status, tabs, a Token card, and three
//! buttons) driven by a minimal line protocol (`open` / `close` / `theme` /
//! `data`). The panel lives in a native non-activating overlay; the host feeds
//! it over stdin or a local Unix socket. Nothing here talks to the Ginno shell
//! yet — see `protocol.rs` for the wire format.

#![forbid(unsafe_code)]

pub mod panel;
pub mod protocol;
