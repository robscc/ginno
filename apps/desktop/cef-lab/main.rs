//! Isolated macOS Tauri regression host. The CEF lifecycle and the socket
//! transport are shared with the production app, only the test origin differs.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::OnceLock;
use tauri::{WebviewUrl, WebviewWindowBuilder};

static SMOKE: AtomicBool = AtomicBool::new(false);
static ORIGIN: OnceLock<tauri::Url> = OnceLock::new();
mod view {
    use super::{ORIGIN, SMOKE};
    use std::os::unix::io::FromRawFd;
    use tauri::Manager;
    include!("../browser/host.rs");

    pub(super) fn close_lab(app: AppHandle, successful: bool) {
        drain_then(app, move |app, complete| {
            let ok = successful && complete;
            eprintln!("cef-lab: checks={}", if ok { "PASS" } else { "FAIL" });
            app.exit(if ok { 0 } else { 2 });
        });
    }
    pub(super) fn stopped() -> bool {
        STOPPING.load(Ordering::Acquire) && !draining()
    }
    // Rotate the socket once in the regression suite to reproduce a sidecar
    // restart with the same session and numeric tab ID.
    static SPARE: Mutex<Option<UnixStream>> = Mutex::new(None);
    pub(super) fn prepare_spare() {
        if let Ok(raw) = std::env::var("LAB_NEXT_FD") {
            let fd: i32 = raw.parse().unwrap();
            assert!(fd > 2 && raw != std::env::var("LAB_FD").unwrap());
            let stream = unsafe { UnixStream::from_raw_fd(fd) };
            // try_clone sets CLOEXEC before any of the CEF helpers start.
            *SPARE.lock().unwrap() = Some(stream.try_clone().unwrap());
        }
    }
    fn disconnected(handle: AppHandle) {
        if let Some(peer) = SPARE.lock().unwrap().take() {
            if serve_peer(handle.clone(), peer).is_ok() {
                return;
            }
        }
        close_lab(handle, false);
    }
    fn headless() -> bool {
        SMOKE.load(Ordering::SeqCst)
    }
    pub(super) fn bridge(handle: AppHandle) -> std::io::Result<()> {
        let fd: i32 = std::env::var("LAB_FD").unwrap().parse().unwrap();
        assert!(fd > 2);
        serve_peer(handle, unsafe { UnixStream::from_raw_fd(fd) })
    }
    fn trusted_origin(url: &tauri::Url) -> bool {
        ORIGIN.get().is_some_and(|o| url.origin() == o.origin())
    }
    fn can_navigate(url: &tauri::Url) -> bool {
        std::env::var("LAB_FIXTURE").ok().as_deref()
            == Some(url.origin().ascii_serialization().as_str())
            || (!SMOKE.load(Ordering::SeqCst) && url.scheme() == "https")
            || (std::env::var_os("LAB_HTTPS").is_some() && url.as_str() == "https://example.com/")
    }
    fn finish_test(window: &WebviewWindow) -> bool {
        if !SMOKE.load(Ordering::SeqCst) {
            return false;
        }
        close_lab(window.app_handle().clone(), true);
        true
    }
}
use view::{bridge, close_lab};

fn restore_store() -> Option<[u8; 16]> {
    let id = std::env::var("LAB_RESTORE_STORE").ok()?;
    assert_eq!(id, std::env::var("LAB_INITIAL_SESSION").unwrap());
    assert!(id.len() == 32 && id.bytes().all(|c| c.is_ascii_hexdigit()));
    Some(u128::from_str_radix(&id, 16).unwrap().to_be_bytes())
}

