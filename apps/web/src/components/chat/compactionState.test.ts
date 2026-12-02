import { describe, expect, it } from "vitest";
import { compactionAfterFrame, compactionPercent } from "./compactionState";

const summarize = {
  event: "context.compacting", stage: "summarizing", started_at: 10,
  summary_started_at: 12, estimated_summary_s: 40,
};

const probe = {
  event: "turn.state", compacting: true, compaction_stage: "summarizing", compaction_started_at: 10,
  compaction_summary_started_at: 12, compaction_estimated_summary_s: 40,
};

describe("estimated compaction progress", () => {
  it("uses the summarizer start time, including after reconnect", () => {
    const activity = compactionAfterFrame(null, summarize)!;
    expect(compactionAfterFrame(null, probe)).toEqual(activity);
    expect(compactionPercent(activity, 10_000)).toBe(0);
    expect(compactionPercent(activity, 32_000)).toBe(42);
    expect(compactionPercent(activity, 52_000)).toBe(85);
    expect(compactionPercent(activity, 92_000)).toBe(90);
    expect(compactionPercent(activity, 800_000)).toBe(94);
  });

  it("advances to saving only on a real writing frame and ignores stale probes", () => {
    const activity = compactionAfterFrame(null, summarize)!;
    const writing = compactionAfterFrame(activity, { ...summarize, stage: "writing" })!;
    expect(compactionPercent(writing, 15_000)).toBe(95);
    expect(compactionAfterFrame(writing, probe)).toBe(writing);
    expect(compactionAfterFrame(writing, { ...summarize, stage: "done", started_at: 1 })).toBe(writing);
    expect(compactionAfterFrame(writing, { ...summarize, stage: "done" })).toBeNull();
  });

  it.each([undefined, 0, -1, NaN, Infinity, "40"])("does not show guesses for missing or invalid durations: %s", (seconds) => {
    const activity = compactionAfterFrame(null, { ...summarize, estimated_summary_s: seconds })!;
    expect(compactionPercent(activity, 60_000)).toBeNull();
  });

  it("keeps a reservation indeterminate until the estimate arrives and resets for a new job", () => {
    const initial = compactionAfterFrame(null, { event: "context.compacting", started_at: 10 })!;
    expect(compactionPercent(initial, 60_000)).toBeNull();
    const enriched = compactionAfterFrame(initial, summarize)!;
    expect(compactionPercent(enriched, 32_000)).toBe(42);
    expect(compactionAfterFrame(enriched, { ...probe, compaction_estimated_summary_s: undefined })).toBe(enriched);
    const newJob = compactionAfterFrame(enriched, { ...summarize, started_at: 60, estimated_summary_s: undefined })!;
    expect(compactionPercent(newJob, 60_000)).toBeNull();
  });
});
