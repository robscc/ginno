import { mergeContextActivity, updateToolDisclosure } from "@/lib/contextActivity";
import { getSessionHistoryPage, type HistoryPage, type HistoryResult, type HistoryTarget } from "@/lib/api/sessions";
import type { Block } from "../blocks/types";
import type { ChatMsg } from "../streamCore";
import { reconcileRelayHistory, type RelayIndex } from "./relayQuestions";
import { mapHistory } from "./connect";
import type { EngineCtx } from "./ctx";

type HistoryAction = "latest" | "older" | "target";

type HistoryFailure =
  | { kind: "http"; status: number }
  | { kind: "connection" }
  | { kind: "invalidResponse" };

type InitialHistoryStatus = { kind: "loading" } | { kind: "failed"; error: HistoryFailure };
type ReadyStatus = { kind: "ready"; tail?: "checking" | "reading" | "failed" | "recovered" };
export type HistoryLoadStatus = InitialHistoryStatus | ReadyStatus;

export const HISTORY_LOADING: InitialHistoryStatus = { kind: "loading" };
export const HISTORY_READY: HistoryLoadStatus = { kind: "ready" };

export function historyFailure(error: unknown): HistoryFailure {
  if (error instanceof Error && "ginnoStatus" in error && typeof error.ginnoStatus === "number") {
    return { kind: "http", status: error.ginnoStatus };
  }
  return { kind: error instanceof TypeError ? "connection" : "invalidResponse" };
}

export interface HistoryState {
  // The last accepted snapshot and a newer heartbeat must stay distinct.
  checkpoint?: string;
  observedCheckpoint?: string;
  tailStatus?: ReadyStatus;
  relay?: RelayIndex;
  page?: HistoryPage;
  pending?: Promise<unknown>;
  /** Bursts of completion hints during a read need only one trailing refresh. */
  refresh?: { again: boolean; ended?: boolean };
  initial?: InitialHistoryStatus;
  refreshAfterInitial?: boolean;
}

export interface HistoryReadOptions {
  indexRevision?: string;
  signal?: AbortSignal;
  accept?: (page: HistoryPage) => boolean;
}

function isHistoryRow(row: HistoryResult["messages"][number]): boolean {
  return Boolean(row && typeof row.id === "string" && ["user", "assistant", "system"].includes(row.role) &&
    Array.isArray(row.blocks) && row.blocks.every((block) => block && typeof block.kind === "string"));
}

function validateHistory(response: HistoryResult & { page: HistoryPage }, action: HistoryAction, prior?: HistoryPage) {
  const page = response?.page;
  const mode = page?.mode;
  const validMode = mode === "replace" || (mode === "refresh" && action === "latest" && prior?.tail) ||
    (mode === "prepend" && action !== "latest" && prior?.before) || (mode === "locate" && action === "target");
  if (response?.ok !== true || !Array.isArray(response.messages) || !response.messages.every(isHistoryRow) ||
    !page || !validMode || typeof page.revision !== "string" ||
    ![page.tail, page.before, page.coverage].every((cursor) => cursor === null || typeof cursor === "string") ||
    !(page.notice === null || isHistoryRow(page.notice)) ||
    !(page.target === null || (page.target && typeof page.target.id === "string" &&
      (page.target.block === null || Number.isInteger(page.target.block))))) {
    throw new Error("Invalid session history response");
  }
}

/** Serialize reads and their commits per session. A late older page must not
 * prepend onto a replacement checkpoint accepted by a reconnect. */