fn main() {
    // WebKit refuses to delete a data store in use. Retire only the test
    // run's random store after both browser processes have fully exited.
    if std::env::var_os("LAB_CLEAR_STORE").is_some() {
        let id = restore_store().expect("restore lab store");
        extern "C" {
            fn lab_clear_restore_store(id: *const u8) -> i32;
        }
        let result = unsafe { lab_clear_restore_store(id.as_ptr()) };
        eprintln!("cef-lab: restore-store-removed={}", result == 0);
        std::process::exit(result);
    }
    view::prepare_spare();
    let demo = std::env::var_os("LAB_HANDOFF").is_some();
    let smoke = !std::env::args().any(|a| a == "--manual");
    SMOKE.store(smoke, Ordering::SeqCst);
    let port = std::env::var("LAB_PORT").unwrap().parse::<u16>().unwrap();
    let url = tauri::Url::parse(&format!("http://127.0.0.1:{port}/")).unwrap();
    ORIGIN.set(url.clone()).unwrap();
    let mut context = tauri::generate_context!();
    context.config_mut().build.frontend_dist =
        Some(tauri::utils::config::FrontendDist::Url(url.clone()));
    let app = tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![view::cef_view])
        .setup(move |app| {
            if smoke {
                app.set_activation_policy(tauri::ActivationPolicy::Prohibited);
            }
            let mut main =
                WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url.clone()))
                    .inner_size(1360., 820.)
                    .title(if demo { "Ginno · 接管体验 · 呼吸蒙版" } else { "Ginno · CEF Lab" })
                    .incognito(restore_store().is_none())
                    .on_navigation(move |u| u.origin() == url.origin())
                    .on_page_load(|_, payload| {
                        eprintln!("cef-lab: WK {:?} {}", payload.event(), payload.url().path())
                    })
                    .visible(!smoke)
                    .focused(!smoke);
            if let Some(id) = restore_store() {
                main = main.data_store_identifier(id);
            }
            let initial = std::env::var("LAB_INITIAL_SESSION").unwrap();
            assert!(initial.len() == 32 && initial.bytes().all(|b| b.is_ascii_hexdigit()));
            main = main.initialization_script(format!(
                "localStorage.setItem('ginno-last-session', '{initial}')"
            ));
            if std::env::var_os("LAB_LANGUAGE").is_some() {
                main = main.initialization_script("localStorage.setItem('ginno.language','zh-CN');");
            }
            if demo {
                main=main.initialization_script("window.__GINNO_HANDOFF_DEMO__=true;localStorage.setItem('ginno.language','zh-CN');localStorage.setItem('ginno-right-panel',JSON.stringify({open:true,widths:{browser:460}}));");
            }
            if smoke {
                main = main
                    .background_throttling(
                        tauri::utils::config::BackgroundThrottlingPolicy::Disabled,
                    )
                    .initialization_script("window.__GINNO_CEF_SMOKE__=true;");
                let handle = app.handle().clone();
                std::thread::spawn(move || {
                    std::thread::sleep(std::time::Duration::from_secs(88));
                    if !view::stopped() {
                        eprintln!("cef-lab: web probe timed out");
                        close_lab(handle, false);
                    }
                });
            }
            bridge(app.handle().clone())?;
            main.build()?;
            Ok(())
        })
        .build(context)
        .expect("build isolated Ginno Tauri host");
    assert!(view::initialize());
    let exit_code = app.run_return(|handle, event| match event {
        tauri::RunEvent::WindowEvent {
            event: tauri::WindowEvent::CloseRequested { api, .. },
            ..
        } if !view::stopped() => {
            api.prevent_close();
            close_lab(handle.clone(), !SMOKE.load(Ordering::SeqCst));
        }
        tauri::RunEvent::ExitRequested { api, .. } if !view::stopped() => {
            api.prevent_exit();
            close_lab(handle.clone(), !SMOKE.load(Ordering::SeqCst));
        }
        // NSApp has stopped here, but Tao's CFRunLoop observers still have
        // their owning event loop while CEF completes nested shutdown work.
        tauri::RunEvent::Exit => view::shutdown(),
        _ => {}
    });
    std::process::exit(exit_code);
}
