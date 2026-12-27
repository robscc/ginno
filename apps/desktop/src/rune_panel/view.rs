//! Pure payload shaping: the three fetch results → one `PanelData`.
//! Exposed to tests with `Fetch` values so every degradation path is
//! deterministic.
//!
//! Split out of `mod.rs` (2026-12 large-file refactor) — behaviour unchanged.

use super::data::{self, Fetch};
use super::protocol::{
    DayTokens, ModelRow, PanelData, RowKind, RowState, RunStatus, RunningRow, SessionRow, Tokens,
};
use super::{MAX_MODELS, MAX_SESSIONS};

pub(super) fn build_data(
    running: Fetch<data::RunningWork>,
    sessions: Fetch<Vec<data::SessionMeta>>,
    overview: Fetch<data::UsageOverview>,
) -> PanelData {
    let mut next = PanelData::default();
    // Rows: waiting sessions first (the user is being waited on), then live
    // turns, then background commands. Titles come from the session list
    // where the running report has none.
    let session_title = |id: &str, list: &Vec<data::SessionMeta>| -> String {
        list.iter()
            .find(|s| s.id == id)
            .map(|s| s.title.clone())
            .unwrap_or_default()
    };
    let session_titles = match &sessions {
        Fetch::Ok(list) => list.clone(),
        Fetch::Unavailable => Vec::new(),
    };
    let scheduled_run_id = |id: &str, list: &Vec<data::SessionMeta>| -> Option<String> {
        list.iter()
            .find(|s| s.id == id && s.kind == "scheduled")
            .and_then(|s| s.schedule_run_id.clone())
    };
    match running {
        Fetch::Ok(work) => {
            next.status = RunStatus::from_work(&work);
            let mut rows: Vec<RunningRow> = Vec::new();
            let mut push = |id: &str, title: String, kind: RowKind, state: RowState| {
                if !id.is_empty() && !rows.iter().any(|r| r.id == id) {
                    rows.push(RunningRow {
                        id: id.to_owned(),
                        title,
                        kind,
                        state,
                        open_id: (kind == RowKind::Session)
                            .then(|| scheduled_run_id(id, &session_titles))
                            .flatten(),
                    });
                }
            };
            for w in &work.waiting {
                let title = session_title(&w.id, &session_titles);
                push(&w.id, title, RowKind::Session, RowState::Waiting);
            }
            for s in &work.sessions {
                let mut title = s.title.clone();
                if title.trim().is_empty() {
                    title = session_title(&s.id, &session_titles);
                }
                push(&s.id, title, RowKind::Session, RowState::Running);
            }
            for t in &work.tasks {
                let title = if t.title.trim().is_empty() {
                    t.command.clone()
                } else {
                    t.title.clone()
                };
                push(&t.id, title, RowKind::Task, RowState::Running);
            }
            next.running = rows;
        }
        Fetch::Unavailable => {
            next.status = RunStatus::Failed;
        }
    }
    // Recent sessions: newest first, archived hidden.
    if let Fetch::Ok(list) = &sessions {
        let mut recent: Vec<&data::SessionMeta> = list
            .iter()
            .filter(|s| !s.archived && !s.id.is_empty())
            .collect();
        recent.sort_by(|a, b| {
            b.updated
                .partial_cmp(&a.updated)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        next.sessions = recent
            .into_iter()
            .take(MAX_SESSIONS)
            .map(|s| SessionRow {
                id: s.id.clone(),
                title: s.title.clone(),
                status: s.kind.clone(),
                model: s.model.clone(),
                agent: s.agent_id.clone().unwrap_or_default(),
                updated: s.updated,
                schedule_run_id: (s.kind == "scheduled")
                    .then(|| s.schedule_run_id.clone())
                    .flatten(),
            })
            .collect();
    }
    // Usage: today's card, the trailing 7 days, the top models.
    if let Fetch::Ok(o) = overview {
        next.tokens = Tokens {
            input: o.today.input_tokens,
            output: o.today.output_tokens,
            calls: o.today.calls,
            // 0.0 is what an old sidecar reports for "unknown"; pass it
            // through unchanged (the card shows 0%).
            cache_hit_ratio: Some(o.today.cache_hit_ratio),
            daily: o
                .daily
                .iter()
                .rev()
                .take(7)
                .map(|d| DayTokens {
                    date: d.date.clone(),
                    input: d.totals.input_tokens,
                    output: d.totals.output_tokens,
                    calls: d.totals.calls,
                })
                .collect::<Vec<_>>()
                .into_iter()
                .rev()
                .collect(),
        };
        next.models = o
            .models
            .iter()
            .filter(|m| m.total() > 0)
            .take(MAX_MODELS)
            .map(|m| ModelRow {
                provider: m.provider.clone(),
                model: m.model.clone(),
                input: m.totals.input_tokens,
                output: m.totals.output_tokens,
                calls: m.totals.calls,
            })
            .collect();
    }
    next
}
