// Shared by the packaged desktop shell and the isolated native regression host.
// The parent supplies origin / URL validation and lifecycle handling.
extern "C" {
    pub(super) fn ginno_cef_start(dir: *const c_char, smoke: i32) -> i32;
    fn ginno_cef_view(
        parent: *mut c_void,
        seq: u32,
        action: i32,
        tab: i32,
        session: *const c_char,
        rect: *const f64,
        url: *const c_char,
        expected: u64,
        share_login: i32,
        chinese: i32,
        indicator: *const c_char,
        out: *mut c_char,
        cap: usize,
    ) -> i32;
    pub(super) fn ginno_cef_stop() -> i32;
    pub(super) fn ginno_cef_shutdown();
}

fn valid(r: [f64; 6]) -> bool {
    let [x, y, w, h, vw, vh] = r;
    r.iter().all(|v| v.is_finite() && *v >= 0. && *v < 32768.)
        && w >= 80.
        && h >= 60.
        && x + w <= vw
        && y + h <= vh
}
#[derive(serde::Deserialize, serde::Serialize)]
struct Indicator {
    background: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    request: Option<String>,
    status: String,
    take: String,
    accent: [u8; 3],
}

#[derive(serde::Deserialize)]
enum BrowserLocale {
    #[serde(rename = "zh-CN")]
    Chinese,
    #[serde(rename = "en")]
    English,
}

#[derive(serde::Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct Request {
    action: String,
    session: String,
    tab: u32,
    seq: u32,
    rect: Option<[f64; 6]>,
    url: Option<String>,
    epoch: Option<u64>,
    indicator: Option<Indicator>,
    share_login: bool,
    locale: Option<BrowserLocale>,
}
// Restoring is a creation hint only. Validate it as strictly as a typed
// navigation before giving it to the native host. No restore on malformed input.
fn checked_address(raw: &str) -> Result<String, &'static str> {
    if raw.len() > 4096 || raw.contains('\\') || raw.chars().any(char::is_control) {
        return Err("invalid address");
    }
    let u = tauri::Url::parse(raw).map_err(|_| "invalid address")?;
    if !u.username().is_empty() || u.password().is_some() || u.host().is_none() || !can_navigate(&u)
    {
        return Err("unsupported url");
    }
    Ok(u.to_string())
}

#[tauri::command]
pub(crate) async fn cef_view(
    window: WebviewWindow,
    request: Request,
) -> Result<Value, &'static str> {
    let Request {
        action,
        session,
        tab,
        seq,
        rect,
        url,
        epoch,
        indicator,
        share_login,
        locale,
    } = request;
    let caller = window.url().map_err(|_| "origin")?;
    if window.label() != "main"
        || !trusted_origin(&caller)
        || session.len() != 32
        || !session.bytes().all(|b| b.is_ascii_hexdigit())
        || !(1..=1_000_000_000).contains(&tab)
        || seq == 0
        || STOPPING.load(Ordering::SeqCst)
    {
        return Err("unavailable");
    }
    let session = CString::new(session).map_err(|_| "session")?;
    let mut address = String::new();
    let op = match action.as_str() {
        "layout" | "preview" if rect.is_some_and(valid) => {
            if let Some(raw) = url {
                address = checked_address(&raw).unwrap_or_default();
            }
            if action == "preview" {
                11
            } else {
                0
            }
        }
        "hide" => 1,
        "close" => 2,
        "take" => 3,
        "give" => 4,
        "navigate" => {
            address = checked_address(&url.ok_or("missing address")?)?;
            5
        }
        "back" => 6,
        "forward" => 7,
        "reload" => 8,
        "home" => 9,
        "stop" => 10,
        "finish" if finish_test(&window) => return Ok(serde_json::json!({})),
        _ => return Err("bad request"),
    };
    let url = CString::new(address).map_err(|_| "url")?;
    let indicator = if op == 4 {
        let skin = indicator.ok_or("missing control indicator")?;
        if skin
            .request
            .as_ref()
            .is_some_and(|id| id.len() != 32 || !id.bytes().all(|b| b.is_ascii_hexdigit()))
        {
            return Err("invalid control request");
        }
        if skin.status.is_empty()
            || skin.status.chars().count() > 22
            || skin.take.is_empty()
            || skin.take.chars().count() > 12
        {
            return Err("invalid label");
        }
        Some(
            CString::new(serde_json::to_vec(&skin).map_err(|_| "indicator")?)
                .map_err(|_| "indicator")?,
        )
    } else {
        None
    };
    let (tx, rx) = tokio::sync::oneshot::channel();
    window
        .with_webview(move |w| {
            if STOPPING.load(Ordering::SeqCst) || STARTED.get() != Some(&true) {
                let _ = tx.send(Err("browser unavailable"));
                return;
            }
            let mut bytes = vec![0 as c_char; 32768];
            let code = unsafe {
                ginno_cef_view(
                    w.inner(),
                    seq,
                    op,
                    tab as i32,
                    session.as_ptr(),
                    rect.as_ref().map_or(std::ptr::null(), |r| r.as_ptr()),
                    url.as_ptr(),
                    epoch.unwrap_or_default(),
                    share_login as i32,
                    matches!(locale, Some(BrowserLocale::Chinese)) as i32,
                    indicator.as_ref().map_or(std::ptr::null(), |s| s.as_ptr()),
                    bytes.as_mut_ptr(),
                    bytes.len(),
                )
            };
            let _ = tx.send(match code {
                1 => serde_json::from_slice(unsafe { CStr::from_ptr(bytes.as_ptr()) }.to_bytes())
                    .map_err(|_| "bad response"),
                -1 => Ok(json!({"stale":true})),
                _ => Err("native view unavailable"),
            });
        })
        .map_err(|_| "webview")?;
    rx.await.map_err(|_| "closed")?
}
