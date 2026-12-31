//! Native notifications: the web UI emits `ginno:notify`; this module shows
//! the macOS banner and, on click, restores the main window and navigates the
//! webview to the notification's target.

use tauri::Manager;

use crate::common::shell_log;

/// Payload of the `ginno:notify` event emitted by the web UI (see
/// `notifyNative` in apps/web/src/lib/desktop.ts) when a session turn,
/// workflow run, or scheduled-task run finishes while the user isn't looking
/// at it.
#[derive(serde::Deserialize)]
pub(crate) struct NotifyPayload {
    /// `"session"`, `"workflow-run"`, `"schedule-run"` — decides which bridge
    /// global is called on click — or `"test"` (Settings → Notifications test
    /// button), which only refocuses the window.
    pub(crate) kind: String,
    /// 通知**分类**（reply / askUser / failure / workflow / schedule / bgTask /
    /// test）——与上面的 `kind`（点击目标）正交：`kind:"session"` 的通知可以
    /// 属于 reply、askUser 或 failure 任一分类。
    ///
    /// 只用于日志。此前 shell.log 只记点击目标，2026-11-14 排查通知风暴时
    /// 无法从日志区分「3858 条 session 通知」里哪些是 reply、哪些是误发的
    /// askUser，只能靠排除法推断（审计文档 P2 可观测性）。web 侧从
    /// `notifyNative` 唯一出口带上；旧 web bundle 不发这个字段，故 Option。
    #[serde(default)]
    pub(crate) notify_kind: Option<String>,
    /// Session id (`kind == "session"`), run id (`kind == "workflow-run"`), or
    /// scheduled run id (`kind == "schedule-run"`).
    pub(crate) id: String,
    pub(crate) title: String,
    pub(crate) body: String,
    /// macOS system sound name ("Glass", "Ping", …); absent = silent. The web
    /// UI reads the preference from settings.json (`notifications.sound` /
    /// `sound_name`) and passes it per-event, so the shell stays stateless.
    #[serde(default)]
    pub(crate) sound: Option<String>,
}

impl NotifyPayload {
    /// 日志上下文：点击目标 + 通知分类 + 标题前缀。
    ///
    /// 加**分类**是因为 2026-11-14 排查通知风暴时，shell.log 里 3858 条
    /// `kind=session` 无法区分是 reply 还是误发的 askUser，只能靠排除法推断
    /// （审计文档 P2「可观测性不足」）。加**标题前缀**是为了在同分类内进一步
    /// 定位：「⏸」= ask_user 挂起、「⚠️」= 失败、「📡」= 订阅会话完成。
    /// 标题截 40 字符——它来自会话名，可能很长，行内还要留给 id 与错误文本。
    pub(crate) fn log_ctx(&self) -> String {
        let nk = self.notify_kind.as_deref().unwrap_or("?");
        // chars() 而非字节切片：标题是中文/emoji，按字节切会截出非法 UTF-8
        let short: String = self.title.chars().take(40).collect();
        format!(
            " kind={} notify_kind={nk} id={} title={short:?}",
            self.kind, self.id
        )
    }
}

/// Sounds that ship with macOS (`/System/Library/Sounds/<name>.aiff`).
/// Allow-list doubles as sanitization: `sound` arrives over IPC from the
/// webview, so anything unknown is dropped rather than handed to the OS.
/// Keep in sync with SOUND_NAMES in apps/web/src/lib/notifyPrefs.ts.
const SYSTEM_SOUNDS: &[&str] = &[
    "Basso",
    "Blow",
    "Bottle",
    "Frog",
    "Funk",
    "Glass",
    "Hero",
    "Morse",
    "Ping",
    "Sosumi",
    "Submarine",
    "Purr",
    "Pop",
    "Tink",
];

/// One async response per delivery. Registering an explicit action gives
/// macOS a CustomDismissAction category, so both clicks and dismissals reach
/// the delegate without polling the entire list of delivered notifications.
#[cfg(target_os = "macos")]
pub(crate) async fn show_notification_and_wait(app: tauri::AppHandle, payload: NotifyPayload) {
    use mac_usernotifications::{Action, Notification};
    let open = crate::shell_ui::pick(crate::shell_ui::shell_lang(&app), "Open", "打开");
    let sound = payload
        .sound
        .as_deref()
        .filter(|name| SYSTEM_SOUNDS.contains(name));
    let notification = Notification::new()
        .title(&payload.title)
        .message(&payload.body)
        .maybe_sound(sound)
        .action(Action::button("ginno-open", open));
    let handle = match notification.send().await {
        Ok(handle) => handle,
        Err(error) => {
            shell_log(
                &app,
                &format!("notification show FAILED: {error}{}", payload.log_ctx()),
            );
            return;
        }
    };
    shell_log(&app, &format!("notification shown{}", payload.log_ctx()));
    let NotifyPayload { kind, id, .. } = payload;
    // Drop the message and title while the notification waits in the Center.
    drop(payload.title);
    drop(payload.body);
    match handle.response().await {
        Ok(response)
            if response.is_default_action() || response.action_identifier == "ginno-open" =>
        {
            focus_and_open(&app, &kind, &id);
        }
        Ok(_) => {} // Dismissal must never activate the window.
        Err(error) => shell_log(
            &app,
            &format!("notification response failed kind={kind}: {error}"),
        ),
    }
}

#[cfg(not(target_os = "macos"))]
pub(crate) async fn show_notification_and_wait(_app: tauri::AppHandle, _payload: NotifyPayload) {}

