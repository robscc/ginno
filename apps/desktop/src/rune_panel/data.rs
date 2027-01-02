//! 面板的数据层：sidecar 端点的 DTO + 拉取。纯展示、只读。
//!
//! 纪律：**所有字段 `#[serde(default)]`**——面板面对的可能是旧 sidecar / 字段
//! 中途改名，缺字段一律按空处理而不是报错（与 `badge.rs` 的严格模式相反：
//! 那是计数器，错了要知道；这是只读展示，错了显示空比崩掉好）。
//!
//! 面板只拿**摘要**：id、标题、模型/agent 名、计数。会话正文从不经过这里。

use std::time::Duration;

use serde::{Deserialize, Deserializer};

use crate::sidecar::sidecar_port;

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

/// The tray feed and the legacy quit report share the same list shape.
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
    pub kind: String,
    #[serde(default)]
    pub schedule_run_id: Option<String>,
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

pub(crate) type WaitingSession = RunningSession;

/// 一次拉取的结果（面板内部传递用）。
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Fetch<T> {
    /// sidecar 未监听 / 请求失败 → 面板显示离线，保留旧数据。
    Unavailable,
    Ok(T),
}

/// Reuse loopback connections within one refresh only. An idle socket from
/// a previous panel visit can be reset before ureq even sends the first GET.
pub(super) fn agent() -> ureq::Agent {
    ureq::AgentBuilder::new()
        .timeout(Duration::from_millis(TIMEOUT_MS))
        .build()
}

enum GetError {
    /// The endpoint does not exist (old runtime without /api/tray/sessions).
    NotFound,
    /// Timeout, connection refused, bad status or unparseable body.
    Other,
}

fn get_json_checked<T: for<'de> Deserialize<'de>>(
    client: &ureq::Agent,
    base: &str,
    path: &str,
) -> Result<T, GetError> {
    let url = format!("{base}{path}");
    let body = match client.get(&url).call() {
        Ok(r) => r,
        Err(ureq::Error::Status(404, _)) => return Err(GetError::NotFound),
        Err(_) => return Err(GetError::Other),
    };
    let text = body.into_string().map_err(|_| GetError::Other)?;
    serde_json::from_str::<T>(&text).map_err(|_| GetError::Other)
}

fn get_json_at<T: for<'de> Deserialize<'de>>(
    client: &ureq::Agent,
    base: &str,
    path: &str,
) -> Fetch<T> {
    match get_json_checked(client, base, path) {
        Ok(v) => Fetch::Ok(v),
        Err(_) => Fetch::Unavailable,
    }
}

fn base() -> String {
    format!("http://127.0.0.1:{}", sidecar_port())
}

pub(crate) fn get_json<T: for<'de> Deserialize<'de>>(client: &ureq::Agent, path: &str) -> Fetch<T> {
    get_json_at(client, &base(), path)
}

pub(super) fn fetch_running(client: &ureq::Agent) -> Fetch<RunningWork> {
    fetch_running_at(client, &base())
}

fn fetch_running_at(client: &ureq::Agent, base: &str) -> Fetch<RunningWork> {
    match get_json_checked(client, base, "/api/tray/running") {
        Ok(work) => Fetch::Ok(work),
        Err(GetError::NotFound) => get_json_at(client, base, "/api/running"),
        Err(GetError::Other) => Fetch::Unavailable,
    }
}

/// Empty-body POST (`/api/sessions/{id}/stop` → 202). Only acceptance matters.
pub(crate) fn post_ok(path: &str) -> bool {
    let url = format!("{}{path}", base());
    matches!(agent().post(&url).call(), Ok(r) if r.status() < 300)
}

/// Newer runtime: `/api/tray/sessions` already filters, sorts and trims to 12
/// rows with only the fields the panel needs. Older runtime (404) falls back
/// to the full `/api/sessions` list, which `build_data` filters identically.
#[derive(Debug, Clone, Default, Deserialize)]
struct TraySessions {
    #[serde(default, deserialize_with = "null_or_default")]
    sessions: Vec<SessionMeta>,
}

pub(crate) fn fetch_sessions(client: &ureq::Agent, slug: &str) -> Fetch<Vec<SessionMeta>> {
    fetch_sessions_at(client, &base(), slug)
}

fn fetch_sessions_at(client: &ureq::Agent, base: &str, slug: &str) -> Fetch<Vec<SessionMeta>> {
    let query = format!("project_slug={slug}&limit=12");
    match get_json_checked::<TraySessions>(client, base, &format!("/api/tray/sessions?{query}")) {
        Ok(tray) => Fetch::Ok(tray.sessions),
        // Only a definitive 404 means "old runtime": fall back to the full
        // list. Timeouts/connection errors stay Unavailable so one slow
        // request never doubles the 900 ms budget.
        Err(GetError::NotFound) => {
            get_json_at(client, base, &format!("/api/sessions?project_slug={slug}"))
        }
        Err(GetError::Other) => Fetch::Unavailable,
    }
}

