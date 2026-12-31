// Shared host for the desktop shell and its isolated macOS regression app.
use serde_json::{json, Value};
use std::{
    ffi::{c_char, c_void, CStr, CString},
    io::{BufRead, BufReader, Read, Write},
    os::unix::net::UnixStream,
    sync::{
        atomic::{AtomicBool, AtomicI32, AtomicU64, Ordering},
        mpsc, Mutex, OnceLock,
    },
    time::{Duration, Instant},
};
use tauri::{AppHandle, WebviewWindow};

include!("view.rs");

extern "C" {
    fn ginno_cef_rpc(id: i32, msg: *const c_char);
    fn ginno_browser_reset();
}
static STOPPING: AtomicBool = AtomicBool::new(false);
static STARTED: OnceLock<bool> = OnceLock::new();
static GENERATION: AtomicU64 = AtomicU64::new(0);
static NEXT: AtomicI32 = AtomicI32::new(1);
// The Python peer serializes commands under one lock. A late response must
// never complete a later request, even after a runtime restart or timeout.
struct Pending {
    native_id: i32,
    peer_id: i32,
    generation: u64,
    tx: mpsc::SyncSender<(i32, bool, Vec<u8>)>,
}
static PENDING: Mutex<Option<Pending>> = Mutex::new(None);
static PROFILE: Mutex<Option<tempfile::TempDir>> = Mutex::new(None);

// CEF initializes on the macOS main thread, outside Tao's event dispatch.
// The first layout creates a page, never the framework itself. Initializing
// inside a WK command can terminate the process during a nested run loop.
pub(crate) fn initialize() -> bool {
    *STARTED.get_or_init(|| {
        let Ok(profile) = tempfile::Builder::new().prefix("ginno-web-").tempdir() else {
            return false;
        };
        let Ok(path) = profile.path().canonicalize() else {
            return false;
        };
        let Ok(dir) = CString::new(path.as_os_str().as_encoded_bytes()) else {
            return false;
        };
        if unsafe { ginno_cef_start(dir.as_ptr(), headless() as i32) } != 1 {
            return false;
        }
        *PROFILE.lock().unwrap() = Some(profile);
        true
    })
}

#[no_mangle]
unsafe extern "C" fn ginno_cef_reply(id: i32, ok: i32, ptr: *const u8, len: usize) {
    let Ok(mut slot) = PENDING.lock() else { return };
    if !slot.as_ref().is_some_and(|req| {
        req.native_id == id && req.generation == GENERATION.load(Ordering::Acquire)
    }) {
        return;
    }
    let Some(req) = slot.take() else { return };
    drop(slot);
    let valid = ok != 0 && len <= 8 * 1024 * 1024 && len > 0 && !ptr.is_null();
    let bytes = if valid {
        std::slice::from_raw_parts(ptr, len).to_vec()
    } else {
        Vec::new()
    };
    let _ = req.tx.try_send((req.peer_id, valid, bytes));
}

pub(crate) fn reset() {
    if STARTED.get() == Some(&true) {
        unsafe { ginno_browser_reset() };
    }
}

fn serve_peer(handle: AppHandle, local: UnixStream) -> std::io::Result<()> {
    let mut writer = local.try_clone()?;
    let generation = GENERATION.fetch_add(1, Ordering::AcqRel) + 1;
    *PENDING.lock().unwrap() = None;
    let _ = handle.run_on_main_thread(reset);
    let (tx, rx) = mpsc::sync_channel::<(i32, bool, Vec<u8>)>(4);
    std::thread::spawn(move || {
        for (id, ok, bytes) in rx {
            let result: Value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
            if writeln!(writer, "{}", json!({"id":id,"ok":ok,"result":result})).is_err() {
                break;
            }
        }
    });
    std::thread::spawn(move || {
        let mut input = BufReader::new(local);
        loop {
            let mut line = String::new();
            if input.by_ref().take(1_048_577).read_line(&mut line).is_err()
                || !line.ends_with('\n')
                || line.len() > 1_048_576
                || STOPPING.load(Ordering::Acquire)
                || GENERATION.load(Ordering::Acquire) != generation
            {
                break;
            }
            let Ok(data) = serde_json::from_str::<Value>(&line) else {
                break;
            };
            let Some(peer_id) = data["id"].as_i64().and_then(|n| i32::try_from(n).ok()) else {
                break;
            };
            let Ok(msg) = CString::new(line) else { break };
            let sender = tx.clone();
            if handle
                .run_on_main_thread(move || {
                    if generation != GENERATION.load(Ordering::Acquire)
                        || STOPPING.load(Ordering::Acquire)
                    {
                        return;
                    }
                    let id = NEXT.fetch_add(1, Ordering::Relaxed);
                    *PENDING.lock().unwrap() = Some(Pending {
                        native_id: id,
                        peer_id,
                        generation,
                        tx: sender,
                    });
                    unsafe { ginno_cef_rpc(id, msg.as_ptr()) };
                })
                .is_err()
            {
                break;
            }
        }
        let app = handle.clone();
        let _ = handle.run_on_main_thread(move || {
            if generation == GENERATION.load(Ordering::Acquire) {
                *PENDING.lock().unwrap() = None;
                reset();
                disconnected(app);
            }
        });
    });
    Ok(())
}

// The existing quit confirmation runs first. Wait for on_before_close without
// ever blocking Tao's UI loop. Repeated quit events stay gated while draining.
static DRAINED: AtomicBool = AtomicBool::new(false);

pub(crate) fn draining() -> bool {
    STOPPING.load(Ordering::Acquire) && !DRAINED.load(Ordering::Acquire)
}

fn drain_then(handle: AppHandle, finish: impl FnOnce(AppHandle, bool) + Send + 'static) {
    if STOPPING.swap(true, Ordering::AcqRel) {
        return;
    }
    if STARTED.get() != Some(&true) {
        DRAINED.store(true, Ordering::Release);
        finish(handle, true);
        return;
    }
    std::thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(6);
        let mut complete = false;
        while Instant::now() < deadline {
            let (tx, rx) = mpsc::channel();
            if handle
                .run_on_main_thread(move || {
                    let _ = tx.send(unsafe { ginno_cef_stop() });
                })
                .is_err()
            {
                break;
            }
            let status = rx.recv_timeout(Duration::from_secs(1)).unwrap_or(0);
            if status != 0 {
                complete = status == 1;
                break;
            }
            std::thread::sleep(Duration::from_millis(30));
        }
        DRAINED.store(true, Ordering::Release);
        finish(handle, complete);
    });
}
pub(crate) fn shutdown() {
    if STARTED.get() == Some(&true) {
        unsafe { ginno_cef_shutdown() };
    }
    PROFILE.lock().unwrap().take();
}
