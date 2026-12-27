//! A single, leased native surface owned by the local main webview.
use serde::Deserialize;
use tauri::WebviewWindow;

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "lowercase")]
pub(crate) enum Request {
    Open { host: String, node: String },
    Layout { rect: [f64; 6], focus: bool },
    Hide,
    Close,
}

fn trusted(label: &str, url: &tauri::Url, port: u16) -> bool {
    label == "main"
        && url.scheme() == "http"
        && url.username().is_empty()
        && url.password().is_none()
        && ((url.host_str() == Some("127.0.0.1") && url.port() == Some(port))
            || (cfg!(debug_assertions)
                && url.host_str() == Some("localhost")
                && url.port() == Some(3000)))
}

fn destination(host: &str, node: &str) -> Result<String, &'static str> {
    if !matches!(host, "sf-alidocs.dingtalk.com" | "alidocs.dingtalk.com")
        || node.len() != 32
        || !node.bytes().all(|c| c.is_ascii_alphanumeric())
    {
        return Err("invalid target");
    }
    Ok(format!("https://{host}/i/nodes/{node}"))
}

#[tauri::command]
pub(crate) async fn dingdocs_view(
    window: WebviewWindow,
    owner: u32,
    request: Request,
) -> Result<&'static str, &'static str> {
    if owner == 0
        || !trusted(
            window.label(),
            &window.url().map_err(|_| "origin")?,
            crate::sidecar::sidecar_port(),
        )
    {
        return Err("denied");
    }
    let (action, target, rect) = match request {
        Request::Open { host, node } => (0, destination(&host, &node)?, [0.; 6]),
        Request::Layout { rect, focus } => (if focus { 1 } else { 2 }, String::new(), rect),
        Request::Hide => (3, String::new(), [0.; 6]),
        Request::Close => (4, String::new(), [0.; 6]),
    };
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (action, target, rect);
        Err("unsupported")
    }
    #[cfg(target_os = "macos")]
    {
        use std::ffi::{c_char, c_void, CString};
        extern "C" {
            fn ginno_dingdocs(
                parent: *mut c_void,
                owner: u32,
                action: i32,
                url: *const c_char,
                rect: *const f64,
                script: *const c_char,
            ) -> i32;
        }
        let url = CString::new(target).map_err(|_| "invalid target")?;
        let (tx, rx) = tokio::sync::oneshot::channel();
        window
            .with_webview(move |view| {
                // Tauri supplies a live WKWebView on the main thread. C buffers are borrowed only during this call.
                let script = concat!(include_str!("dingdocs-focus.js"), "\0");
                let state = unsafe {
                    ginno_dingdocs(
                        view.inner(),
                        owner,
                        action,
                        url.as_ptr(),
                        rect.as_ptr(),
                        script.as_ptr().cast(),
                    )
                };
                let _ = tx.send(state);
            })
            .map_err(|_| "unavailable")?;
        match rx.await.map_err(|_| "closed")? {
            0 => Ok("loading"),
            1 => Ok("login"),
            2 => Ok("original"),
            3 => Ok("focused"),
            4 => Ok("fallback"),
            5 => Ok("blocked"),
            6 => Ok("failed"),
            7 => Ok("hidden"),
            _ => Err("closed"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_local_main() {
        let local = tauri::Url::parse("http://127.0.0.1:8787/").unwrap();
        assert!(trusted("main", &local, 8787));
        assert!(!trusted("pin", &local, 8787));
        assert!(!trusted("main", &local, 9000));
        assert!(!trusted(
            "main",
            &tauri::Url::parse("https://alidocs.dingtalk.com/").unwrap(),
            8787
        ));
    }
    #[test]
    fn exact_target() {
        let node = "aB12".repeat(8);
        for host in ["sf-alidocs.dingtalk.com", "alidocs.dingtalk.com"] {
            assert_eq!(
                destination(host, &node).unwrap(),
                format!("https://{host}/i/nodes/{node}")
            );
            for bad in [
                &node[..31],
                &format!("{node}x"),
                &format!("{}?", &node[..31]),
            ] {
                assert!(destination(host, bad).is_err());
            }
        }
        for host in [
            "sf-login.dingtalk.com",
            "alidocs.dingtalk.com.evil",
            "user@alidocs.dingtalk.com",
            "alidocs.dingtalk.com:443",
        ] {
            assert!(destination(host, &node).is_err());
        }
    }
}