export function readHistory(
  ctx: EngineCtx,
  sid: string,
  action: HistoryAction,
  commit: (rows: ChatMsg[], live: ChatMsg[]) => void,
  target?: string,
  { indexRevision, signal, accept }: HistoryReadOptions = {},
): Promise<HistoryTarget | null> {
  let entry = ctx.historyRef.current.get(sid);
  if (!entry) ctx.historyRef.current.set(sid, entry = {});
  const state = entry;
  const epoch = ctx.resourceEpochRef.current[sid] ?? 0;
  const controller = new AbortController();
  const controllers = ctx.readControllersRef.current[sid] ?? (ctx.readControllersRef.current[sid] = new Set());
  controllers.add(controller);
  const abortExternal = () => controller.abort();
  if (signal?.aborted) controller.abort();
  else signal?.addEventListener("abort", abortExternal, { once: true });
  const requestSignal = controller.signal;
  const stale = () =>
    requestSignal.aborted || (ctx.resourceEpochRef.current[sid] ?? 0) !== epoch ||
    ctx.historyRef.current.get(sid) !== state;
  const work = (state.pending ?? Promise.resolve()).then(async () => {
    if (stale()) return null;
    const prior = state.page;
    const current = ctx.storeRef.current[sid] ?? [];
    if (target && (!indexRevision || prior?.revision === indexRevision) &&
        current.some((row) => row.id === target)) return { id: target, block: null };
    if (action === "older" && !prior?.before) return null;
    let response;
    let timedOut = false;
    const timeout = action === "latest" && prior ? setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 15000) : undefined;
    try {
      response = await getSessionHistoryPage(sid, {
        before: action === "latest" ? null : prior?.before,
        refresh: action === "latest" ? prior?.tail : null,
        revision: prior?.revision,
        coverage: prior?.coverage,
        target,
      }, requestSignal);
    } catch (error) {
      // Sleep/evict/purge aborts are expected: a late response must not mark
      // the freshly released history as failed or write stale rows back.
      if (timedOut) throw new TypeError("History read timed out");
      if (stale()) return null;
      throw error;
    } finally {
      clearTimeout(timeout);
    }
    if (stale()) return null;
    validateHistory(response, action, prior);
    if (accept && !accept(response.page)) return null;
    mergeContextActivity(sid, response.context_activity);
    updateToolDisclosure(sid, response.tool_disclosure);
    const page = response.page;
    if (page.mode === "locate") return page.target;
    const existing = ctx.storeRef.current[sid] ?? [];
    const noticeId = prior?.notice?.id;
    const saved = existing.filter((row) => row.history && row.id !== noticeId);
    const incoming = mapHistory(ctx, {
      ...response,
      last_error: page.mode === "prepend" ? null : response.last_error,
    }).map((row) => ({ ...row, history: true }));
    const notice = page.notice ? mapHistory(ctx, { messages: [page.notice] })[0] : undefined;
    const live = existing.filter((row) => !row.history && row.id !== page.notice?.id);
    let rows: ChatMsg[] = incoming;
    if (page.mode === "prepend") {
      rows = [...incoming, ...saved];
    } else if (page.mode === "refresh" && prior?.tail) {
      const tailId = prior.tail.slice(0, prior.tail.lastIndexOf(":"));
      const boundary = saved.findIndex((row) => row.id === tailId);
      if (boundary > 0) {
        rows = [...saved.slice(0, boundary), ...incoming];
        page.before = prior.before;
        page.coverage = prior.coverage;
      }
    }
    if (notice) rows = [{ ...notice, history: true }, ...rows];
    if (action !== "latest") {
      const liveId = ctx.liveBySessionRef.current[sid];
      const active = liveId && existing.find((row) => row.id === liveId);
      if (active) {
        const activeIndex = rows.findIndex((row) => row.id === liveId);
        if (activeIndex >= 0) rows[activeIndex] = { ...active, history: true };
        else if (!live.some((row) => row.id === liveId)) live.push({ ...active, history: false });
      }
    }
    if (action === "latest") {
      state.checkpoint = page.checkpoint;
      delete state.observedCheckpoint;
    }
    state.page = page;
    const reconciled = reconcileRelayHistory(ctx, sid, rows, live);
    commit(reconciled.rows, reconciled.live);
    ctx.noteHistoryCommitted(sid);
    return page.target;
  });
  state.pending = work.catch(() => {});
  const cleanup = () => {
    controllers.delete(controller);
    if (!controllers.size && ctx.readControllersRef.current[sid] === controllers) {
      delete ctx.readControllersRef.current[sid];
    }
    signal?.removeEventListener("abort", abortExternal);
  };
  void work.then(cleanup, cleanup);
  return work;
}

