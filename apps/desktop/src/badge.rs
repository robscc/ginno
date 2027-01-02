//! Dock badge: needs = unread sessions + unseen schedule runs + team
//! blocked/done (agent-team-design.md §5.3.1 — working stays on the team row
//! inside the app, never the Dock). Polls `GET /api/badge` on the sidecar
//! every 1–2s over plain TCP (loopback, no TLS → no HTTP dependency) and
//! mirrors the `needs` count onto the macOS Dock badge. Sidecar down → badge
//! cleared (nothing needs you).
//!
//! The same poll also feeds the menu-bar tray a `running` indicator
//! (menubar `🏃‍♀️N` / `✨N` / `🔥N/s` while running, zeros kept) —
//! the one place "working" is allowed to surface outside the app window.
//! Layering: Dock badge = needs (wants you), tray title = running (is busy).
//!
//! And the pinned-sessions quick-nav: the poll carries `pinned_sessions`
//! (id+title, ≤8) and rebuilds the tray menu whenever that list changes
//! (tray::rebuild_menu). Body parsing goes through serde_json (already a
//! desktop dependency) — the old `"key":N` string scrape was fine for two
//! ints, not for an array.

use std::io::{Read, Write};
use std::net::TcpStream;
use std::time::Duration;

use tauri::Manager;

use crate::sidecar::{sidecar_listening, sidecar_port};

const POLL_ACTIVE_S: u64 = 1;
const POLL_IDLE_S: u64 = 2;

/// One sidebar-pinned session, as carried by /api/badge.
#[derive(Debug, Clone, PartialEq, serde::Deserialize)]
pub(crate) struct PinnedSession {
    pub id: String,
    #[serde(default)]
    pub title: String,
}

/// What the poll extracts from /api/badge.
#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct BadgeInfo {
    pub needs: i64,
    pub running: i64,
    /// Distinct sessions running a turn (menubar 🏃‍♀️N).
    pub sessions: i64,
    /// Running background tasks (menubar ✨N; detached included).
    pub tasks: i64,
    /// Rolling total (input + output) throughput, tokens/s (menubar 🔥N/s).
    pub tok_s: f64,
    pub pinned: Vec<PinnedSession>,
}

/// Strict subset the parser demands: `needs`/`running` missing → Err (stale
/// sidecar, fail-to-zero convention); newer menubar metrics and
/// `pinned_sessions` are optional (missing → 0 / empty) so a new shell still
/// works against an older sidecar.
#[derive(serde::Deserialize)]
struct BadgePayload {
    needs: i64,
    running: i64,
    #[serde(default)]
    running_sessions: i64,
    #[serde(default)]
    running_tasks: i64,
    #[serde(default)]
    tok_s: f64,
    #[serde(default)]
    pinned_sessions: Vec<PinnedSession>,
}

pub(crate) fn spawn_badge_watcher(app: tauri::AppHandle) {
    std::thread::spawn(move || {
        // -1s = unknown → force the first apply; empty pinned = initial menu
        // (built by install_tray) until the first successful poll lands.
        let mut last = BadgeInfo {
            needs: -1,
            running: -1,
            ..Default::default()
        };
        loop {
            // Sidecar down → counters clear + pinned section empties (the
            // existing "nothing needs you" convention; menu falls back to
            // its no-pins placeholder row).
            let info = if sidecar_listening() {
                fetch_badge().unwrap_or_default()
            } else {
                BadgeInfo::default()
            };
            let needs_changed = info.needs != last.needs;
            let running_changed = (info.sessions, info.tasks, info.running)
                != (last.sessions, last.tasks, last.running);
            let pinned_changed = info.pinned != last.pinned;
            // Always dispatch (cheap on the main thread): the menubar label
            // re-checks the effective appearance on every tick so a
            // light/dark theme switch redraws within one poll interval even
            // when metrics are unchanged.
            if let Err(e) = apply_tray_ui_on_main(
                &app,
                &info,
                if pinned_changed {
                    Some(info.pinned.clone())
                } else {
                    None
                },
                needs_changed,
                running_changed,
            ) {
                eprintln!("tray UI dispatch failed: {e}");
            }
            // Poll faster while something is running (or the throughput
            // number is still decaying): 1s keeps the menubar live; idle 2s
            // keeps a theme switch snappy while staying off the hot path.
            std::thread::sleep(poll_interval(&info));
            last = info;
        }
    });
}

