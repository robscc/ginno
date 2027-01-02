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
    // The recent tab is capped, so resolve identity and replay targets from
    // the running feed first. Older runtimes only know about /api/running.
    let recent = match &sessions {
        Fetch::Ok(list) => list.as_slice(),
        Fetch::Unavailable => &[],
    };
    match running {
        Fetch::Ok(work) => {
            next.status = RunStatus::from_work(&work);
            let mut seen = std::collections::HashSet::new();
            for (entries, state) in [
                (&work.waiting, RowState::Waiting),
                (&work.sessions, RowState::Running),
            ] {
                for session in entries {
                    if session.id.is_empty() || !seen.insert(&session.id) {
                        continue;
                    }
                    let meta = recent.iter().find(|s| s.id == session.id);
                    let title = if session.title.trim().is_empty() {
                        meta.map(|s| s.title.clone()).unwrap_or_default()
                    } else {
                        session.title.clone()
                    };
                    let kind = match session.kind.as_str() {
                        "subagent" => RowKind::Subagent,
                        "side_question" => RowKind::SideQuestion,
                        "" if meta.is_some_and(|s| s.kind == "subagent") => RowKind::Subagent,
                        _ => RowKind::Session,
                    };
                    next.running.push(RunningRow {
                        id: session.id.clone(),
                        title,
                        kind,
                        state,
                        open_id: session.schedule_run_id.clone().or_else(|| {
                            meta.filter(|s| s.kind == "scheduled")
                                .and_then(|s| s.schedule_run_id.clone())
                        }),
                    });
                }
            }
            for task in &work.tasks {
                if task.id.is_empty() || !seen.insert(&task.id) {
                    continue;
                }
                next.running.push(RunningRow {
                    id: task.id.clone(),
                    title: if task.title.trim().is_empty() {
                        task.command.clone()
                    } else {
                        task.title.clone()
                    },
                    kind: RowKind::Task,
                    state: RowState::Running,
                    open_id: None,
                });
            }
            // A burst of child workers must not push the user's session and
            // background commands off the first screen. Preserve order in each group.
            next.running.sort_by_key(|row| match (row.state, row.kind) {
                (RowState::Waiting, _) => 0,
                (_, RowKind::Subagent) => 3,
                (_, RowKind::Task) => 2,
                _ => 1,
            });
        }
        Fetch::Unavailable => next.status = RunStatus::Failed,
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