/** Keep ephemeral rows and a live turn when a reader fetches older history. */
export function appendLiveHistory(rows: ChatMsg[], current: ChatMsg[]): ChatMsg[] {
  const ids = new Set(rows.map((row) => row.id));
  // Live wake-ups are separate rows. A checkpoint may already contain the
  // reply but not its receipt. Anchor only by the exact synthetic turn ID.
  const pending = new Map(current.filter(row => !ids.has(row.id) && row.role === "system" &&
    row.id.endsWith("-task-events") && row.blocks.length > 0 && row.blocks.every(b => b.kind === "task_event"))
    .map(row => [row.id, row]));
  const ordered = pending.size ? rows.flatMap(row => {
    if (!row.turnId || row.role !== "assistant" || row.teamReply) return [row];
    const receipt = pending.get(`${row.turnId}-task-events`);
    if (!receipt || ids.has(receipt.id)) return [row];
    ids.add(receipt.id);
    const matched = matchingPrefix(receipt.blocks, row.blocks);
    if (matched === receipt.blocks.length) return [row];
    if (matched) return [{ ...row, blocks: [...receipt.blocks, ...row.blocks.slice(matched)] }];
    return [receipt, row];
  }) : rows;
  const plazaTurns = new Set(rows.filter((r) => r.teamDelivery && r.turnId).map((r) => r.turnId));
  return [...ordered, ...current.filter((row) => !ids.has(row.id) &&
    !(row.role === "user" && plazaTurns.has(row.turnId)))];
}

/** A visible live bubble may have a temporary ID. Only retire it after a
 * settled background read confirms the same role and turn. Never retire a
 * pending send, failed delivery, or a bubble belonging to a successor turn. */
export function mergeSettledHistory(saved: ChatMsg[], local: ChatMsg[], activeId?: string | null): ChatMsg[] {
  // A persisted error card is not confirmation of the interrupted reply.
  const key = (row: ChatMsg) => `${row.error ? "error" : row.role}:${row.turnId}`;
  const confirmed = new Map<string, number>();
  saved.forEach((row, index) => {
    if (row.turnId && !row.teamReply) confirmed.set(key(row), index);
  });
  const rows = saved.slice();
  const interrupted = new Map<string, ChatMsg>();
  const pending = local.filter(row => {
    if (row.role === "user" && row.failReason === "unconfirmed" && row.turnId && confirmed.has(key(row))) return false;
    if (row.status || row.id === activeId || !row.turnId || row.role === "system") return true;
    const index = confirmed.get(key(row));
    if (index === undefined) {
      if (row.failed && confirmed.has(`error:${row.turnId}`)) {
        interrupted.set(row.turnId, row);
        return false;
      }
      return !row.history;
    }
    if (row.error) {
      const card = rows[index];
      rows[index] = { ...card, sendPayload: row.sendPayload ?? card.sendPayload };
    } else if (row.role === "assistant") rows[index] = retainLocalDelivery(rows[index], row);
    return false;
  });
  const protectedIds = new Set(pending.map(r => r.id));
  const visible = rows.filter(r => !protectedIds.has(r.id));
  if (!interrupted.size) return appendLiveHistory(visible, pending);
  return appendLiveHistory(visible.flatMap(row => {
    const partial = row.error && row.turnId && interrupted.get(row.turnId);
    return partial ? [partial, row] : [row];
  }), pending);
}

function matchingPrefix(receipts: Block[], blocks: Block[]) {
  let count = 0;
  for (const receipt of receipts) {
    const block = blocks[count];
    if (receipt.kind !== "task_event" || block?.kind !== "task_event" ||
        receipt.taskId !== block.taskId || receipt.ev !== block.ev) break;
    count++;
  }
  return count;
}

// An adopted stream starts with turn_meta or prose. Keep the checkpoint's
// opening receipts when the stream has the more complete delivery. Match
// only the prefix so repeated watch events inside the reply stay in place.
function withWakeReceipts(saved: ChatMsg, live: ChatMsg): Block[] {
  let count = 0;
  for (const block of saved.blocks) {
    if (block.kind !== "task_event" || block.ev === "lastwords") break;
    count++;
  }
  if (!count) return live.blocks;
  const prefix = saved.blocks.slice(0, count);
  return [...prefix, ...live.blocks.slice(matchingPrefix(prefix, live.blocks))];
}

/** A checkpoint may still contain only a prefix when the turn has ended.
 * Compare within a confirmed turn only. Keep the server ID for paging. */
