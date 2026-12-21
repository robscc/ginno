//! 面板的数据层：sidecar 端点的 DTO + 拉取。纯展示、只读。
//!
//! 纪律：**所有字段 `#[serde(default)]`**——面板面对的可能是旧 sidecar / 字段
//! 中途改名，缺字段一律按空处理而不是报错（与 `badge.rs` 的严格模式相反：
//! 那是计数器，错了要知道；这是只读展示，错了显示空比崩掉好）。
//!
//! 面板只拿**摘要**：id、标题、模型/agent 名、计数。会话正文从不经过这里。

use std::time::Duration;

use serde::{Deserialize, Deserializer};

use crate::sidecar::{sidecar_listening, sidecar_port};

/// 与 `quit_check.rs` 同一超时：面板打开要「秒回」，宁可显示过期数据。
pub(crate) const TIMEOUT_MS: u64 = 900;

/// `GET /api/usage/overview?days=N` 里一个窗口的 token 计数（严格子集）。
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

/// `daily[]` 一行：`{"date": "YYYY-MM-DD", …计数}`。
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct DailyUsage {
    #[serde(default)]
    pub date: String,
    #[serde(default, flatten)]
    pub totals: UsageTotals,
}

/// `models[]` 一行：按 token 总量降序，`provider` / `model` 由服务端塞进 acc。
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct ModelUsage {
    #[serde(default)]
    pub provider: String,
    #[serde(default)]
    pub provider_name: String,
    #[serde(default)]
    pub model: String,
    #[serde(default, flatten)]
    pub totals: UsageTotals,
}

impl ModelUsage {
    pub(crate) fn total(&self) -> u64 {
        self.totals.input_tokens + self.totals.output_tokens
    }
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
    /// 列表字段显式 `null`（旧 sidecar 的空值写法）也按空处理，不只缺省。
    #[serde(default, deserialize_with = "null_or_default")]
    pub daily: Vec<DailyUsage>,
    #[serde(default, deserialize_with = "null_or_default")]
    pub models: Vec<ModelUsage>,
}

fn null_or_default<'de, D, T>(d: D) -> Result<T, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de> + Default,
{
    let v: Option<T> = Option::deserialize(d)?;
    Ok(v.unwrap_or_default())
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

/// `GET /api/sessions?project_slug=…` 的一行（只取面板要的字段）。
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct SessionMeta {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub title: String,
    /// 会话类型（`chat` / `agent` …），卡片右侧的次要文案。
    #[serde(default, rename = "type")]
    pub kind: String,
    #[serde(default)]
    pub model: String,
    #[serde(default)]
    pub agent_id: Option<String>,
    #[serde(default)]
    pub archived: bool,
    /// `time.time()`，秒。
    #[serde(default)]
    pub updated: f64,
    /// Scheduled shadow session replay target. Empty for ordinary sessions.
    #[serde(default)]
    pub schedule_run_id: Option<String>,
}

/// `GET /api/running` 的严格子集（`running_work_report`）。
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct RunningWork {
    #[serde(default)]
    pub sessions: Vec<RunningSession>,
    #[serde(default)]
    pub tasks: Vec<RunningTask>,
    /// 停在 interrupt 等用户应答的会话（ask_user / 决策）。
    #[serde(default)]
    pub waiting: Vec<WaitingSession>,
    #[serde(default)]
    pub compacting: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct RunningSession {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub title: String,
}

#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct RunningTask {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub command: String,
}

#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub(crate) struct WaitingSession {
    #[serde(default)]
    pub id: String,
    /// `user_question` / `*_decision`，面板只用来排序，不解析。
    #[serde(default)]
    pub kind: String,
}

/// 一次拉取的结果（面板内部传递用）。
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Fetch<T> {
    /// sidecar 未监听 / 请求失败 → 面板显示离线，保留旧数据。
    Unavailable,
    Ok(T),
}

fn agent() -> ureq::Agent {
    ureq::AgentBuilder::new()
        .timeout(Duration::from_millis(TIMEOUT_MS))
        .build()
}

