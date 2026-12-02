type Frame = { event: string; [key: string]: unknown };
type CompactionStage = "summarizing" | "writing";

export type CompactionActivity = { stage: CompactionStage; startedAtMs: number | null };
export type SessionCompaction = { sessionId: string; activity: CompactionActivity };
export type CompactionOutcome = "saved" | "skipped" | "failed";

function startTime(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value * 1000 : null;
}

/** Live events and reconnect snapshots describe the same two stages. */
export function compactionAfterFrame(active: CompactionActivity | null, frame: Frame): CompactionActivity | null {
  let stage: unknown;
  let startedAtMs: number | null;
  switch (frame.event) {
    case "context.compacting":
      stage = frame.stage;
      startedAtMs = startTime(frame.started_at);
      if (active?.startedAtMs && startedAtMs && startedAtMs < active.startedAtMs) return active;
      if (stage === "done") return null;
      break;
    case "turn.state":
      if (frame.compacting === false) return null;
      if (frame.compacting !== true) return active;
      stage = frame.compaction_stage;
      startedAtMs = startTime(frame.compaction_started_at);
      if (active?.startedAtMs && startedAtMs && startedAtMs < active.startedAtMs) return active;
      break;
    case "context.compacted":
    case "history.cleared":
      return null;
    default:
      return active;
  }
  const next = stage === "summarizing" || stage === "writing" ? stage : active?.stage ?? "summarizing";
  const started = startedAtMs ?? active?.startedAtMs ?? null;
  // A probe read during summarization can arrive after the writing frame.
  if (active?.stage === "writing" && started && started === active.startedAtMs && next === "summarizing") {
    return active;
  }
  return active?.stage === next && active.startedAtMs === started ? active : { stage: next, startedAtMs: started };
}

export function compactionOutcome(frame: Frame): CompactionOutcome | undefined {
  const value = frame.compaction_outcome;
  if (value === "saved" || value === "skipped" || value === "failed") return value;
}
