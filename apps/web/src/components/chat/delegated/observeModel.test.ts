import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import type { DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { delegatedChatRows, delegatedDecisionView, delegatedHandledDecisions, delegatedProgress, delegatedSendState } from "./observeModel";

const host = { project_slug: "work", session_id: "session-1" };
const base: DelegatedSnapshot = {
  ...host, id: "mandate-1", instance_id: "shim", binding_ref: "contact/ref", peer_label: "王宁", account_label: "工作账号",
  goal: "约评审", scope: "仅确认时间", mode: "auto", profile: null, phase: "waiting", revision: 1,
  draft: null, question: null, summary: null, events: [],
};
const feedback = { policy: { report: "all" as const, calendar_read: false, adjust_plan: false }, facts: [],
  latest: null, question: null, final: null, outcome: null, highlights: [], receipts: [], operations: [], pending: false, failed: false };

describe("delegatedSendState", () => {
  it.each([
    ["accepted", "sent"], ["owner_verified_sent", "verified"], ["failed_before_accept", "failed"],
    ["owner_verified_not_sent", "failed"], ["unknown", "unknown"], [undefined, "sending"],
  ] as const)("maps status %s to %s", (status, expected) => {
    expect(delegatedSendState({ seq: 1, kind: "outgoing", text: "x", status })).toBe(expected);
  });
});

describe("delegatedChatRows", () => {
  it("orders messages with private notes and leaves unplaced process records local", () => {
    const events: DelegatedEvent[] = [
      { seq: 1, kind: "incoming", text: "几点？" },
      { seq: 2, kind: "private", text: "只说时间" },
      { seq: 3, kind: "append", text: "later", turn_id: "u" },
      { seq: 4, kind: "outgoing", text: "16:00", turn_id: "t" },
      { seq: 5, kind: "self", text: "我自己说的" },
    ];
    const replies = new Map([[4, [{ seq: 0, kind: "turn", text: "step" }]]]);
    const { rows, local } = delegatedChatRows(
      [events[0], events[3], events[4]], [events[1], events[2]], replies);
    expect(rows.map((row) => [row.kind, row.event.seq])).toEqual([
      ["peer", 1], ["private", 2], ["assistant", 4], ["self", 5]]);
    expect(rows[2].kind === "assistant" && rows[2].steps).toHaveLength(1);
    expect(local.map((event) => event.seq)).toEqual([3]);
  });
});

describe("delegatedProgress", () => {
  it("is hidden without step data and never invents steps", () => {
    expect(delegatedProgress(base)).toBeNull();
    expect(delegatedProgress({ ...base, phase: "running" })).toBeNull();
  });
  it("marks facts done / to-do / withdrawn and falls back to the finished goal", () => {
    expect(delegatedProgress({ ...base, feedback: { ...feedback, facts: [
      { key: "a", text: "时间已确认", status: "confirmed", refs: [] },
      { key: "b", text: "会议室", status: "pending", refs: [] },
      { key: "c", text: "链接", status: "withdrawn", refs: [] },
    ] } })).toEqual([
      { key: "a", text: "时间已确认", done: true, skipped: false },
      { key: "b", text: "会议室", done: false, skipped: false },
      { key: "c", text: "链接", done: false, skipped: true },
    ]);
    expect(delegatedProgress({ ...base, phase: "finished", summary: "done" })).toEqual([{ key: "goal", text: "约评审", done: true, skipped: false }]);
    expect(delegatedProgress({ ...base, phase: "expired" })).toEqual([{ key: "goal", text: "约评审", done: false, skipped: false }]);
  });
});

describe("pending and handled decisions", () => {
  const pending = { id: "delegate:2", source: "delegate" as const, question: "可以改到周六吗？", refs: ["peer:1"],
    plan: "周五评审", proposal: "改到周六", recommendation: "同意", options: [{ id: "sat", label: "同意改到周六", consequence: "周六上午开会" }],
    quotes: [{ event_id: "peer:1", text: "周六上午方便吗？" }] };
  it("shows the structured pending decision as-is and nothing once it is answered", () => {
    expect(delegatedDecisionView({ ...base, pending_decision: pending })).toEqual(pending);
    expect(delegatedDecisionView({ ...base, pending_decision: null })).toBeUndefined();
    expect(delegatedDecisionView(base)).toBeUndefined();
  });
  it("lists answered decisions from the timeline in order, whatever surface answered them", () => {
    const events: DelegatedEvent[] = [
      { seq: 3, kind: "owner_decision", text: "同意改到周六", author: "owner", decision_id: "delegate:2", option_id: "sat", surface: "panel" },
      { seq: 4, kind: "owner_decision", text: "其他方案", author: "owner", decision_id: "session:9", option_id: null, surface: "session" },
    ];
    expect(delegatedHandledDecisions({ ...base, events })).toEqual([
      { seq: 3, decisionId: "delegate:2", choice: "同意改到周六", optionId: "sat", surface: "panel" },
      { seq: 4, decisionId: "session:9", choice: "其他方案", optionId: null, surface: "session" }]);
    const { rows, local } = delegatedChatRows([], [{ seq: 6, kind: "turn", text: "step" }], new Map(),
      [...events, { seq: 5, kind: "owner_resume", text: "继续" }, { seq: 6, kind: "turn", text: "step" }]);
    expect(rows.map((row) => [row.kind, row.event.seq])).toEqual([["handled", 3], ["handled", 4], ["notice", 5]]);
    expect(local.map((event) => event.seq)).toEqual([6]);
  });
});

// Same pin as TasksOverviewPanel.test.tsx: the intl provider is fixed to UTC for deterministic
// prerender, so a chat stamp must NOT be formatted with useTimeZone() (it would be 8h off for a
// CST user). Local times are formatted in the browser's zone instead.
it("formats chat stamps in the browser zone, not the provider's UTC", () => {
  const src = readFileSync(new URL("./DelegatedTimeline.tsx", import.meta.url), "utf8");
  expect(src).not.toContain("useTimeZone");
  expect(src).toMatch(/delegatedEventStamp\(event, Date\.now\(\), locale\)/);
});