pub(crate) fn fetch_overview(client: &ureq::Agent, days: u32) -> Fetch<UsageOverview> {
    get_json(client, &format!("/api/usage/overview?days={days}"))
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

    #[test]
    fn each_refresh_reuses_one_connection_then_releases_it() {
        use std::io::{BufRead, BufReader, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            for _ in 0..2 {
                let (stream, _) = listener.accept().unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let mut conn = BufReader::new(stream);
                for path in ["running", "tray/sessions", "usage/overview"] {
                    let mut line = String::new();
                    conn.read_line(&mut line).unwrap();
                    assert!(line.starts_with(&format!("GET /api/{path}")));
                    loop {
                        line.clear();
                        assert!(conn.read_line(&mut line).unwrap() > 0);
                        if line == "\r\n" {
                            break;
                        }
                    }
                    conn.get_mut()
                        .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                        .unwrap();
                }
                // The server still offers keep-alive. The client should close
                // the socket itself before the next visit starts.
                assert_eq!(conn.read_line(&mut String::new()).unwrap(), 0);
            }
        });
        for _ in 0..2 {
            let client = agent();
            assert!(matches!(
                get_json_at::<RunningWork>(&client, &base, "/api/running"),
                Fetch::Ok(_)
            ));
            assert!(matches!(
                fetch_sessions_at(&client, &base, "default"),
                Fetch::Ok(_)
            ));
            assert!(matches!(
                get_json_at::<UsageOverview>(&client, &base, "/api/usage/overview?days=7"),
                Fetch::Ok(_)
            ));
        }
        server.join().unwrap();
    }

    /// Tiny HTTP responder: replies to N requests with the given bodies, then
    /// stops. Keeps the connection closed (HTTP/1.0) like the sidecar's old
    /// clients, so each request still proves the pooled agent path.
    fn serve_bodies(
        bodies: Vec<(u16, &'static str)>,
    ) -> (String, std::thread::JoinHandle<Vec<String>>) {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let handle = std::thread::spawn(move || {
            let mut seen = Vec::new();
            for (status, body) in bodies {
                let (mut stream, _) = listener.accept().unwrap();
                let mut buf = [0u8; 4096];
                let n = stream.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]).to_string();
                seen.push(req.lines().next().unwrap_or("").to_string());
                let resp = format!(
                    "HTTP/1.0 {status} OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(resp.as_bytes());
            }
            seen
        });
        (format!("http://{addr}"), handle)
    }

    #[test]
    fn running_feed_includes_session_types_and_only_falls_back_on_404() {
        let body = r#"{"sessions":[{"id":"s1","kind":"subagent","title":"Review"}]}"#;
        for replies in [
            vec![(200, body)],
            vec![(404, "{}"), (200, body)],
            vec![(503, "{}")],
        ] {
            let (base, server) = serve_bodies(replies.clone());
            let got = fetch_running_at(&agent(), &base);
            let requests = server.join().unwrap();
            assert_eq!(requests.len(), replies.len());
            assert!(requests[0].contains(" /api/tray/running "));
            if replies[0].0 == 503 {
                assert_eq!(got, Fetch::Unavailable);
                continue;
            }
            if requests.len() == 2 {
                assert!(requests[1].contains(" /api/running "));
            }
            assert!(matches!(got, Fetch::Ok(ref work) if work.sessions[0].kind == "subagent"));
        }
    }

    #[test]
    fn fetch_sessions_uses_tray_endpoint_when_available() {
        let (base, server) = serve_bodies(vec![(
            200,
            r#"{"ok":true,"sessions":[{"id":"s1","title":"T","type":"chat","model":"m","agent_id":"a","updated":2.5,"schedule_run_id":null}],"limit":12}"#,
        )]);
        let got = fetch_sessions_at(&agent(), &base, "default");
        match got {
            Fetch::Ok(rows) => {
                assert_eq!(rows.len(), 1);
                assert_eq!(rows[0].id, "s1");
                assert_eq!(rows[0].agent_id.as_deref(), Some("a"));
                assert_eq!(rows[0].updated, 2.5);
            }
            other => panic!("expected tray rows, got {other:?}"),
        }
        let seen = server.join().unwrap();
        assert_eq!(seen.len(), 1);
        assert!(seen[0].contains("/api/tray/sessions?project_slug=default&limit=12"));
    }

    #[test]
    fn fetch_sessions_falls_back_to_full_list_on_old_runtime() {
        let (base, server) = serve_bodies(vec![
            (404, r#"{"detail":"Not Found"}"#),
            (
                200,
                r#"[{"id":"old","title":"Old","type":"agent","model":"m","updated":1.0},{"id":"arch","archived":true,"updated":9.0}]"#,
            ),
        ]);
        match fetch_sessions_at(&agent(), &base, "default") {
            Fetch::Ok(rows) => {
                assert_eq!(
                    rows.len(),
                    2,
                    "fallback returns the full list; shell filters"
                );
                assert_eq!(rows[0].id, "old");
            }
            other => panic!("expected fallback rows, got {other:?}"),
        }
        let seen = server.join().unwrap();
        assert!(seen[0].contains("/api/tray/sessions"));
        assert!(seen[1].contains("/api/sessions?project_slug=default"));
    }

    #[test]
    fn fetch_sessions_keeps_the_timeout_boundary() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 4096];
            let _ = stream.read(&mut buf);
            std::thread::sleep(Duration::from_millis(TIMEOUT_MS + 400));
            let _ = stream.write_all(b"HTTP/1.0 200 OK\r\n\r\n{\"sessions\":[]}");
        });
        let started = std::time::Instant::now();
        let got = fetch_sessions_at(&agent(), &format!("http://{addr}"), "default");
        let elapsed = started.elapsed();
        assert!(matches!(got, Fetch::Unavailable), "timed out → Unavailable");
        assert!(elapsed >= Duration::from_millis(TIMEOUT_MS - 50));
        assert!(
            elapsed < Duration::from_millis(TIMEOUT_MS + 350),
            "bounded by TIMEOUT_MS"
        );
        let _ = server.join();
    }
}