/// Poll cadence: 1s while anything is active, 2s idle (was a flat 5s; the
/// label also depends on it for theme-change redraws).
pub(crate) fn poll_interval(info: &BadgeInfo) -> Duration {
    let active = info.running > 0 || info.sessions > 0 || info.tasks > 0 || info.tok_s > 0.0;
    Duration::from_secs(if active { POLL_ACTIVE_S } else { POLL_IDLE_S })
}

/// Minimal HTTP/1.0 GET over plain TCP (loopback, no TLS → no HTTP client
/// dependency). Response body parsed as JSON (see module docs).
fn fetch_badge() -> Result<BadgeInfo, ()> {
    let mut stream = TcpStream::connect(("127.0.0.1", sidecar_port())).map_err(|_| ())?;
    stream
        .set_read_timeout(Some(Duration::from_secs(3)))
        .map_err(|_| ())?;
    let req = format!("GET /api/badge HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n");
    stream.write_all(req.as_bytes()).map_err(|_| ())?;
    let mut buf = Vec::new();
    stream.read_to_end(&mut buf).map_err(|_| ())?;
    parse_badge(&String::from_utf8_lossy(&buf))
}

/// Parse the response (kept separate from the IO for tests). Accepts a full
/// HTTP response (headers stripped at the first blank line) or a bare JSON
/// body. Strict on needs/running (stale sidecar → Err), lenient on
/// pinned_sessions (missing → empty).
fn parse_badge(body: &str) -> Result<BadgeInfo, ()> {
    let json = match body.find("\r\n\r\n") {
        Some(at) => &body[at + 4..],
        None => body,
    };
    let p: BadgePayload = serde_json::from_str(json.trim_start()).map_err(|_| ())?;
    Ok(BadgeInfo {
        needs: p.needs,
        running: p.running,
        sessions: p.running_sessions,
        tasks: p.running_tasks,
        tok_s: p.tok_s,
        pinned: p.pinned_sessions,
    })
}

