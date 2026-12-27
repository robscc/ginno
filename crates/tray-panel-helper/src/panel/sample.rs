//! Sample payloads for the named headless scenes (`GINNO_TRAY_PANEL_SCENE=…`).
//! Split out of `panel.rs` (2026-12 large-file refactor) — behaviour unchanged.

use crate::protocol::{DayTokens, RowKind, RowState};

pub(super) fn sample_session(
    id: &str,
    title: &str,
    model: &str,
    agent: &str,
) -> crate::protocol::SessionRow {
    crate::protocol::SessionRow {
        id: id.into(),
        title: title.into(),
        status: "chat".into(),
        model: model.into(),
        agent: agent.into(),
        updated: 1_734_691_200.0,
        schedule_run_id: None,
    }
}

pub(super) fn sample_row(
    id: &str,
    title: &str,
    kind: RowKind,
    state: RowState,
) -> crate::protocol::RunningRow {
    crate::protocol::RunningRow {
        id: id.into(),
        title: title.into(),
        kind,
        state,
        open_id: None,
    }
}

pub(super) fn sample_model(
    provider: &str,
    model: &str,
    input: u64,
    output: u64,
    calls: u64,
) -> crate::protocol::ModelRow {
    crate::protocol::ModelRow {
        provider: provider.into(),
        model: model.into(),
        input,
        output,
        calls,
    }
}

pub(super) fn day(date: &str, input: u64, output: u64) -> DayTokens {
    DayTokens {
        date: date.into(),
        input,
        output,
        calls: 0,
    }
}

pub(super) fn sample_week() -> Vec<DayTokens> {
    let totals = [3.1e6, 7.4e6, 2.2e6, 9.8e6, 5.5e6, 0.0, 16.3e6];
    [
        "2026-12-14",
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-19",
        "2026-12-20",
    ]
    .iter()
    .zip(totals)
    .map(|(date, total)| {
        let input = (total * 0.9) as u64;
        DayTokens {
            date: (*date).to_owned(),
            input,
            output: total as u64 - input,
            calls: (total / 400_000.0) as u64,
        }
    })
    .collect()
}
