//! Open a mandate in a separate webview on the existing Ginno origin.

use tauri::{Manager, WebviewUrl, WebviewWindowBuilder};

pub(crate) const WINDOW_PREFIX: &str = "delegated-chat-";

#[tauri::command]
pub(crate) async fn open_delegated_chat_window(
    app: tauri::AppHandle,
    project_slug: String,
    session_id: String,
    mandate_id: String,
) -> Result<(), String> {
    let component = |value: &str| {
        !value.is_empty()
            && value.len() <= 160
            && !matches!(value, "." | "..")
            && !value.contains(['/', '\\'])
            && !value
                .chars()
                .any(|ch| ch.is_control() || ch.is_whitespace())
    };
    if !component(&project_slug)
        || !component(&session_id)
        || mandate_id.len() != 32
        || !mandate_id.bytes().all(|byte| byte.is_ascii_hexdigit())
    {
        return Err("Invalid delegated chat target".into());
    }

    let label = format!("{WINDOW_PREFIX}{mandate_id}");
    if let Some(window) = app.get_webview_window(&label) {
        window.show().map_err(|err| err.to_string())?;
        window.unminimize().map_err(|err| err.to_string())?;
        return window.set_focus().map_err(|err| err.to_string());
    }

    let origin = if cfg!(debug_assertions) {
        "http://localhost:3000".to_string()
    } else {
        format!("http://127.0.0.1:{}", crate::sidecar::sidecar_port())
    };
    let mut url =
        tauri::Url::parse(&format!("{origin}/delegated-view")).map_err(|err| err.to_string())?;
    url.query_pairs_mut()
        .append_pair("project_slug", &project_slug)
        .append_pair("session_id", &session_id)
        .append_pair("mandate_id", &mandate_id);
    let origin = url.origin();
    WebviewWindowBuilder::new(&app, label, WebviewUrl::External(url))
        .on_navigation(move |next| {
            next.origin() == origin
                && matches!(next.path(), "/delegated-view" | "/delegated-view/" | "/")
        })
        .title("GinnoWork")
        .inner_size(490.0, 750.0)
        .min_inner_size(320.0, 400.0)
        .build()
        .map_err(|err| err.to_string())?;
    Ok(())
}