pub(crate) fn get_json<T: for<'de> Deserialize<'de>>(path: &str) -> Fetch<T> {
    if !sidecar_listening() {
        return Fetch::Unavailable;
    }
    let url = format!("http://127.0.0.1:{}{path}", sidecar_port());
    let body = match agent().get(&url).call() {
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

/// 空体的 POST（`/api/sessions/{id}/stop` → 202）。只关心是否被接受。
pub(crate) fn post_ok(path: &str) -> bool {
    if !sidecar_listening() {
        return false;
    }
    let url = format!("http://127.0.0.1:{}{path}", sidecar_port());
    matches!(agent().post(&url).call(), Ok(r) if r.status() < 300)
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
        assert!(v.daily.is_empty() && v.models.is_empty());
    }

    #[test]
    fn l1_15_overview_real_shape_with_daily_and_models() {
        let j = r#"{"window":{"days":30,"from":"2026-11-20","to":"2026-12-19"},
            "today":{"input_tokens":1047116318,"output_tokens":3508888,"cache_read_tokens":1000000,"calls":7208,"cache_hit_ratio":0.9652},
            "totals":{"input_tokens":10058001218,"output_tokens":30436909,"calls":52796,"cache_hit_ratio":0.9632},
            "sessions_active":472,
            "daily":[{"date":"2026-12-19","input_tokens":10,"output_tokens":5,"calls":2,"cache_hit_ratio":0.5,"models":[]},
                     {"date":"2026-12-20","input_tokens":0,"output_tokens":0,"calls":0,"cache_hit_ratio":0.0}],
            "models":[{"provider":"prov_1","provider_name":"OpenAI","model":"gpt-5","input_tokens":10,"output_tokens":5,"calls":2,"cache_hit_ratio":0.5}]}"#;
        let v: UsageOverview = serde_json::from_str(j).unwrap();
        assert_eq!(v.window.as_ref().map(|w| w.days), Some(30));
        assert_eq!(v.totals.input_tokens, 10_058_001_218); // 超 i32，u64 承接
        assert_eq!(v.totals.calls, 52_796);
        assert_eq!(v.sessions_active, 472);
        assert!((v.totals.cache_hit_ratio - 0.9632).abs() < 1e-9);
        assert_eq!(v.daily.len(), 2);
        assert_eq!(v.daily[0].date, "2026-12-19");
        assert_eq!(
            v.daily[0].totals.input_tokens + v.daily[0].totals.output_tokens,
            15
        );
        assert_eq!(v.daily[1].totals.input_tokens, 0);
        assert_eq!(v.models[0].model, "gpt-5");
        assert_eq!(v.models[0].total(), 15);
    }

    #[test]
    fn l1_16_malformed_shapes_do_not_panic() {
        // 不是对象 / 缺一切 / 多余字段 / 类型错在无关字段上。
        for j in [
            "[]",
            "{}",
            "{\"ok\":false}",
            "{\"window\":null,\"daily\":null}",
            "{\"daily\":[{\"date\":\"2026-12-20\"}],\"models\":[{}]}",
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

    /// The `/api/running` report: live turns, tasks, waiting sessions; a task
    /// without `command` is still a task.
    #[test]
    fn running_work_parses_the_quit_check_report() {
        let j = r#"{"ok":true,"count":3,
            "sessions":[{"id":"s1","title":"Tray panel"},{"id":"s2","title":""}],
            "tasks":[{"id":"t1","title":"pnpm test","command":"pnpm test"},{"id":"t2","title":"build"}],
            "compacting":["s9"],"blocked_goals":["s3"],
            "waiting":[{"id":"s2","kind":"user_question"}]}"#;
        let v: RunningWork = serde_json::from_str(j).unwrap();
        assert_eq!(v.sessions.len(), 2);
        assert_eq!(v.tasks[1].command, "");
        assert_eq!(v.waiting[0].id, "s2");
        assert!(v.compacting.contains(&"s9".to_owned()));
        let old: RunningWork = serde_json::from_str(r#"{"ok":true}"#).unwrap();
        assert_eq!(old, RunningWork::default());
    }

    /// `/api/sessions` rows carry the whole session meta; the panel keeps a
    /// few fields and defaults the rest, `type` included.
    #[test]
    fn session_meta_takes_a_subset_and_tolerates_everything_missing() {
        let j = r#"{"id":"abc","title":"T","type":"agent","model":"gpt-5","provider":"prov_1",
            "agent_id":"dev","archived":false,"updated":1734691200.25,"icon":"message-square",
            "mcp":{"servers":[]},"env":{"FOO":"bar"}}"#;
        let v: SessionMeta = serde_json::from_str(j).unwrap();
        assert_eq!(v.kind, "agent");
        assert_eq!(v.agent_id.as_deref(), Some("dev"));
        assert_eq!(v.updated, 1_734_691_200.25);
        let bare: SessionMeta = serde_json::from_str(r#"{"id":"x"}"#).unwrap();
        assert_eq!(bare.title, "");
        assert!(bare.agent_id.is_none());
    }
}
