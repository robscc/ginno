import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearNotices, inboxEntries, pushNotice, relayNoticeKey, subscribeNotices, TODO_PREFIX } from "@/lib/notice";
import { applyBlock, foldQuestionResult, type ChatMsg } from "../streamCore";
import { WorkerQuestionCard } from "../blocks/WorkerQuestionCard";
import { parseWorkerQuestions } from "../blocks/workerQuestion";
import type { QuestionBlock } from "../blocks/types";
import { answerQuestion } from "./actions";
import type { EngineCtx } from "./ctx";
import { onQuestion } from "./handlers/01-stream";
import { onWorkerQuestions } from "./handlers/05-workers";
import { onQuestionResolved, reconcileRelayHistory, relayEnvelope, type RelayResolution } from "./relayQuestions";

vi.mock("@/lib/store", () => ({ useGinno: () => ({ setActiveSession: vi.fn() }) }));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
const notify = vi.hoisted(() => vi.fn());
vi.mock("./notifyOut", () => ({ isWatching: () => false, maybeNotifyAskUser: notify }));

const done: RelayResolution = { worker_sid: "a", source_qid: "source", subscriber_qid: "local", tool_call_id: "call", outcome: "answered", resolved_at: 123 };
const raw = '<ginno_worker_question worker="a" qid="source">Original</ginno_worker_question>';
const card: QuestionBlock = { kind: "question", id: "call", qid: "local", question: "Which?", status: "pending", options: [], allowFreeText: true };
const row = (...blocks: ChatMsg["blocks"]): ChatMsg => ({ id: "live", role: "assistant", blocks });
function context(...messages: ChatMsg[]) {
  return {
    historyRef: { current: new Map() }, storeRef: { current: { b: messages } },
    curSessionIdRef: { current: "b" }, activeSidRef: { current: "other" },
    socketsRef: { current: { b: { readyState: 1, send: vi.fn() } } }, steerQ: { onResume: vi.fn() },
    busyBySessionRef: { current: { b: true } }, liveBySessionRef: { current: { b: "live" } },
    draftCacheRef: { current: { b: { input: "draft" } } }, permsRef: { current: { b: { id: "call" } } },
    g: { sessions: [] }, syncDisplay: vi.fn(), i18nRef: { current: { tr: (_: string, p: {n: number}) => `${p.n} pending` } },
  } as unknown as EngineCtx;
}

beforeEach(() => { clearNotices(); notify.mockClear(); vi.stubGlobal("React", React); vi.stubGlobal("WebSocket", { OPEN: 1 }); });
afterEach(() => { clearNotices(); vi.unstubAllGlobals(); });

