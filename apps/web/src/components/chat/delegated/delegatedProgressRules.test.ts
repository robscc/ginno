import { describe, expect, it } from "vitest";
import type { DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { delegatedEventStamp, delegatedEventTime } from "./observeModel";
import {
  delegatedCardAlert, delegatedCardAlertKey, delegatedCardLatestReply, delegatedCardSteps, delegatedCardTakeover,
  delegatedCardVisible,
} from "./delegatedProgressRules";

const host = { project_slug: "work", session_id: "session-1" };
const base: DelegatedSnapshot = {
  ...host, id: "mandate-1", instance_id: "shim", binding_ref: "contact/ref", peer_label: "王宁", account_label: "工作账号",
  goal: "约评审", scope: "仅确认时间", mode: "auto", profile: null, phase: "waiting", revision: 3,
  draft: null, question: null, summary: null, events: [], started: true,
};
const feedback = { policy: { report: "all" as const, calendar_read: false, adjust_plan: false }, facts: [],
  latest: null, question: null, final: null, outcome: null, highlights: [], receipts: [], operations: [], pending: false, failed: false };
const decision = { id: "delegate:2", source: "delegate" as const, question: "可以改到周六吗？", refs: [], options: [], quotes: [] };

const progress = (...steps: { key: string; state: "done" | "todo" | "blocked" }[]) => ({ steps, latest_reply: null });

describe("delegatedCardSteps / latest reply (never fabricated)", () => {
  it("has no steps without the backend field and drops unusable entries", () => {
    expect(delegatedCardSteps(base)).toBeNull();
    expect(delegatedCardSteps({ ...base, progress: null })).toBeNull();
    expect(delegatedCardSteps({ ...base, progress: { steps: [{ key: 1, state: "done" }] as never, latest_reply: null } })).toBeNull();
    expect(delegatedCardSteps({ ...base, progress: progress() })).toBeNull();
  });
  it("keeps done / todo / blocked as the backend sent them and treats an unknown state as todo", () => {
    expect(delegatedCardSteps({ ...base, progress: progress(
      { key: "open", state: "done" }, { key: "peer_reply", state: "done" }, { key: "decision", state: "blocked" },
      { key: "finish", state: "todo" }, { key: "something_new", state: "mystery" as never },
    ) })).toEqual([
      { key: "open", state: "done" }, { key: "peer_reply", state: "done" }, { key: "decision", state: "blocked" },
      { key: "finish", state: "todo" }, { key: "something_new", state: "todo" },
    ]);
  });
  it("shows the latest reply only when the backend supplies a non-empty one", () => {
    expect(delegatedCardLatestReply(base)).toBeUndefined();
    expect(delegatedCardLatestReply({ ...base, progress: { steps: [], latest_reply: null } })).toBeUndefined();
    expect(delegatedCardLatestReply({ ...base, progress: { steps: [], latest_reply: "  " } })).toBeUndefined();
    expect(delegatedCardLatestReply({ ...base, progress: { steps: [], latest_reply: " 周五 16:00 可以 " } })).toBe("周五 16:00 可以");
  });
});

describe("the three alerts", () => {
  it("is quiet while the delegation simply moves on, including a draft awaiting approval and a takeover", () => {
    for (const phase of ["preparing", "ready", "running", "waiting", "settling", "review", "decision", "taken"] as const) {
      expect(delegatedCardAlert({ ...base, phase })).toBeNull();
    }
    expect(delegatedCardAlert({ ...base, feedback: { ...feedback, question: { id: "q", at: 1, text: "改到周六？", refs: [] } } })).toBeNull();
    expect(delegatedCardAlertKey(base)).toBeNull();
  });
  it("needs my decision exactly when pending_decision is set", () => {
    const asked = { ...base, pending_decision: decision };
    expect(delegatedCardAlert(asked)).toBe("decision");
    expect(delegatedCardAlertKey(asked)).toBe("decision");
    expect(delegatedCardAlert({ ...asked, pending_decision: null })).toBeNull();
  });
  it("anomaly: delivery to verify, unknown, error or expired", () => {
    expect(delegatedCardAlertKey({ ...base, pending_delivery: { send_key: "k", text: "t" } })).toBe("error_delivery");
    expect(delegatedCardAlertKey({ ...base, phase: "unknown" })).toBe("error_unknown");
    expect(delegatedCardAlertKey({ ...base, phase: "error" })).toBe("error_phase");
    expect(delegatedCardAlertKey({ ...base, phase: "expired" })).toBe("error_expired");
    // An open question does not mask an anomaly that needs action first.
    expect(delegatedCardAlert({ ...base, pending_decision: decision, pending_delivery: { send_key: "k", text: "t" } })).toBe("error");
  });
  it("closed: finished or closing, and only when nothing is wrong", () => {
    expect(delegatedCardAlertKey({ ...base, phase: "finished", summary: "ok" })).toBe("closed");
    expect(delegatedCardAlertKey({ ...base, phase: "closing" })).toBe("closed");
    expect(delegatedCardAlert({ ...base, phase: "finished", pending_delivery: { send_key: "k", text: "t" } })).toBe("error");
  });
});

describe("visibility and takeover", () => {
  it("shows once started and keeps the card after the end so it can say it is closed", () => {
    expect(delegatedCardVisible({ ...base, started: false })).toBe(false);
    expect(delegatedCardVisible(base)).toBe(true);
    expect(delegatedCardVisible({ ...base, phase: "finished", summary: "约好了" })).toBe(true);
  });
  it("takes over while Ginno runs, resumes when taken or broken, offers nothing once ended", () => {
    expect(delegatedCardTakeover({ ...base, phase: "waiting" })).toBe("take_over");
    expect(delegatedCardTakeover({ ...base, phase: "review" })).toBe("take_over");
    expect(delegatedCardTakeover({ ...base, phase: "taken" })).toBe("resume");
    expect(delegatedCardTakeover({ ...base, phase: "unknown" })).toBe("resume");
    expect(delegatedCardTakeover({ ...base, phase: "error" })).toBe("resume");
    expect(delegatedCardTakeover({ ...base, phase: "finished" })).toBeNull();
    expect(delegatedCardTakeover({ ...base, phase: "expired" })).toBeNull();
  });
});

describe("delegatedEventStamp", () => {
  const zone = "Asia/Shanghai";
  const now = Date.parse("2026-12-17T15:40:00+08:00");
  const event = (at?: string | null): DelegatedEvent => ({ seq: 7, kind: "incoming", text: "x", at });
  const stamp = (at?: string | null, locale = "en-US") => delegatedEventStamp(event(at), now, locale, zone);
  it("shows HH:mm today, month and day earlier, and the sequence number when there is no clock — whatever the machine's zone", () => {
    expect(stamp("2026-12-17T09:05:00+08:00")).toBe("09:05");
    expect(stamp("2026-12-17T09:05:00+08:00", "zh-CN")).toBe("09:05");
    expect(stamp("2026-12-01T23:59:00+08:00", "en-US")).toBe("Dec 1");
    expect(stamp("2026-12-01T23:59:00+08:00", "zh-CN")).toBe("12月1日");
    // 23:30 in Shanghai is already "tomorrow" in UTC: "today" follows the display zone, not the machine's.
    expect(stamp("2026-12-17T23:30:00+08:00")).toBe("23:30");
    expect(stamp("2026-12-16T23:30:00+08:00", "en-US")).toBe("Dec 16");
    expect(stamp(null)).toBe("#7");
    expect(stamp(undefined)).toBe("#7");
    expect(stamp("not a date")).toBe("#7");
  });
  it("parses the ISO field the same way the send-state code does", () => {
    expect(delegatedEventTime(event("2026-12-17T01:05:00Z"))).toBe(Date.parse("2026-12-17T01:05:00Z"));
    expect(delegatedEventTime(event(null))).toBeUndefined();
  });
});
