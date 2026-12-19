//! 面板状态机（纯 Rust）。用「目标态」而不是事件序列，连点 / 迟到数据都不会
//! 把面板留在错误状态。AppKit 层（panel.rs）只按这里给出的动作执行。
//!
//! ```text
//! Hidden ──click──► Showing(gen) ──data──► Shown
//! Showing/Shown ──click / dismiss / jump / quit──► Hidden
//! Showing 期间迟到 gen 的数据 → 丢弃（不 show）
//! ```

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Phase {
    Hidden,
    Showing,
    Shown,
}

/// 一次输入之后 AppKit 层要执行的动作（每次输入必有其一）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Action {
    /// 立即显示骨架并开始拉数据（携带 generation）。
    Open(u64),
    /// 关闭面板。
    Close,
}

#[derive(Debug)]
pub(crate) struct PanelState {
    phase: Phase,
    generation: u64,
    /// 上一次 click 的时刻（ms），用于去抖。
    last_click_ms: Option<i64>,
}

pub(crate) const DEBOUNCE_MS: i64 = 150;

impl Default for PanelState {
    fn default() -> Self {
        Self {
            phase: Phase::Hidden,
            generation: 0,
            last_click_ms: None,
        }
    }
}

impl PanelState {
    /// `Mutex::new` 的 const 初值（`static` 用）。
    pub(crate) const fn hidden() -> Self {
        Self {
            phase: Phase::Hidden,
            generation: 0,
            last_click_ms: None,
        }
    }

    /// 仅测试与断言使用。
    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn phase(&self) -> Phase {
        self.phase
    }

    /// 托盘左键。隐藏 → 打开；显示中/已显示 → 关闭。`DEBOUNCE_MS` 内的第二次
    /// 点击视为「关闭」（用户在连点：最终态应为关闭，且不得重复 show）。
    pub(crate) fn click(&mut self, now_ms: i64) -> Action {
        let debounced = self.last_click_ms.is_some_and(|t| now_ms - t < DEBOUNCE_MS);
        self.last_click_ms = Some(now_ms);
        if debounced {
            self.phase = Phase::Hidden;
            return Action::Close;
        }
        if self.phase == Phase::Hidden {
            self.generation += 1;
            self.phase = Phase::Showing;
            Action::Open(self.generation)
        } else {
            self.phase = Phase::Hidden;
            Action::Close
        }
    }

    /// 数据到达。只有当前 generation 且面板仍在打开中才接受。
    pub(crate) fn data_ready(&mut self, generation: u64) -> bool {
        if generation == self.generation && self.phase == Phase::Showing {
            self.phase = Phase::Shown;
            true
        } else {
            false
        }
    }

    /// 外点 / 跳转 / 退出 / 主窗口被激活。返回 true 表示「原本可见，需要 hide」。
    pub(crate) fn dismiss(&mut self) -> bool {
        let was = self.phase != Phase::Hidden;
        self.phase = Phase::Hidden;
        was
    }

    /// 仅测试与断言使用。
    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn generation(&self) -> u64 {
        self.generation
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 用 mock 宿主记录调用序列（L2 的雏形：断言的是次数与顺序，不是画面）。
    #[derive(Default)]
    struct Host {
        log: Vec<String>,
    }
    impl Host {
        fn apply(&mut self, a: Action) {
            match a {
                Action::Open(g) => self.log.push(format!("show#{g}")),
                Action::Close => self.log.push("hide".into()),
            }
        }
    }

    #[test]
    fn l1_19_open_once_then_data_marks_shown() {
        let mut s = PanelState::default();
        let mut h = Host::default();
        h.apply(s.click(1000));
        assert!(s.data_ready(1));
        assert_eq!(s.phase(), Phase::Shown);
        assert_eq!(h.log, ["show#1"]);
    }

    #[test]
    fn l1_20_click_while_showing_closes_and_late_data_is_dropped() {
        let mut s = PanelState::default();
        let mut h = Host::default();
        h.apply(s.click(1000));
        h.apply(s.click(2000));
        assert!(
            !s.data_ready(1),
            "late data for a closed panel must be refused"
        );
        assert_eq!(h.log, ["show#1", "hide"]);
    }

    #[test]
    fn l1_21_close_then_reopen_gets_a_new_generation() {
        let mut s = PanelState::default();
        let mut h = Host::default();
        h.apply(s.click(1000));
        assert!(s.data_ready(1));
        h.apply(s.click(5000));
        assert_eq!(s.phase(), Phase::Hidden);
        h.apply(s.click(6000));
        assert_eq!(s.phase(), Phase::Showing);
        assert!(!s.data_ready(1), "old generation refused");
        assert!(s.data_ready(2));
        assert_eq!(h.log, ["show#1", "hide", "show#2"]);
    }

    #[test]
    fn l1_22_rapid_triple_click_ends_hidden_with_at_most_one_show() {
        let mut s = PanelState::default();
        let mut h = Host::default();
        h.apply(s.click(10_000));
        h.apply(s.click(10_050));
        h.apply(s.click(10_100));
        assert_eq!(s.phase(), Phase::Hidden);
        assert_eq!(h.log.iter().filter(|l| l.starts_with("show")).count(), 1);
        assert_eq!(h.log.last().map(String::as_str), Some("hide"));
    }

    #[test]
    fn l1_22b_click_after_debounce_window_reopens() {
        let mut s = PanelState::default();
        let mut h = Host::default();
        h.apply(s.click(0));
        h.apply(s.click(DEBOUNCE_MS + 1));
        assert_eq!(h.log, ["show#1", "hide"]);
        h.apply(s.click(10_000));
        assert!(matches!(h.log.last().unwrap().as_str(), "show#2"));
    }

    #[test]
    fn l1_23_dismiss_reports_visibility_and_is_idempotent() {
        let mut s = PanelState::default();
        assert!(!s.dismiss(), "hidden → nothing to hide");
        s.click(0);
        assert!(s.dismiss());
        assert!(!s.dismiss());
        assert!(!s.data_ready(1));
    }

    #[test]
    fn l1_24_default_is_hidden_with_zero_generation() {
        let s = PanelState::default();
        assert_eq!(s.phase(), Phase::Hidden);
        assert_eq!(s.generation(), 0);
    }
}