fn navigation_script(kind: &str, id: &str) -> String {
    // "test" (Settings → Notifications test button): refocus only — there is
    // no target to navigate to.
    if kind == "test" {
        String::new()
    } else if kind == "workflow-run" {
        "window.__ginnoOpenWorkflowRun && window.__ginnoOpenWorkflowRun();".to_string()
    } else if kind == "schedule-run" {
        // AppShell registers __ginnoOpenScheduleRun(runId): opens the shadow-
        // session replay for prompt targets, falls back to the /scheduled
        // runs list when the row cache is gone (webview reloaded).
        let id_js = serde_json::to_string(id).unwrap_or_else(|_| "\"\"".to_string());
        format!("window.__ginnoOpenScheduleRun && window.__ginnoOpenScheduleRun({id_js});")
    } else if kind == "bg-task" {
        let id_js = serde_json::to_string(id).unwrap_or_else(|_| "\"\"".to_string());
        format!("window.__ginnoOpenTasks && window.__ginnoOpenTasks({id_js});")
    } else if kind == "tasks-overview" {
        // Running-tasks overview panel (tasks-overview §2.2 entry): AppShell
        // registers __ginnoOpenTasksOverview() → workspace + 「运行」tab.
        "window.__ginnoOpenTasksOverview && window.__ginnoOpenTasksOverview();".to_string()
    } else {
        let id_js = serde_json::to_string(id).unwrap_or_else(|_| "\"\"".to_string());
        format!("window.__ginnoOpenSession && window.__ginnoOpenSession({id_js});")
    }
}

/// Restore the window and tell the webview to navigate to the notification's
/// target. Same eval convention as the DragDrop → `__ginnoFileDrop` bridge;
/// the globals are registered in AppShell and survive because close = hide
/// (the webview stays alive). The target id is JSON-escaped — never
/// interpolated raw.
pub(crate) fn focus_and_open(app: &tauri::AppHandle, kind: &str, id: &str) {
    shell_log(app, &format!("focus_and_open kind={kind} id={id}"));
    let script = navigation_script(kind, id);
    let app = app.clone();
    let inner = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(w) = inner.get_webview_window("main") {
            let _ = w.show();
            let _ = w.unminimize();
            let _ = w.set_focus();
            crate::common::sync_dock_policy(&inner);
            let _ = w.eval(&script);
        }
    });
}

/// Monotonic token of the newest deep-link navigation. A cold-boot retry loop
/// (below) checks it every second and dies when a NEWER deep link takes over —
/// without this, two overlapping retry loops would ping-pong the webview
/// between their sessions until both expired.
static DEEP_LINK_TOKEN: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// Handle a `ginno://session/<id>` deep link (Vibe Island card click — the
/// jumpRule in vibe_island.py's manifest; macOS delivers the URL through
/// RunEvent::Opened in lib.rs).
///
/// Warm start (window already on the app page): the immediate focus + eval
/// lands right away. Cold start (macOS launched us FROM the click): the
/// webview sits on the boot splash for seconds and `__ginnoOpenSession` is
/// not registered yet — the guarded eval no-ops, so retry once a second.
/// The JS-side marker (`__ginnoDeepLinkDone === token`) gives once-per-call
/// semantics: this call's retries navigate exactly once (so a late retry
/// never yanks the user back after they manually switched away), while a
/// NEW click — same card or a different one — carries a fresh token and
/// navigates again.
pub(crate) fn deep_link_open_session(app: &tauri::AppHandle, sid: &str) {
    use std::sync::atomic::Ordering;

    let token = DEEP_LINK_TOKEN.fetch_add(1, Ordering::SeqCst) + 1;
    shell_log(
        app,
        &format!("deep_link_open_session sid={sid} token={token}"),
    );
    let id_js = serde_json::to_string(sid).unwrap_or_else(|_| "\"\"".to_string());
    let script = format!(
        "if (window.__ginnoOpenSession && window.__ginnoDeepLinkDone !== {token}) {{ \
         window.__ginnoDeepLinkDone = {token}; window.__ginnoOpenSession({id_js}); }}"
    );
    let h = app.clone();
    let s = script.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(w) = h.get_webview_window("main") {
            let _ = w.show();
            let _ = w.unminimize();
            let _ = w.set_focus();
            crate::common::sync_dock_policy(&h);
            let _ = w.eval(&s);
        }
    });
    // Cold-boot retry window: the sidecar boot budget is 60s (shell_ui), so
    // 45×1s covers a cold launch with margin. Cheap: one guarded eval a
    // second, and the token check kills the loop the moment a newer deep
    // link (or a warm click that already landed) supersedes it.
    let h = app.clone();
    std::thread::spawn(move || {
        for _ in 0..45 {
            std::thread::sleep(std::time::Duration::from_secs(1));
            if DEEP_LINK_TOKEN.load(Ordering::SeqCst) != token {
                break; // a newer deep link owns the navigation now
            }
            let h2 = h.clone();
            let s2 = script.clone();
            let _ = h.run_on_main_thread(move || {
                if let Some(w) = h2.get_webview_window("main") {
                    let _ = w.eval(&s2);
                }
            });
        }
    });
}

#[cfg(test)]
mod tests {
    use super::navigation_script;

    #[test]
    fn notification_targets_keep_their_own_identity() {
        assert!(navigation_script("test", "").is_empty());
        for (kind, bridge) in [
            ("bg-task", "__ginnoOpenTasks"),
            ("session", "__ginnoOpenSession"),
            ("schedule-run", "__ginnoOpenScheduleRun"),
        ] {
            for n in 0..12 {
                let id = format!("target-{n}\"quoted");
                let arg = serde_json::to_string(&id).unwrap();
                assert_eq!(
                    navigation_script(kind, &id),
                    format!("window.{bridge} && window.{bridge}({arg});")
                );
            }
        }
    }
}
