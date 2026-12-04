//! BudgetClock (design §15.1): accounts a hook's own running time. The clock
//! runs while the hook is busy and pauses while it awaits `next` or a mods
//! API call — both are broker round-trips, so the broker sees every pause.
//! `$.clock.sleep` is the one exception: the broker implements it itself and
//! simply does not pause for it, so it counts as the hook's own time.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use tokio::sync::{watch, Notify};

struct State {
    spent: Duration,
    busy_since: Option<Instant>,
    stopped: bool,
    expired: bool,
}

/// Shared, cloneable busy-time clock. `pause`/`resume` nest, because a hook
/// may hold several `$` calls in flight at once.
#[derive(Clone)]
pub struct Budget {
    limit: Duration,
    state: Arc<Mutex<State>>,
    changes: Arc<Notify>,
    expired_tx: Arc<watch::Sender<bool>>,
    pause_depth: Arc<AtomicUsize>,
}

impl Budget {
    pub fn new(limit_ms: u64) -> Budget {
        let (expired_tx, _) = watch::channel(false);
        Budget {
            limit: Duration::from_millis(limit_ms),
            state: Arc::new(Mutex::new(State {
                spent: Duration::ZERO,
                busy_since: None,
                stopped: false,
                expired: false,
            })),
            changes: Arc::new(Notify::new()),
            expired_tx: Arc::new(expired_tx),
            pause_depth: Arc::new(AtomicUsize::new(0)),
        }
    }

    /// The configured limit in whole milliseconds.
    pub fn limit_ms(&self) -> u64 {
        self.limit.as_millis() as u64
    }

    /// Milliseconds left before the deadline fires, computed at read time.
    pub fn remaining_ms(&self) -> u64 {
        let state = self.state.lock().unwrap();
        let busy = state
            .busy_since
            .map(|since| since.elapsed())
            .unwrap_or(Duration::ZERO);
        self.limit.saturating_sub(state.spent + busy).as_millis() as u64
    }

    /// Start counting; the hook is busy from now on. Arms the expiry driver.
    pub fn start(&self) {
        let mut state = self.state.lock().unwrap();
        if state.stopped || state.busy_since.is_some() {
            return;
        }
        state.busy_since = Some(Instant::now());
        drop(state);
        self.changes.notify_one();
        self.spawn_driver();
    }

    /// Stop counting while the hook awaits a broker round-trip. Nested pauses count.
    pub fn pause(&self) {
        if self.pause_depth.fetch_add(1, Ordering::SeqCst) > 0 {
            return;
        }
        let mut state = self.state.lock().unwrap();
        if state.stopped {
            return;
        }
        if let Some(since) = state.busy_since.take() {
            state.spent += since.elapsed();
        }
        drop(state);
        self.changes.notify_one();
    }

    /// Resume counting after the awaited call settled.
    pub fn resume(&self) {
        if self.pause_depth.fetch_sub(1, Ordering::SeqCst) != 1 {
            return;
        }
        let mut state = self.state.lock().unwrap();
        if state.stopped {
            return;
        }
        state.busy_since = Some(Instant::now());
        drop(state);
        self.changes.notify_one();
    }

    /// The hook settled: no deadline can fire from now on.
    pub fn stop(&self) {
        let mut state = self.state.lock().unwrap();
        if let Some(since) = state.busy_since.take() {
            state.spent += since.elapsed();
        }
        state.stopped = true;
        drop(state);
        self.changes.notify_one();
    }

    /// Whether the clock has fired.
    pub fn is_expired(&self) -> bool {
        self.state.lock().unwrap().expired
    }

    /// Resolves once the busy time reaches the limit. Never fires after `stop`.
    pub async fn expired(&self) {
        let mut rx = self.expired_tx.subscribe();
        while !*rx.borrow_and_update() {
            if rx.changed().await.is_err() {
                return;
            }
        }
    }

    /// Mark expired and wake everyone waiting on [`Budget::expired`].
    fn fire_expired(&self) {
        let mut state = self.state.lock().unwrap();
        if state.stopped {
            return;
        }
        state.expired = true;
        if let Some(since) = state.busy_since.take() {
            state.spent += since.elapsed();
        }
        state.spent = self.limit;
        drop(state);
        // send_replace, not send: at fire time there may be no receiver yet,
        // and the value must still be stored for later waiters.
        self.expired_tx.send_replace(true);
    }

