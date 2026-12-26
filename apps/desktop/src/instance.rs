//! 单实例保护（desktop shell）。
//!
//! 背景（2026-12-19 启动卡 30 秒实案）：Ginno 运行期间 bundle 被原地重建，
//! 之后又启动了第二个 Ginno 实例——新实例的启动流程无条件 `kill_stale_sidecar()`
//! 把**活着的旧实例 sidecar** SIGTERM 掉，旧壳的 child-exit watcher 看到后端死亡
//! 又跳到 splash 重拉 sidecar，两边互相抢 8787 端口，前端在启动页上卡了近 30 秒。
//!
//! 这里用 `~/.ginno/desktop.lock` 上的 `flock(LOCK_EX|LOCK_NB)` 做单实例判定：
//! - 拿到锁 = 主实例，持有 fd 直到退出（`RunEvent::Exit` 里主动释放，
//!   接替者先占启动名额，再等 desktop-runtime.lock 交接完才碰端口）；
//! - 拿不到锁 = 已有活着的 Ginno（同 GINNO_HOME）；把已有窗口唤到前台后直接退出，
//!   绝不再碰 8787 上的 sidecar。
//!
//! 锁文件放在 `ginno_home_path` 下：用 `GINNO_HOME` + `GINNO_RUNTIME_PORT`
//! 跑并排实例的调试/测试互不干扰（各自独立 home → 各自独立的锁）。
//! 只在 release 生效（`#[cfg(not(debug_assertions))]` 由调用方控制）：`tauri dev`
//! 热重启时新旧进程可能短暂重叠，不能因此把新进程挡掉。

#![cfg_attr(debug_assertions, allow(dead_code))]

use std::fs::{File, OpenOptions};
use std::path::Path;

/// 主实例持有的锁（`None` = 拿锁文件失败时的降级占位，绝不阻挡启动）。
pub(crate) struct InstanceLock(Option<File>);

pub(crate) enum InstanceClaim {
    Primary(InstanceLock),
    Secondary,
}

#[cfg(unix)]
mod unix {
    use std::os::unix::io::AsRawFd;

    extern "C" {
        fn flock(fd: i32, operation: i32) -> i32;
    }

    const LOCK_EX: i32 = 2;
    const LOCK_NB: i32 = 4;
    const LOCK_UN: i32 = 8;

    pub(super) fn try_exclusive(file: &std::fs::File) -> bool {
        // SAFETY: fd 来自仍存活的 File；flock 只影响这把打开的 fd。
        unsafe { flock(file.as_raw_fd(), LOCK_EX | LOCK_NB) == 0 }
    }

    pub(super) fn unlock(file: &std::fs::File) {
        // SAFETY: 同上。
        unsafe {
            flock(file.as_raw_fd(), LOCK_UN);
        }
    }
}

/// 尝试在 `path` 上拿独占锁。可单测（不依赖 AppHandle）。
pub(crate) fn claim_at(path: &Path) -> InstanceClaim {
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let Ok(file) = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .open(path)
    else {
        // 锁文件不可写（只读 home 等）→ 不阻断启动，按主实例继续。
        return InstanceClaim::Primary(InstanceLock(None));
    };
    #[cfg(unix)]
    {
        if unix::try_exclusive(&file) {
            InstanceClaim::Primary(InstanceLock(Some(file)))
        } else {
            InstanceClaim::Secondary
        }
    }
    #[cfg(not(unix))]
    {
        InstanceClaim::Primary(InstanceLock(Some(file)))
    }
}

pub(crate) fn claim<M: tauri::Manager<tauri::Wry>>(app: &M) -> InstanceClaim {
    let path = crate::common::ginno_home_path(app).join("desktop.lock");
    claim_at(&path)
}

/// A second lock protects the interval between surrendering the launch slot
/// and reaping the old backend. Only the next primary can wait here. The OS
/// drops the lock even if the old shell crashes during cleanup.
pub(crate) struct RuntimeLease(InstanceLock);

fn wait_at(path: &Path, timeout: std::time::Duration) -> Option<RuntimeLease> {
    let start = std::time::Instant::now();
    loop {
        match claim_at(path) {
            InstanceClaim::Primary(lock) => return Some(RuntimeLease(lock)),
            InstanceClaim::Secondary if start.elapsed() >= timeout => return None,
            InstanceClaim::Secondary => std::thread::sleep(std::time::Duration::from_millis(40)),
        }
    }
}

pub(crate) fn wait_for_runtime<M: tauri::Manager<tauri::Wry>>(app: &M) -> Option<RuntimeLease> {
    wait_at(
        &crate::common::ginno_home_path(app).join("desktop-runtime.lock"),
        std::time::Duration::from_secs(16),
    )
}

/// Let one new shell reserve the launch slot while teardown is in progress.
pub(crate) fn release<M: tauri::Manager<tauri::Wry>>(app: &M) {
    #[cfg(unix)]
    if let Some(lock) = app.try_state::<InstanceLock>() {
        if let Some(file) = lock.0.as_ref() {
            unix::unlock(file);
        }
    }
    #[cfg(not(unix))]
    let _ = app;
}

pub(crate) fn release_runtime<M: tauri::Manager<tauri::Wry>>(app: &M) {
    #[cfg(unix)]
    if let Some(lease) = app.try_state::<RuntimeLease>() {
        if let Some(file) = lease.0 .0.as_ref() {
            unix::unlock(file);
        }
    }
    #[cfg(not(unix))]
    let _ = app;
}

/// 把已在运行的实例唤到前台（macOS：`open <bundle>` 走 LaunchServices 激活
/// 现有实例 → 旧壳收到 `RunEvent::Reopen` → show + focus 主窗）。
/// 不是 .app（直接跑二进制）则跳过；失败只影响「点图标不出窗」，不影响退出。
#[cfg(target_os = "macos")]
pub(crate) fn activate_running() {
    let Ok(exe) = std::env::current_exe() else {
        return;
    };
    let Some(bundle) = exe
        .ancestors()
        .find(|p| p.extension().and_then(|e| e.to_str()) == Some("app"))
    else {
        return;
    };
    let _ = std::process::Command::new("open").arg(bundle).status();
}

#[cfg(not(target_os = "macos"))]
pub(crate) fn activate_running() {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_claim_wins_and_second_is_secondary() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nested").join("desktop.lock");

        let first = claim_at(&path);
        assert!(matches!(first, InstanceClaim::Primary(_)));
        assert!(matches!(claim_at(&path), InstanceClaim::Secondary));

        // 主实例释放（退出）后，新实例可以重新拿锁。
        drop(first);
        assert!(matches!(claim_at(&path), InstanceClaim::Primary(_)));
    }

    #[test]
    #[cfg(unix)]
    fn rapid_reopen_reserves_one_slot_and_waits_for_cleanup() {
        use std::time::Duration;
        let dir = tempfile::tempdir().unwrap();
        let launch = dir.path().join("desktop.lock");
        let runtime = dir.path().join("desktop-runtime.lock");
        let first = claim_at(&launch);
        let old = wait_at(&runtime, Duration::ZERO).unwrap();
        drop(first);
        let next = claim_at(&launch);
        assert!(matches!(next, InstanceClaim::Primary(_)));
        assert!(matches!(claim_at(&launch), InstanceClaim::Secondary));
        assert!(wait_at(&runtime, Duration::ZERO).is_none());
        let waiter = std::thread::spawn(move || wait_at(&runtime, Duration::from_secs(2)));
        std::thread::sleep(Duration::from_millis(80));
        assert!(!waiter.is_finished());
        drop(old);
        assert!(waiter.join().unwrap().is_some());
    }
}
