import { resolveRelayNotice } from "@/lib/notice";
import type { Block } from "../blocks/types";
import { parseWorkerQuestions } from "../blocks/workerQuestion";
import type { ChatMsg } from "../streamCore";
import type { EngineCtx } from "./ctx";

export interface RelayResolution {
  worker_sid: string;
  source_qid: string;
  subscriber_qid?: string;
  tool_call_id?: string;
  outcome: "answered" | "skipped" | "cancelled";
  resolved_at: number;
  closed_row?: { subscriber_qid: string; tool_call_id: string; index: number };
}

export type RelayIndex = Map<string, RelayResolution>;
const key = (worker: string, qid: string) => JSON.stringify([worker, qid]);
const nonempty = (v: unknown): v is string => typeof v === "string" && !!v.trim();

function valid(value: unknown): value is RelayResolution {
  const r = value as Partial<RelayResolution> | null;
  return !!r && nonempty(r.worker_sid) && nonempty(r.source_qid) && Number.isFinite(r.resolved_at) &&
    (r.outcome === "answered" || r.outcome === "skipped" || r.outcome === "cancelled") &&
    (r.subscriber_qid == null || nonempty(r.subscriber_qid)) && (r.tool_call_id == null || nonempty(r.tool_call_id));
}

export function resolvedSource(ctx: EngineCtx, sid: string, worker: string, qid: string) {
  return ctx.historyRef?.current.get(sid)?.relay?.has(key(worker, qid));
}

// The first terminal outcome wins. A later binding may add identity to a source-only event.
function remember(ctx: EngineCtx, sid: string, value: unknown) {
  if (!valid(value)) return false;
  const state = ctx.historyRef.current.get(sid) ?? {};
  ctx.historyRef.current.set(sid, state);
  const index = state.relay ??= new Map<string, RelayResolution>();
  const { worker_sid, source_qid, resolved_at, outcome } = value;
  const k = key(worker_sid, source_qid);
  const old = index.get(k);
  if (old && (old.outcome !== outcome ||
      (old.subscriber_qid && value.subscriber_qid && old.subscriber_qid !== value.subscriber_qid) ||
      (old.tool_call_id && value.tool_call_id && old.tool_call_id !== value.tool_call_id))) return false;
  const subscriber_qid = old?.subscriber_qid || value.subscriber_qid;
  const tool_call_id = old?.tool_call_id || value.tool_call_id;
  const row = value.closed_row;
  const closed_row = old?.closed_row ?? (row && nonempty(row.subscriber_qid) && nonempty(row.tool_call_id) &&
    Number.isSafeInteger(row.index) && row.index >= 0 ? row : undefined);
  if (old && old.subscriber_qid === subscriber_qid && old.tool_call_id === tool_call_id && old.closed_row === closed_row) return false;
  index.set(k, { worker_sid, source_qid, outcome, resolved_at: old?.resolved_at ?? resolved_at, subscriber_qid, tool_call_id, closed_row });
  resolveRelayNotice(sid, worker_sid, source_qid, (n) =>
    ctx.i18nRef.current.tr("worker.questionNotice", { title: "…", n }));
  return true;
}

// Both identifiers veto a mismatch. A legacy card without qid still needs an exact call id.
export function resolvedCopy(index: RelayIndex | undefined, id: unknown, qid: unknown) {
  if (!index) return;
  for (const r of index.values()) {
    if (r.subscriber_qid && qid && r.subscriber_qid !== qid) continue;
    if (r.tool_call_id && id && r.tool_call_id !== id) continue;
    if ((r.subscriber_qid && r.subscriber_qid === qid) || (r.tool_call_id && r.tool_call_id === id)) return r;
  }
}

export function relayEnvelope(index: RelayIndex | undefined, text: string) {
  if (!index?.size || !text.includes("<ginno_worker_question")) return {};
  const matches = parseWorkerQuestions(text).items.flatMap(it => index.get(key(it.worker, it.qid)) ?? []);
  return matches.length ? { relay_resolutions: matches } : {};
}

function project(index: RelayIndex, b: Block): Block {
  if (b.kind === "question") {
    const r = resolvedCopy(index, b.id, b.qid);
    if (!r && b.status === "pending" && b.multi && b.questions) {
      let closedRows = b.closedRows;
      for (const { closed_row: row, outcome } of index.values()) {
        if (row && row.subscriber_qid === b.qid && row.tool_call_id === b.id &&
            row.index < b.questions.length && !closedRows?.[row.index]) {
          closedRows = { ...closedRows, [row.index]: outcome };
        }
      }
      return closedRows === b.closedRows ? b : { ...b, closedRows };
    }
    if (!r || (b.status === "resolved" && b.relayOutcome === r.outcome)) return b;
    // Preserve an authoritative mapped answer, without inferring any choice from the outcome.
    if (r.outcome === "answered" && b.resolved_elsewhere && b.status === "answered" &&
        (b.answer || b.questions?.some(q => q.answer))) return b;
    return { ...b, status: "resolved", relayOutcome: r.outcome, answer: undefined, optionIndex: undefined };
  }
  if (b.kind === "text" || b.kind === "steer") {
    const { relay_resolutions } = relayEnvelope(index, b.text);
    if (relay_resolutions && (b.relay_resolutions?.length !== relay_resolutions.length ||
        relay_resolutions.some((r, i) => b.relay_resolutions?.[i] !== r))) return { ...b, relay_resolutions };
  }
  return b;
}

function projectRows(index: RelayIndex, rows: ChatMsg[]) {
  return rows.map(row => {
    const blocks = row.blocks.map(b => project(index, b));
    return blocks.some((b, i) => b !== row.blocks[i]) ? { ...row, blocks } : row;
  });
}

export function onQuestionResolved(ctx: EngineCtx, sid: string, ev: unknown) {
  if (!remember(ctx, sid, ev)) return;
  projectLiveRelay(ctx, sid);
}

export function projectLiveRelay(ctx: EngineCtx, sid: string) {
  if (!ctx.historyRef?.current.get(sid)?.relay?.size) return;
  const rows = ctx.storeRef.current[sid];
  const index = ctx.historyRef.current.get(sid)?.relay;
  if (rows && index) ctx.storeRef.current[sid] = projectRows(index, rows);
}

// Index all envelopes first: history pages and live rows need not arrive in transcript order.
export function reconcileRelayHistory(ctx: EngineCtx, sid: string, rows: ChatMsg[], live: ChatMsg[]) {
  for (const row of rows) for (const b of row.blocks) {
    if ((b.kind === "text" || b.kind === "steer") && Array.isArray(b.relay_resolutions)) {
      for (const r of b.relay_resolutions) remember(ctx, sid, r);
    }
  }
  const index = ctx.historyRef.current.get(sid)?.relay;
  if (!index?.size) return { rows, live };
  const existing = ctx.storeRef.current[sid];
  if (existing) ctx.storeRef.current[sid] = projectRows(index, existing);
  return { rows: projectRows(index, rows), live: projectRows(index, live) };
}