function retainLocalDelivery(saved: ChatMsg, local: ChatMsg): ChatMsg {
  const text = (row: ChatMsg) => row.blocks.map(b => b.kind === "text" ? b.text : "").join("");
  const persisted = text(saved);
  const streamed = text(local);
  const behind = streamed.length > persisted.length && streamed.startsWith(persisted);
  const base = behind ? local : saved;
  const other = behind ? saved : local;
  const missing = missingReferences(base, other);
  if (!behind && !missing.length && !local.failed && !local.stopped) return saved;
  return { ...saved, ...base, id: saved.id, history: true, failed: local.failed, stopped: local.stopped,
    blocks: [...(behind ? withWakeReceipts(saved, local) : base.blocks), ...missing] };
}

function referenceKey(b: Block) {
  return (b.kind === "file" || b.kind === "image") && b.fileId ? `${b.kind}:${b.fileId}` : undefined;
}

function missingReferences(base: ChatMsg, other: ChatMsg) {
  const ids = new Set(base.blocks.map(referenceKey));
  return other.blocks.filter(b => {
    const key = referenceKey(b);
    return key && !ids.has(key);
  });
}

export function adoptLiveDelivery(saved: ChatMsg, active: ChatMsg): ChatMsg {
  const missing = missingReferences(active, saved);
  const blocks = withWakeReceipts(saved, active);
  return { ...saved, ...active, id: saved.id, history: true,
    blocks: missing.length ? [...blocks, ...missing] : blocks };
}

function liveBlockKey(block: Block): string | undefined {
  switch (block.kind) {
    case "tool":
    case "question":
      return block.id ? `call:${block.id}` : undefined;
    case "text":
    case "reasoning_summary":
      return block.requestId ? `${block.kind}:${block.requestId}` : undefined;
    case "llm_call":
      return `llm:${block.reqId}:${block.attempt}`;
    case "turn_meta":
      return "turn_meta";
    default:
      return referenceKey(block);
  }
}

/** Join a checkpoint prefix to events received while that checkpoint was loading. */
export function mergeLiveTurn(saved: ChatMsg, live: ChatMsg): ChatMsg {
  const blocks = saved.blocks.slice();
  const positions = new Map<string, number>();
  blocks.forEach((block, index) => {
    const key = liveBlockKey(block);
    if (key) positions.set(key, index);
  });
  // Match occurrences, since a single task can fire the same watch more than once.
  const savedReceipts = new Map<string, number>();
  const receiptKey = (b: Extract<Block, { kind: "task_event" }>) => `${b.taskId}:${b.ev}`;
  for (const b of saved.blocks) {
    if (b.kind === "task_event") {
      const key = receiptKey(b);
      savedReceipts.set(key, (savedReceipts.get(key) ?? 0) + 1);
    }
  }
  for (const [offset, block] of live.blocks.entries()) {
    // Re-adopted history includes checkpoint text without request IDs. Only
    // skip a matching slot, so a later identical live sentence still survives.
    const savedBlock = saved.blocks[offset];
    if (live.history && block.kind === "text" && !block.requestId &&
        savedBlock?.kind === "text" && !savedBlock.requestId && savedBlock.text === block.text) continue;
    if (block.kind === "task_event") {
      const key = receiptKey(block);
      const remaining = savedReceipts.get(key) ?? 0;
      if (remaining) {
        savedReceipts.set(key, remaining - 1);
        continue;
      }
    }
    const key = liveBlockKey(block);
    const index = key === undefined ? undefined : positions.get(key);
    const prior = index === undefined ? undefined : blocks[index];
    if (index === undefined || !prior) {
      if (key) positions.set(key, blocks.length);
      blocks.push(block);
    } else if (block.kind === "tool" && prior.kind === "tool") {
      if (!block.pending || prior.pending) blocks[index] = { ...prior, ...block };
    } else if (block.kind === "question") {
      if (prior.kind !== "question" || prior.status === "pending") blocks[index] = block;
    } else if (block.kind === "text" && prior.kind === "text") {
      if (block.text.startsWith(prior.text)) blocks[index] = block;
      else if (!prior.text.startsWith(block.text)) blocks.push(block);
    } else if (prior.kind !== "question") {
      blocks[index] = block;
    }
  }
  return { ...saved, agentId: saved.agentId ?? live.agentId, blocks };
}