describe("relay lifecycle", () => {
  it("closes just one row of a merged card, even when binding arrives late", () => {
    const mixed = { ...card, multi: true, questions: ["a", "b"].map(question => ({ question, options: [], allowFreeText: true })) };
    const c = context(row(mixed, { ...mixed, qid: "next" }));
    const source = { ...done, subscriber_qid: undefined, tool_call_id: undefined };
    onQuestionResolved(c, "b", source);
    onQuestionResolved(c, "b", { ...source, closed_row: { subscriber_qid: "local", tool_call_id: "call", index: 1 } });
    expect(c.storeRef.current.b[0].blocks[0]).toEqual({ ...mixed, closedRows: { 1: "answered" } });
    expect(c.storeRef.current.b[0].blocks[1]).not.toHaveProperty("closedRows");
    onQuestionResolved(c, "b", done);
    expect(c.storeRef.current.b[0].blocks[0]).toMatchObject({ status: "resolved" });
  });
  it.each(["answered", "skipped", "cancelled"])("%s closes only the bound copy; no reply, no turn or draft reset", outcome => {
    const next = { ...card, qid: "new", id: "next" };
    const c = context(row(card, next, { ...card, qid: "different" }, { ...card, id: "different" }));
    onQuestionResolved(c, "b", { ...done, outcome, subscriber_qid: undefined, tool_call_id: undefined });
    expect(c.storeRef.current.b[0].blocks[0]).toBe(card);
    onQuestionResolved(c, "b", { ...done, outcome });
    onQuestionResolved(c, "b", { ...done, outcome });
    expect(c.storeRef.current.b[0].blocks).toMatchObject([
      { status: "resolved", relayOutcome: outcome }, next, { status: "pending" }, { status: "pending" },
    ]);
    answerQuestion(c, "call", "late", null, false, "local");
    expect(c.socketsRef.current.b?.send).not.toHaveBeenCalled();
    expect(c.steerQ.onResume).not.toHaveBeenCalled();
    expect(c.permsRef.current.b).toEqual({ id: "call" });
    expect(c.busyBySessionRef.current.b).toBe(true);
    expect(c.liveBySessionRef.current.b).toBe("live");
    expect(c.draftCacheRef.current.b?.input).toBe("draft");
  });

  it("reconciles reconnect history with a live multi-card and rejects late user.question before notifying", () => {
    const multi = { ...card, multi: true, questions: [card, card] };
    const c = context(row(multi));
    const saved = row({ kind: "steer", text: raw, relay_resolutions: [done] });
    const { live } = reconcileRelayHistory(c, "b", [saved], [row(multi)]);
    expect(live[0].blocks[0]).toMatchObject({ status: "resolved", multi: true });
    onQuestion(c, "b", { event: "user.question", id: "call", qid: "local" });
    expect(notify).not.toHaveBeenCalled();
    const stale = reconcileRelayHistory(c, "b", [row({ kind: "text", text: raw }, card)], []);
    expect(stale.rows[0].blocks).toMatchObject([{ relay_resolutions: [done] }, { status: "resolved" }]);
    expect(relayEnvelope(c.historyRef.current.get("b")?.relay, raw)).toMatchObject({ relay_resolutions: [done] });
  });

  it("keeps synchronized selections and never infers them from source-only answers", () => {
    const closed = foldQuestionResult(card, JSON.stringify({ source: "resolved_elsewhere", resolved_elsewhere: true, outcome: "answered" }));
    expect(closed).toMatchObject({ status: "resolved", relayOutcome: "answered" });
    const mapped = foldQuestionResult(closed, JSON.stringify({ source: "option", answer: "B", resolved_elsewhere: true, outcome: "answered" }));
    const c = context(row(mapped));
    onQuestionResolved(c, "b", done);
    expect(c.storeRef.current.b[0].blocks[0]).toMatchObject({ status: "answered", answer: "B" });
  });

  it("collapses the gray envelope with expandable source and original chat link", () => {
    const html = renderToStaticMarkup(<WorkerQuestionCard items={parseWorkerQuestions(raw).items} resolutions={[done]} />);
    expect(html).toContain("<details");
    expect(html).toContain("Original");
    expect(html).toContain("openSource");
    expect(html).not.toContain("yellow");
    expect(html).not.toContain("relayCard.hint");
  });

  it("clears only this subscriber/source from inbox and toast, rejecting stale pending snapshots", () => {
    const c = context();
    const questions = [{ worker_sid: "a", qid: "source" }, { worker_sid: "x", qid: "source" }];
    const pending = { event: "worker.pending_questions", questions };
    onWorkerQuestions(c, "b", pending);
    onWorkerQuestions(c, "c", { ...pending, questions: questions.slice(0, 1) });
    let toastKeys: (string | undefined)[] = [];
    const off = subscribeNotices(list => { toastKeys = list.map(n => n.dedupeKey); });
    onQuestionResolved(c, "b", done);
    onWorkerQuestions(c, "b", pending);
    const expected = [relayNoticeKey("b", "x", "source"), relayNoticeKey("c", "a", "source")];
    expect(inboxEntries().map(e => e.dedupeKey)).toEqual(expected);
    expect(toastKeys).toEqual(expected);
    off();
    pushNotice("info", "2 pending", { dedupeKey: TODO_PREFIX + "old,next", actionMeta: { kind: "session", id: "b" } });
    onQuestionResolved(c, "b", { ...done, source_qid: "old" });
    expect(inboxEntries().at(-1)).toMatchObject({ dedupeKey: TODO_PREFIX + "next", text: "1 pending" });
  });

  it("keeps the question pending when transport fails and accepts a retry exactly once", () => {
    const c = context(row(card));
    const reply = () => answerQuestion(c, "call", "response", null, false, "local");
    const socket = c.socketsRef.current.b;
    Object.assign(socket, { readyState: 3 });
    expect(reply()).toBe(false);
    expect(c.steerQ.onResume).not.toHaveBeenCalled();
    Object.assign(socket, { readyState: 1 });
    vi.mocked(socket.send).mockImplementationOnce(() => { throw new Error("closed"); });
    expect(reply()).toBe(false);
    expect(c.storeRef.current.b[0].blocks[0]).toBe(card);
    expect(reply()).toBe(true);
    expect(reply()).toBe(false);
    expect(socket.send).toHaveBeenCalledTimes(2);
  });
  it("rejects a single answer and an incomplete group for a multi-question interrupt", () => {
    const c = context(row({ ...card, multi: true, questions: [card, card, card] }));
    expect(answerQuestion(c, "call", "text", null, false)).toBe(false);
    expect(answerQuestion(c, "call", "[{},{}]", null, false)).toBe(false);
    expect(c.socketsRef.current.b.send).not.toHaveBeenCalled();
    expect(c.steerQ.onResume).not.toHaveBeenCalled();
  });

  it("uses a reconnect duplicate's qid even when the history card has none", () => {
    const c = context(row({ ...card, qid: undefined }, card));
    answerQuestion(c, "call", "late", null, false, "obsolete");
    expect(c.socketsRef.current.b?.send).not.toHaveBeenCalled();
    answerQuestion(c, "call", "", null, true);
    const send = vi.mocked(c.socketsRef.current.b!.send);
    expect(JSON.parse(String(send.mock.calls[0][0]))).toMatchObject({ qid: "local", question_id: "call", skip: true });
  });

  it.each([false, true])("sends both ids for single and multi answers (multi=%s)", multi => {
    const blocks = applyBlock([], { event: "user.question", id: "call", qid: "local", questions: multi ? [card, card] : [] });
    const c = context(row(...blocks));
    const answers = [{ answer: "A", skip: false, option_index: null }, { answer: "", skip: true, option_index: null }];
    answerQuestion(c, "call", multi ? JSON.stringify(answers) : "A", null, false);
    const send = vi.mocked(c.socketsRef.current.b!.send);
    expect(JSON.parse(String(send.mock.calls[0][0]))).toMatchObject({ type: "user_answer", qid: "local", question_id: "call",
      ...(multi ? { multi: true, answers } : { answer: "A" }) });
  });
});
