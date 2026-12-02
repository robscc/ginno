type Frame = { event: string; [key: string]: unknown };
type CompactionStage = "summarizing" | "writing";

export type CompactionActivity = {
  stage: CompactionStage;
  startedAtMs: number | null;
  summaryEstimate?: { startedAtMs: number; durationMs: number };
};
export type SessionCompaction = { sessionId: string; activity: CompactionActivity };
export type CompactionOutcome = "saved" | "skipped" | "failed";

function secondsToMs(value: unknown) {
  if (typeof value !== "number" || value <= 0) return null;
  const ms = value * 1000;
  return Number.isFinite(ms) ? ms : null;
}

/** Live events and reconnect snapshots describe the same two stages. */
export function compactionAfterFrame(active: CompactionActivity | null, frame: Frame): CompactionActivity | null {
  let stage: unknown;
  let startedAtMs: number | null;
  let summaryStartedAt: unknown;
  let estimatedSummary: unknown;
  switch (frame.event) {
    case "context.compacting":
      stage = frame.stage;
      startedAtMs = secondsToMs(frame.started_at);
      summaryStartedAt = frame.summary_started_at;
      estimatedSummary = frame.estimated_summary_s;
      if (active?.startedAtMs && startedAtMs && startedAtMs < active.startedAtMs) return active;
      if (stage === "done") return null;
      break;
    case "turn.state":
      if (frame.compacting === false) return null;
      if (frame.compacting !== true) return active;
      stage = frame.compaction_stage;
      startedAtMs = secondsToMs(frame.compaction_started_at);
      summaryStartedAt = frame.compaction_summary_started_at;
      estimatedSummary = frame.compaction_estimated_summary_s;
      if (active?.startedAtMs && startedAtMs && startedAtMs < active.startedAtMs) return active;
      break;
    case "context.compacted":
    case "history.cleared":
      return null;
    default:
      return active;
  }
  const started = startedAtMs ?? active?.startedAtMs ?? null;
  const previous = active?.startedAtMs === started ? active : null;
  // A probe read during summarization can arrive after the writing frame.
  const next = previous?.stage === "writing" && started !== null ? "writing"
    : stage === "summarizing" || stage === "writing" ? stage : previous?.stage ?? "summarizing";
  const summaryStartMs = secondsToMs(summaryStartedAt);
  const durationMs = secondsToMs(estimatedSummary);
  const summaryEstimate = previous?.summaryEstimate ?? (
    summaryStartMs !== null && durationMs !== null ? { startedAtMs: summaryStartMs, durationMs } : undefined
  );
  if (previous?.stage === next && previous.summaryEstimate === summaryEstimate) return previous;
  return { stage: next, startedAtMs: started, ...(summaryEstimate ? { summaryEstimate } : {}) };
}

export const COMPACTION_WRITING_PERCENT = 95;

export function compactionPercent(activity: CompactionActivity, nowMs: number): number | null {
  const estimate = activity.summaryEstimate;
  if (!estimate) return null;
  if (activity.stage === "writing") return COMPACTION_WRITING_PERCENT;
  const fraction = Math.max(0, nowMs - estimate.startedAtMs) / estimate.durationMs;
  // At the historical duration, finish the linear part. Slow runs approach
  // the writing stage without reporting that the model has returned.
  const expectedPercent = 85;
  const percent = fraction <= 1 ? expectedPercent * fraction
    : expectedPercent + (COMPACTION_WRITING_PERCENT - expectedPercent) * (1 - 1 / fraction);
  return Math.min(COMPACTION_WRITING_PERCENT - 1, Math.floor(percent));
}

export function compactionOutcome(frame: Frame): CompactionOutcome | undefined {
  const value = frame.compaction_outcome;
  if (value === "saved" || value === "skipped" || value === "failed") return value;
}