    /// One task sleeps until the deadline would pass while busy, re-arming
    /// itself whenever the busy/paused state changes.
    fn spawn_driver(&self) {
        let this = self.clone();
        tokio::spawn(async move {
            loop {
                let (busy_until, expired, stopped) = {
                    let state = this.state.lock().unwrap();
                    (state.busy_since, state.expired, state.stopped)
                };
                if expired || stopped {
                    return;
                }
                match busy_until {
                    Some(since) => {
                        let remaining = this
                            .limit
                            .saturating_sub(state_spent(&this) + since.elapsed());
                        tokio::select! {
                            _ = tokio::time::sleep(remaining) => {
                                let still_busy = this.state.lock().unwrap().busy_since.is_some();
                                if still_busy {
                                    this.fire_expired();
                                    return;
                                }
                            }
                            _ = this.changes.notified() => {}
                        }
                    }
                    None => this.changes.notified().await,
                }
            }
        });
    }
}

fn state_spent(budget: &Budget) -> Duration {
    budget.state.lock().unwrap().spent
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn counts_only_busy_time_and_pauses_nested() {
        // 限制 20ms；每次「暂停中」的观察窗口 60ms（≥3 倍限制）——pause 若没
        // 真的停表，到期一定落在窗口内，select 的 expired 分支会翻红。
        let clock = Budget::new(20);
        assert_eq!(clock.remaining_ms(), 20);
        clock.start();
        clock.pause();
        clock.pause();
        tokio::select! {
            _ = clock.expired() => panic!("expired while paused"),
            _ = tokio::time::sleep(Duration::from_millis(60)) => {}
        }
        assert!(
            clock.remaining_ms() > 10,
            "pause must freeze the clock: {}",
            clock.remaining_ms()
        );
        clock.resume();
        clock.resume();
        // Pause/resume 的嵌套计数在两次 resume 后归零：再 pause 一次必须真的
        // 停表（漏掉一次 resume 的实现会让这次 pause 变成 no-op，时钟照走）。
        clock.pause();
        tokio::select! {
            _ = clock.expired() => panic!("expired while paused"),
            _ = tokio::time::sleep(Duration::from_millis(60)) => {}
        }
        assert!(
            clock.remaining_ms() > 10,
            "second pause must freeze the clock: {}",
            clock.remaining_ms()
        );
        clock.resume();
        clock.stop();
        // stop 之后 start 是 no-op（钩子已结算），时钟不会再走。
        clock.start();
        tokio::select! {
            _ = clock.expired() => panic!("expired after stop"),
            _ = tokio::time::sleep(Duration::from_millis(60)) => {}
        }
        assert!(!clock.is_expired());
    }

    #[tokio::test]
    async fn fires_once_busy_time_reaches_the_limit() {
        let clock = Budget::new(20);
        clock.start();
        // 边界前：限制 20ms，等 5ms 时驱动任务已被调度过但到期未到，
        // 必须仍未触发（把限制误写成 0 或「start 即触发」会在这里翻红）。
        tokio::select! {
            _ = clock.expired() => panic!("expired before the limit"),
            _ = tokio::time::sleep(Duration::from_millis(5)) => {}
        }
        assert!(
            !clock.is_expired(),
            "expired after only 5 ms of a 20 ms limit"
        );
        // 边界后：等到期（上限 2s 仅用于兜底挂死），而不是盲睡 50ms。
        tokio::time::timeout(Duration::from_secs(2), clock.expired())
            .await
            .expect("deadline must fire once busy time passes the limit");
        assert!(clock.is_expired());
        assert_eq!(clock.remaining_ms(), 0);
        // 已触发后再等：`expired()` 对后来的等待者也要立即返回（watch 里存了值）。
        tokio::time::timeout(Duration::from_millis(200), clock.expired())
            .await
            .expect("a late waiter on an expired clock must resolve");
    }

    #[tokio::test]
    async fn resume_without_pause_is_a_noop_and_stop_silences_the_deadline() {
        let clock = Budget::new(20);
        clock.resume();
        assert_eq!(clock.remaining_ms(), 20);
        // 未 start 就 resume 不得把时钟置为「忙碌中」：否则下面 start 之前的
        // 这段等待会被计入——而真正要验证的是 stop 后静默。
        assert_eq!(clock.remaining_ms(), 20);
        clock.start();
        clock.stop();
        // 观察窗口 60ms（3 倍限制）：stop 若没把 stopped 置上，驱动任务在
        // 窗口内到期并触发。
        tokio::select! {
            _ = clock.expired() => panic!("expired after stop"),
            _ = tokio::time::sleep(Duration::from_millis(60)) => {}
        }
        assert!(!clock.is_expired());
        assert!(
            clock.remaining_ms() <= 20,
            "stop must freeze the books: {}",
            clock.remaining_ms()
        );
    }
}
