//! tray_panel — 菜单栏左键富面板（方案 C）。设计文档：
//! `docs` 之外的 Raw 方案「2026-12-19-菜单栏富面板-objc2-AppKit-技术方案与测试方案」。
//!
//! P0 范围（本提交）：非激活 NSPanel 的显示 / 定位 / 外点关闭 + 三套皮肤 +
//! 一张真数据 KPI 卡。页签、运行列表、图表在后续阶段。
//!
//! 分层纪律：AppKit 调用只在 `panel.rs`；其余模块是纯 Rust，可单测。
//! `geom` 的坐标口径由 P0 探针实证（probe 日志，2026-12-19）：
//! - `TrayIcon::rect()`（tray-icon 0.25）= 物理像素、左上角原点，
//!   y 由「主屏像素高 − AppKit y」翻转到；
//! - AppKit 全局坐标 = 逻辑点、左下角原点、原点在主屏左下角；
//! - NSPopover 会在无点击的情况下把应用切到激活态 → 弃用，改 NSPanel。

/// 面板数据层（`/api/usage/overview` DTO + 拉取）：Rune helper 路径（`rune_panel`）
/// 复用同一份，保证两条路径的卡片口径一致。
#[cfg(target_os = "macos")]
pub(crate) mod data;
#[cfg(target_os = "macos")]
mod fmt;
#[cfg(target_os = "macos")]
mod geom;
#[cfg(target_os = "macos")]
mod palette;
#[cfg(target_os = "macos")]
mod panel;
#[cfg(target_os = "macos")]
mod state;

/// 主题偏好（与前端 `THEME_OPTIONS` 一一对应）。前端把偏好 **和** 解析后的
/// 明暗一起上报：像素皮肤恒为浅色底，但偏好必须原样到达，否则会被压成浅色。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ThemePreference {
    System,
    Light,
    Dark,
    PixelDesktop,
}

impl ThemePreference {
    pub(crate) fn parse(s: &str) -> Option<Self> {
        Some(match s {
            "system" => Self::System,
            "light" => Self::Light,
            "dark" => Self::Dark,
            "pixel-desktop" => Self::PixelDesktop,
            _ => return None,
        })
    }
}

#[cfg(target_os = "macos")]
pub(crate) use panel::{set_theme, toggle};
