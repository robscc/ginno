//! Rune 面板的数据层：sidecar 端点的 DTO + 拉取。纯展示、只读，不含 AppKit。
//!
//! 纪律：**所有字段 `#[serde(default)]`**——面板面对的可能是旧 sidecar / 字段
//! 中途改名，缺字段一律按空处理而不是报错（与 `badge.rs` 的严格模式相反：
//! 那是计数器，错了要知道；这是只读展示，错了显示空比崩掉好）。
//!
//! 2026-12-20 随 objc2 富面板（`tray_panel`）删除从那里迁入：Rune 路径只复用
//! `UsageOverview` DTO + `get_json` 拉取这一层；用例编号 L1 沿用原方案文档。

use std::time::Duration;

use serde::Deserialize;

use crate::sidecar::{sidecar_listening, sidecar_port};

/// 与 `quit_check.rs` 同一超时：面板打开要「秒回」，宁可显示过期数据。
pub(crate) const TIMEOUT_MS: u64 = 900;

/// `GET /api/usage/overview?days=N` 的严格子集。
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct UsageTotals {
    #[serde(default)]
    pub input_tokens: u64,
    #[serde(default)]
    pub output_tokens: u64,
    #[serde(default)]
    pub cache_read_tokens: u64,
    #[serde(default)]
    pub calls: u64,
    /// 0–1；旧 sidecar 缺省为 0 → 显示 0.00%。
    #[serde(default)]
    pub cache_hit_ratio: f64,
}

#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct UsageOverview {
    #[serde(default)]
    pub window: Option<Window>,
    #[serde(default)]
    pub today: UsageTotals,
    #[serde(default)]
    pub totals: UsageTotals,
    #[serde(default)]
    pub sessions_active: u64,
    /// 旧 sidecar 可能为 0：显示为空而不是「0」。
    #[serde(default)]
    pub days: Option<u32>,
}

#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct Window {
    #[serde(default)]
    pub days: u32,
    #[serde(default)]
    pub from: String,
    #[serde(default)]
    pub to: String,
}

/// 一次拉取的结果（面板内部传递用）。
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Fetch<T> {
    /// sidecar 未监听 / 请求失败 → 面板显示空态，保留旧数据。
    Unavailable,
    Ok(T),
}

pub(crate) fn get_json<T: for<'de> Deserialize<'de>>(path: &str) -> Fetch<T> {
    if !sidecar_listening() {
        return Fetch::Unavailable;
    }
    let agent = ureq::AgentBuilder::new()
        .timeout(Duration::from_millis(TIMEOUT_MS))
        .build();
    let url = format!("http://127.0.0.1:{}{path}", sidecar_port());
    let body = match agent.get(&url).call() {
        Ok(r) => r,
        Err(_) => return Fetch::Unavailable,
    };
    let text = match body.into_string() {
        Ok(t) => t,
        Err(_) => return Fetch::Unavailable,
    };
    match serde_json::from_str::<T>(&text) {
        Ok(v) => Fetch::Ok(v),
        Err(_) => Fetch::Unavailable,
    }
}

pub(crate) fn fetch_overview(days: u32) -> Fetch<UsageOverview> {
    get_json(&format!("/api/usage/overview?days={days}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn l1_14_overview_minimal_old_sidecar_shape() {
        let j = r#"{"ok":true,"totals":{"input_tokens":120,"output_tokens":35}}"#;
        let v: UsageOverview = serde_json::from_str(j).unwrap();
        assert_eq!(v.totals.input_tokens, 120);
        assert_eq!(v.totals.calls, 0);
        assert_eq!(v.today, UsageTotals::default());
        assert_eq!(v.sessions_active, 0);
    }

    #[test]
    fn l1_15_overview_real_shape() {
        let j = r#"{"window":{"days":30,"from":"2026-11-20","to":"2026-12-19"},
            "today":{"input_tokens":1047116318,"output_tokens":3508888,"cache_read_tokens":1000000,"calls":7208,"cache_hit_ratio":0.9652},
            "totals":{"input_tokens":10058001218,"output_tokens":30436909,"calls":52796,"cache_hit_ratio":0.9632},
            "sessions_active":472,"daily":[]}"#;
        let v: UsageOverview = serde_json::from_str(j).unwrap();
        assert_eq!(v.window.as_ref().map(|w| w.days), Some(30));
        assert_eq!(v.totals.input_tokens, 10_058_001_218); // 超 i32，u64 承接
        assert_eq!(v.totals.calls, 52_796);
        assert_eq!(v.sessions_active, 472);
        assert!((v.totals.cache_hit_ratio - 0.9632).abs() < 1e-9);
    }

    #[test]
    fn l1_16_malformed_shapes_do_not_panic() {
        // 不是对象 / 缺一切 / 多余字段 / 类型错在无关字段上。
        for j in [
            "[]",
            "{}",
            "{\"ok\":false}",
            "{\"window\":null,\"daily\":null}",
        ] {
            let v: Result<UsageOverview, _> = serde_json::from_str(j);
            assert!(v.is_ok(), "{j}");
        }
    }

    #[test]
    fn l1_16b_unavailable_is_distinct_from_empty_data() {
        assert_ne!(Fetch::Unavailable, Fetch::Ok(UsageOverview::default()));
    }

    #[test]
    fn l1_18_negative_tokens_rejected_rather_than_wrapping() {
        let j = r#"{"totals":{"input_tokens":-5}}"#;
        assert!(serde_json::from_str::<UsageOverview>(j).is_err());
    }
}