fn apply_badge(app: &tauri::AppHandle, needs: i64) -> tauri::Result<()> {
    #[cfg(target_os = "macos")]
    {
        if let Some(w) = app.get_webview_window("main") {
            // 0/None clears the badge; negative never happens (defensive).
            return w.set_badge_count(if needs > 0 { Some(needs) } else { None });
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (app, needs); // taskbar badges unsupported here (Windows path)
    }
    Ok(())
}

/// Queue all tray and badge mutations on Tauri's main thread. The badge
/// watcher performs HTTP polling on its worker thread, but AppKit-backed tray
/// objects and webview window UI must only be touched from the main run loop.
fn apply_tray_ui_on_main(
    app: &tauri::AppHandle,
    info: &BadgeInfo,
    pinned: Option<Vec<PinnedSession>>,
    needs_changed: bool,
    running_changed: bool,
) -> tauri::Result<()> {
    let handle = app.clone();
    let info = info.clone();
    app.run_on_main_thread(move || {
        if needs_changed {
            if let Err(e) = apply_badge(&handle, info.needs) {
                eprintln!("badge apply failed: {e}");
            }
        }
        if running_changed {
            // 数量变化时立即提示面板刷新。可见期间的定时刷新由面板工作线程负责。
            crate::rune_panel::set_running(&handle, info.sessions + info.tasks);
        }
        if let Some(pinned) = pinned {
            if let Err(e) = crate::tray::rebuild_menu(&handle, &pinned) {
                eprintln!("tray menu rebuild failed: {e}");
            }
        }
        if let Err(e) = apply_tray_metrics(&handle, &info) {
            eprintln!("tray metrics apply failed: {e}");
        }
    })
}

/// What the menubar currently shows (skip redundant AppKit updates).
#[derive(Debug, Clone, PartialEq, Eq)]
enum TrayFace {
    /// Two-line bitmap icon (macOS): 🏃‍♀️N ✨N / 🔥N/s with the duck on the left.
    Icon(u32, u32, Vec<u8>),
    /// Single-line title fallback when bitmap rendering is unavailable.
    Title(String),
}

static LAST_FACE: std::sync::Mutex<Option<TrayFace>> = std::sync::Mutex::new(None);

/// Single-line fallback title: `🏃‍♀️2 ✨1 🔥1.2k/s`.
pub(crate) fn fallback_title(sessions: i64, tasks: i64, tok_s: f64) -> String {
    format!(
        "🏃‍♀️{} ✨{} 🔥{}/s",
        crate::tray_label::count_text(sessions),
        crate::tray_label::count_text(tasks),
        crate::tray_label::rate_text(tok_s),
    )
}

/// Menubar metrics face (2026-12-26 tray upgrade): two-line bitmap icon
/// rendered by `tray_label` (duck + 🏃‍♀️N ✨N / 🔥N/s, appearance-aware), with
/// the legacy single-line title as fallback. Idle keeps zeros (🏃‍♀️0 ✨0 🔥0/s).
///
/// The rainbow outline animation (`tray_anim`) is superseded while the
/// bitmap label owns the icon: its frame loop would overwrite the label, so
/// it is cancelled (`cancel()` — no restore) in label mode and only used by
/// the fallback path.
fn apply_tray_metrics(app: &tauri::AppHandle, info: &BadgeInfo) -> tauri::Result<()> {
    #[cfg(target_os = "macos")]
    {
        let Some(tray) = app.tray_by_id("ginno-tray") else {
            return Ok(());
        };
        let metrics = crate::tray_label::TrayMetrics {
            sessions: info.sessions,
            tasks: info.tasks,
            tok_s: info.tok_s,
        };
        let dark = crate::tray_label::is_dark_appearance();
        let rendered = match app.default_window_icon() {
            Some(icon) => crate::tray_label::render(
                &metrics,
                Some((icon.rgba(), icon.width(), icon.height())),
                dark,
            ),
            None => crate::tray_label::render(&metrics, None, dark),
        };
        let face = match rendered {
            Some(r) => TrayFace::Icon(r.width, r.height, r.rgba),
            None => TrayFace::Title(fallback_title(info.sessions, info.tasks, info.tok_s)),
        };
        {
            let mut last = LAST_FACE.lock().unwrap_or_else(|e| e.into_inner());
            if last.as_ref() == Some(&face) {
                return Ok(());
            }
            *last = Some(face.clone());
        }
        match face {
            TrayFace::Icon(w, h, rgba) => {
                crate::tray_anim::cancel();
                tray.set_title(None::<&str>)?;
                tray.set_icon(Some(tauri::image::Image::new_owned(rgba, w, h)))?;
            }
            TrayFace::Title(text) => {
                tray.set_title(Some(text.as_str()))?;
                if info.running > 0 {
                    crate::tray_anim::start(app);
                } else {
                    crate::tray_anim::stop(app);
                }
            }
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (app, info); // Windows tray has no title; Linux-only app path
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const BODY: &str = concat!(
        "HTTP/1.0 200 OK\r\ncontent-type: application/json\r\n\r\n",
        "{\"ok\":true,\"needs\":3,\"sessions\":3,\"schedule_runs\":0,",
        "\"teams\":0,\"blocked\":0,\"done_unread\":0,\"running\":2,",
        "\"pinned_sessions\":[{\"id\":\"s1\",\"title\":\"周报\"},{\"id\":\"s2\",\"title\":\"\"}]}",
    );

    #[test]
    fn parses_needs_running_and_pinned() {
        let info = parse_badge(BODY).unwrap();
        assert_eq!(info.needs, 3);
        assert_eq!(info.running, 2);
        // Body has no menubar metric fields → defaults to zero (old sidecar).
        assert_eq!((info.sessions, info.tasks, info.tok_s), (0, 0, 0.0));
        assert_eq!(
            info.pinned,
            vec![
                PinnedSession {
                    id: "s1".into(),
                    title: "周报".into()
                },
                PinnedSession {
                    id: "s2".into(),
                    title: String::new()
                },
            ]
        );
    }

    #[test]
    fn pinned_missing_defaults_empty() {
        // New field on an older-but-running sidecar: no crash, empty section.
        let body = concat!("HTTP/1.0 200 OK\r\n\r\n", "{\"needs\":3,\"running\":0}");
        let info = parse_badge(body).unwrap();
        assert_eq!(info.pinned, Vec::new());
    }

    #[test]
    fn old_sidecar_without_running_fails_to_zero() {
        // Pre-`running` payload → parse error → caller's unwrap_or_default:
        // stale sidecar shows no indicator, same convention as needs.
        let body = concat!(
            "HTTP/1.0 200 OK\r\n\r\n",
            "{\"ok\":true,\"needs\":1,\"sessions\":1,\"schedule_runs\":0,",
            "\"teams\":0,\"blocked\":0,\"done_unread\":0}"
        );
        assert!(parse_badge(body).is_err());
        assert_eq!(parse_badge(body).unwrap_or_default(), BadgeInfo::default());
    }

    #[test]
    fn bare_json_body_without_headers_parses() {
        // 非退化值（两个计数互不相同、pinned 非空）：`needs`/`running` 读串、
        // 任一字段回落成 0、或 pinned 被丢成空数组，都会在这里翻红。
        let body =
            "{\"needs\":5,\"running\":1,\"pinned_sessions\":[{\"id\":\"p1\",\"title\":\"周报\"}]}";
        let info = parse_badge(body).unwrap();
        assert_eq!((info.needs, info.running), (5, 1));
        assert_eq!(info.pinned.len(), 1);
        assert_eq!(info.pinned[0].id, "p1");
        assert_eq!(info.pinned[0].title, "周报");
    }
}

#[cfg(test)]
mod tray_metric_tests {
    use super::*;

    #[test]
    fn parses_menubar_metrics() {
        let body = concat!(
            "HTTP/1.0 200 OK\r\n\r\n",
            "{\"needs\":1,\"running\":2,\"running_sessions\":2,",
            "\"running_tasks\":1,\"tok_s\":1234.5,\"pinned_sessions\":[]}"
        );
        let info = parse_badge(body).unwrap();
        assert_eq!(info.sessions, 2);
        assert_eq!(info.tasks, 1);
        assert_eq!(info.tok_s, 1234.5);
    }

    #[test]
    fn poll_interval_is_fast_while_active_and_slower_idle() {
        let idle = BadgeInfo::default();
        assert_eq!(poll_interval(&idle), Duration::from_secs(2));
        for busy in [
            BadgeInfo {
                running: 1,
                ..Default::default()
            },
            BadgeInfo {
                sessions: 1,
                ..Default::default()
            },
            BadgeInfo {
                tasks: 1,
                ..Default::default()
            },
            BadgeInfo {
                tok_s: 0.5,
                ..Default::default()
            },
        ] {
            assert_eq!(poll_interval(&busy), Duration::from_secs(1));
        }
    }

    #[test]
    fn fallback_title_keeps_zeros_and_formats_rate() {
        assert_eq!(fallback_title(0, 0, 0.0), "🏃‍♀️0 ✨0 🔥0/s");
        assert_eq!(fallback_title(2, 1, 1234.0), "🏃‍♀️2 ✨1 🔥1.2k/s");
        assert_eq!(fallback_title(120, 3, 42.0), "🏃‍♀️99+ ✨3 🔥42/s");
    }
}
