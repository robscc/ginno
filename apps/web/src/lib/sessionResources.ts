/**
 * Frontend session resource manager (07A–07F).
 *
 * Two budgets are intentionally independent:
 *  - memory: cached message rows (ordinary idle LRU = 8 sessions, 32 MiB total)
 *  - connection: per-session WebSocket (ordinary idle sessions sleep after 60s)
 *
 * Pinned (unarchived), active, running and waiting sessions never take part in
 * the ordinary LRU and are never slept. Pinned sessions keep the latest 40
 * turns; older rows (and large re-fetchable tool bodies) are recycled locally
 * only — persistence is never modified.
 */
import type { SessionMeta } from "./types";
import type { ChatMsg } from "@/components/chat/streamCore";
import type { HistoryState } from "@/components/chat/engine/history";
import { clearDismissal } from "./recapDismissal";
import { clearReadingAnchor, getReadingAnchor, saveReadingAnchor, type ReadingAnchor } from "./sessionReading";

export const ORDINARY_LRU_LIMIT = 8;
export const MEMORY_BUDGET_BYTES = 32 * 1024 * 1024;
export const IDLE_SLEEP_MS = 60_000;
export const PINNED_KEEP_TURNS = 40;
export const WARM_CONCURRENCY = 2;
export const RECONNECT_DELAYS_MS = [1_000, 2_000, 4_000, 8_000, 16_000, 30_000] as const;
const TOOL_DETAIL_RECYCLE_CHARS = 4096;

export type ReadingPosition = ReadingAnchor;

export type MemoryProtection =
  | "draft" | "upload" | "failed" | "steer" | "unpersisted"
  | "pending-tool" | "approval" | "question" | "live";

export function pendingInteraction(block: ChatMsg["blocks"][number], tasks?: ReadonlySet<string>): boolean {
  if (block.kind === "tool") return block.pending || Boolean(block.backgroundTaskId &&
    (!tasks || tasks.has(block.backgroundTaskId)));
  return (block.kind === "question" || block.kind === "subagent_plan") && block.status === "pending";
}

export function protectedContent(rows: ChatMsg[], draft: {
  input?: string; attachments?: readonly unknown[]; files?: readonly { uploading?: boolean }[];
} | undefined, pendingUpload: boolean, steering: boolean, tasks?: ReadonlySet<string>): MemoryProtection[] {
  const reasons = new Set<MemoryProtection>();
  if (draft?.input || draft?.attachments?.length || draft?.files?.length) reasons.add("draft");
  if (pendingUpload || draft?.files?.some(f => f.uploading)) reasons.add("upload");
  if (steering) reasons.add("steer");
  for (const row of rows) {
    if (row.status === "sending" || row.status === "failed") reasons.add("failed");
    if (!row.history && row.role !== "system") reasons.add("unpersisted");
    for (const block of row.blocks) {
      if (pendingInteraction(block, tasks)) reasons.add(block.kind === "question" ? "question" : "pending-tool");
    }
  }
  return [...reasons];
}

export interface ResourceProbe {
  sessions(): SessionMeta[];
  messages(sid: string): ChatMsg[];
  history(sid: string): HistoryState | undefined;
  replaceMessages(sid: string, rows: ChatMsg[], reason: string): void;
  memoryProtections(sid: string): MemoryProtection[];
  connectionProtected(sid: string): boolean;
  openSocket(sid: string): void | Promise<unknown>;
  sleepSocket(sid: string, generation: number): void;
  abortPending(sid: string): void;
  warmHistory(sid: string): Promise<unknown> | void;
  isSocketOpen?(sid: string): boolean;
  purgeSession?(sid: string): void;
  notify?(event: { type: string; sid: string; detail?: unknown }): void;
}

interface SessionResource {
  generation: number;
  lastUsed: number;
  awake: boolean;
  purged: boolean;
  /** true when an ordinary idle session is only retained in the LRU */
  cached: boolean;
  socketOpen: boolean;
  sleepTimer?: ReturnType<typeof setTimeout>;
  retryTimer?: ReturnType<typeof setTimeout>;
  retryAttempt: number;
}

interface WarmJob { sid: string; connection: boolean; generation: number; ready?: Promise<unknown> | void }

const EMPTY_SESSIONS: SessionMeta[] = [];
const rowBytes = new WeakMap<object, number>();

/** Cheap deterministic estimate (UTF-16 string bytes + object overhead).
 *  Cached per immutable row object so GC passes never re-walk untouched rows. */
export function estimateRowBytes(row: ChatMsg): number {
  const cached = rowBytes.get(row);
  if (cached !== undefined) return cached;
  let bytes = 64;
  const walk = (value: unknown, depth: number): void => {
    if (value == null || depth > 6) return;
    if (typeof value === "string") { bytes += value.length * 2 + 8; return; }
    if (typeof value === "number" || typeof value === "boolean") { bytes += 8; return; }
    if (Array.isArray(value)) {
      bytes += 16;
      for (const item of value) walk(item, depth + 1);
      return;
    }
    if (typeof value === "object") {
      bytes += 24;
      for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
        bytes += key.length * 2;
        walk(item, depth + 1);
      }
    }
  };
  walk(row, 0);
  rowBytes.set(row, bytes);
  return bytes;
}

export function estimateMessagesBytes(rows: ChatMsg[]): number {
  let total = 0;
  for (const row of rows) total += estimateRowBytes(row);
  return total;
}

/** Recycle large re-fetchable tool bodies while keeping the row and its
 *  detail handle (clicking still fetches the authoritative body). */
export function recycleToolDetails(rows: ChatMsg[]): { rows: ChatMsg[]; changed: number } {
  let changed = 0;
  const out = rows.map((row) => {
    let rowChanged = false;
    const blocks = row.blocks.map((block) => {
      if (block.kind !== "tool" || !block.detail || block.content.length <= TOOL_DETAIL_RECYCLE_CHARS) return block;
      rowChanged = true;
      return { ...block, content: "" };
    });
    if (!rowChanged) return row;
    changed += 1;
    return { ...row, blocks };
  });
  return { rows: changed ? out : rows, changed };
}

/** Keep the newest N user turns plus the message range needed for the reading
 *  anchor. The engine adjusts history coverage when committing a trim. */
export function trimRowsForTurns(
  rows: ChatMsg[], keepTurns: number, anchorId?: string | null,
): { rows: ChatMsg[]; removed: number } {
  const userStarts: number[] = [];
  rows.forEach((row, index) => { if (row.role === "user") userStarts.push(index); });
  if (userStarts.length <= keepTurns) return { rows, removed: 0 };
  let start = userStarts[userStarts.length - keepTurns];
  const anchor = anchorId ? rows.findIndex((row) => row.id === anchorId) : -1;
  if (anchor >= 0 && anchor < start) start = anchor;
  const kept = rows.slice(start);
  return { rows: kept.length === rows.length ? rows : kept, removed: rows.length - kept.length };
}

function sessionArchived(session: SessionMeta): boolean {
  return Boolean(session.archived);
}

export class SessionResourceManager {
  private readonly probe: ResourceProbe;
  private readonly states = new Map<string, SessionResource>();
  private activeId: string | null = null;
  private knownSessions: SessionMeta[] = EMPTY_SESSIONS;
  private warmQueue: WarmJob[] = [];
  private readonly warming = new Map<string, WarmJob>();
  private readonly byId = new Map<string, SessionMeta>();
  private warmTimer?: ReturnType<typeof setTimeout>;
  private reconnectQueue: string[] = [];
  private reconnectRunning = 0;

  private destroyed = false;

  constructor(probe: ResourceProbe) {
    this.probe = probe;
  }

  get generation(): (sid: string) => number {
    return (sid) => this.state(sid).generation;
  }

  isCurrent(sid: string, generation: number): boolean {
    const state = this.states.get(sid);
    return !this.destroyed && !state?.purged && state?.generation === generation;
  }

  isAsleep(sid: string): boolean {
    const state = this.states.get(sid);
    return Boolean(state && !state.purged && !state.awake);
  }

  isPurged(sid: string): boolean {
    return Boolean(this.states.get(sid)?.purged);
  }

  private state(sid: string): SessionResource {
    let state = this.states.get(sid);
    if (!state) {
      state = { generation: 0, lastUsed: 0, awake: false, purged: false, cached: false,
        socketOpen: false, retryAttempt: 0 };
      this.states.set(sid, state);
    }
    return state;
  }

  private session(sid: string): SessionMeta | undefined {
    return this.byId.get(sid);
  }

  hasSession(sid: string): boolean {
    return this.byId.has(sid);
  }

  isPinned(sid: string): boolean {
    const session = this.session(sid);
    return Boolean(session?.pinned && !sessionArchived(session));
  }

  /** Active + unarchived pinned + running/waiting/compaction: never LRU, never slept. */
  isConnectionProtected(sid: string): boolean {
    if (sid === this.activeId) return true;
    if (this.isPinned(sid)) return true;
    return this.probe.connectionProtected(sid);
  }

  isMemoryProtected(sid: string): boolean {
    return this.probe.memoryProtections(sid).length > 0;
  }

  memoryProtections(sid: string): MemoryProtection[] {
    return this.probe.memoryProtections(sid);
  }

  // ── activity & scheduling ────────────────────────────────────────────────
  setActive(sid: string | null): void {
    if (this.activeId === sid) return;
    const previous = this.activeId;
    this.activeId = sid;
    if (previous && !this.isPurged(previous)) {
      this.touch(previous);
      this.trimPinned(previous);
      this.scheduleIdleSleep(previous);
    }
    if (sid) {
      const state = this.state(sid);
      this.cancelSleep(state);
      this.touch(sid);
      state.cached = true;
      if (!state.awake) this.requestWake(sid, { connection: true, history: false });
    }
    this.rebalance();
  }

  touch(sid: string, at = Date.now()): void {
    const state = this.state(sid);
    if (state.purged) return;
    state.lastUsed = at;
    state.cached = true;
  }

  /** A turn/event arrived on this session. Keeps protected sessions awake. */
  noteActivity(sid: string, at = Date.now()): void {
    const state = this.state(sid);
    if (state.purged) return;
    this.touch(sid, at);
    this.scheduleIdleSleep(sid);
    if (this.isConnectionProtected(sid) && !state.awake) {
      this.requestWake(sid, { connection: true, history: true });
    }
    this.rebalance();
  }

  /** Called after history commits or structural message changes (not deltas). */
  noteHistoryCommitted(sid: string): void {
    const state = this.state(sid);
    if (state.purged) return;
    this.touch(sid);
    this.scheduleIdleSleep(sid);
    if (this.isPinned(sid)) this.trimPinned(sid);
    this.rebalance();
  }

  private trimPinned(sid: string): void {
    if (!this.isPinned(sid) || this.activeId === sid || this.probe.connectionProtected(sid) ||
        this.isMemoryProtected(sid)) return;
    const rows = this.probe.messages(sid);
    if (!rows.length) return;
    const anchor = getReadingAnchor(sid)?.messageId;
    const trimmed = trimRowsForTurns(rows, PINNED_KEEP_TURNS, anchor);
    const recycled = recycleToolDetails(trimmed.rows);
    if (trimmed.removed > 0 || recycled.changed > 0) {
      this.probe.replaceMessages(sid, recycled.rows, "pinned-trim");
      this.probe.notify?.({ type: "trimmed", sid, detail: { removed: trimmed.removed, recycled: recycled.changed } });
    }
  }

  private cancelSleep(state: SessionResource): void {
    if (state.sleepTimer) { clearTimeout(state.sleepTimer); state.sleepTimer = undefined; }
  }

  private scheduleIdleSleep(sid: string): void {
    const state = this.state(sid);
    if (state.purged) return;
    this.cancelSleep(state);
    if (this.isConnectionProtected(sid)) return;
    if (!state.awake && !state.socketOpen) return;
    // Align the deadline with the latest activity: a socket frame arriving a
    // few ms after the switch must not make the timer fire just short of 60s.
    const delay = Math.max(0, IDLE_SLEEP_MS - (Date.now() - state.lastUsed));
    state.sleepTimer = setTimeout(() => {
      state.sleepTimer = undefined;
      this.maybeSleep(sid);
    }, delay);
  }

  /** Public for clock-driven tests; real timer fires after IDLE_SLEEP_MS. */
  maybeSleep(sid: string): boolean {
    const state = this.states.get(sid);
    if (!state || state.purged || !state.awake) return false;
    if (this.isConnectionProtected(sid)) return false;
    // Any event inside the 60s window refreshes the idle deadline.
    const idleFor = Date.now() - state.lastUsed;
    if (idleFor < IDLE_SLEEP_MS) {
      this.scheduleIdleSleep(sid);
      return false;
    }
    this.sleepSession(sid);
    return true;
  }

  private sleepSession(sid: string): void {
    const state = this.state(sid);
    this.cancelSleep(state);
    this.cancelRetry(state);
    state.generation += 1;
    state.awake = false;
    state.socketOpen = false;
    this.probe.abortPending(sid);
    this.probe.sleepSocket(sid, state.generation);
    this.probe.notify?.({ type: "sleep", sid });
  }

  // ── wake / warm / reconnect ──────────────────────────────────────────────
  /** Explicit user action (switch, send, reconnect button): wake synchronously. */
  userAwake(sid: string): void {
    const state = this.state(sid);
    if (state.purged) return;
    this.cancelSleep(state);
    this.cancelRetry(state);
    state.retryAttempt = 0;
    state.awake = true;
    state.cached = true;
    this.touch(sid);
    this.rebalance();
  }

  requestWake(sid: string, opts: { connection: boolean; history: boolean }): void {
    const state = this.state(sid);
    if (state.purged || this.destroyed) return;
    this.cancelSleep(state);
    this.cancelRetry(state);
    state.retryAttempt = 0;
    const wasAsleep = !state.awake;
    state.awake = true;
    state.cached = true;
    this.touch(sid);
    if (opts.connection && (wasAsleep || !state.socketOpen)) this.probe.openSocket(sid);
    if (opts.history) void this.probe.warmHistory(sid);
    this.scheduleIdleSleep(sid);
    this.rebalance();
  }

  noteSocketConnected(sid: string): void {
    const state = this.state(sid);
    if (this.destroyed || state.purged || !state.awake) return;
    state.socketOpen = true;
    state.awake = true;
    state.retryAttempt = 0;
    this.cancelRetry(state);
    this.touch(sid);
    this.scheduleIdleSleep(sid);
  }

  private cancelRetry(state: SessionResource): void {
    if (!state.retryTimer) return;
    clearTimeout(state.retryTimer);
    state.retryTimer = undefined;
    this.reconnectRunning--;
    this.pumpReconnect();
  }

  /** Abnormal socket close (NOT manual sleep). Reconnect with batched backoff. */
  noteDisconnect(sid: string): void {
    const state = this.state(sid);
    state.socketOpen = false;
    if (state.purged || !state.awake || this.isAsleep(sid)) return;
    if (!this.isConnectionProtected(sid)) {
      // The session became ordinary while disconnected: let the idle timer decide.
      this.scheduleIdleSleep(sid);
      return;
    }
    if (!this.reconnectQueue.includes(sid)) this.reconnectQueue.push(sid);
    this.pumpReconnect();
  }

  /** Sidecar restarted: reset backoff and retry every necessary session in batches of 2. */
  onTransportReset(): void {
    if (this.destroyed) return;

    for (const session of this.knownSessions) {
      const sid = session.id;
      if (this.isConnectionProtected(sid)) {
        const state = this.state(sid);
        state.socketOpen = this.probe.isSocketOpen?.(sid) ?? false;
        // A flapping activity channel must not postpone an imminent retry.
        if (!state.socketOpen && state.retryTimer && state.retryAttempt === 1) continue;
        this.cancelRetry(state);
        if (state.socketOpen) continue;
        state.retryAttempt = 0;
        if (!this.reconnectQueue.includes(sid)) this.reconnectQueue.push(sid);
      }
    }
    this.pumpReconnect();
  }

  private pumpReconnect(): void {
    if (this.destroyed) return;
    while (this.reconnectRunning < WARM_CONCURRENCY && this.reconnectQueue.length) {
      const sid = this.reconnectQueue.shift()!;
      const state = this.states.get(sid);
      if (!state || state.purged || !state.awake || state.socketOpen || state.retryTimer || !this.isConnectionProtected(sid)) continue;
      const delay = RECONNECT_DELAYS_MS[Math.min(state.retryAttempt, RECONNECT_DELAYS_MS.length - 1)];
      const generation = state.generation;
      state.retryAttempt += 1;
      this.reconnectRunning += 1;
      state.retryTimer = setTimeout(() => {
        state.retryTimer = undefined;
        const finish = () => { this.reconnectRunning--; this.pumpReconnect(); };
        if (this.isCurrent(sid, generation) && state.awake && !state.socketOpen && this.isConnectionProtected(sid)) {
          void Promise.resolve(this.probe.openSocket(sid)).then(finish, finish);
        } else finish();
      }, delay);
    }
  }

  /** Both list changes and startup use one lane per sid. Foreground visits
   * bypass this queue and own their own initial history read. */
  warmStart(activeId: string | null): void {
    if (this.warmTimer) clearTimeout(this.warmTimer);
    this.warmTimer = undefined;
    this.setActive(activeId);
    for (const { id } of this.knownSessions) {
      if (this.isPinned(id) && !this.state(id).awake) this.queueWarm(id, true);
    }
    // Ordinary history loads on first visit. The LRU only retains visited sessions.
    this.pumpWarm();
  }

  private queueWarm(sid: string, connection: boolean): void {
    if (sid === this.activeId) return;
    const state = this.state(sid);
    const running = this.warming.get(sid);
    if (running?.generation === state.generation) {
      // Promote a history-only job without scheduling another history read.
      if (connection && !running.connection) this.openWarmSocket(running);
      return;
    }
    const queued = this.warmQueue.find(job => job.sid === sid);
    if (queued) {
      queued.connection ||= connection;
      queued.generation = state.generation;
    } else this.warmQueue.push({ sid, connection, generation: state.generation });
  }

  private openWarmSocket(job: WarmJob): void {
    const state = this.state(job.sid);
    this.cancelSleep(state);
    state.awake = true;
    this.touch(job.sid);
    job.connection = true;
    job.ready = this.probe.openSocket(job.sid);
  }

  private pumpWarm(): void {
    if (this.destroyed) return;
    while (this.warming.size < WARM_CONCURRENCY) {
      const available = (job: WarmJob) => !this.warming.has(job.sid);
      let index = this.warmQueue.findIndex(job => job.connection && available(job));
      if (index < 0) index = this.warmQueue.findIndex(available);
      if (index < 0) return;
      const [job] = this.warmQueue.splice(index, 1);
      const { sid, generation } = job;
      if (sid === this.activeId || !this.isCurrent(sid, generation) || this.session(sid)?.archived ||
          (job.connection && !this.isPinned(sid))) continue;
      this.warming.set(sid, job);
      this.state(sid).cached = true;
      const run = async () => {
        if (job.connection) this.openWarmSocket(job);
        try { await this.probe.warmHistory(sid); }
        finally { await job.ready; }
      };
      void run().catch(() => {}).finally(() => {
        this.warming.delete(sid);
        this.pumpWarm();
      });
    }
  }

  // ── session list transitions (pin / unpin / archive / delete) ────────────
  onSessionsChanged(sessions: SessionMeta[]): void {
    const previous = new Map(this.byId);
    const nextIds = new Set(sessions.map((s) => s.id));
    this.knownSessions = sessions.length ? sessions : EMPTY_SESSIONS;
    this.byId.clear();
    for (const session of sessions) this.byId.set(session.id, session);
    // Deleted sessions: release everything and invalidate in-flight work.
    for (const id of [...this.states.keys()]) {
      if (!nextIds.has(id) && !this.isPurged(id)) this.purge(id);
    }
    for (const session of sessions) {
      const sid = session.id;
      const before = previous.get(sid);
      const wasPinned = Boolean(before?.pinned && !sessionArchived(before));
      const nowPinned = Boolean(session.pinned && !sessionArchived(session));
      const state = this.state(sid);
      state.purged = false;
      if (nowPinned && !wasPinned) {
        // Pin: wake immediately and leave the ordinary LRU.
        this.cancelSleep(state);
        state.cached = true;
        this.queueWarm(sid, true);
        this.trimPinned(sid);
      } else if (!nowPinned && wasPinned) {
        // Unpin: re-classify. Active stays awake; idle returns to ordinary pool.
        if (!this.isConnectionProtected(sid)) this.cancelRetry(state);
        if (sid !== this.activeId) this.scheduleIdleSleep(sid);
      }
      if (sessionArchived(session) && sid !== this.activeId && !this.probe.connectionProtected(sid)) {
        if (state.awake) {
          this.cancelSleep(state);
          // Archived idle sessions must not stay resident; a pending running
          // turn is still protected by connectionProtected above.
          this.sleepSession(sid);
        }
      }
    }
    // Allow warmStart to claim the foreground id before the first batch.
    if (previous.size && !this.warmTimer) this.pumpWarm();
    else if (this.warmQueue.length && !this.warmTimer) {
      this.warmTimer = setTimeout(() => { this.warmTimer = undefined; this.pumpWarm(); }, 0);
    }
    this.rebalance();
  }

  // ── memory budget / LRU ──────────────────────────────────────────────────
  private cachedSessions(): string[] {
    const ids: string[] = [];
    for (const [sid, state] of this.states) {
      if (state.purged || !state.cached) continue;
      if (this.probe.messages(sid).length) ids.push(sid);
    }
    return ids;
  }

  /** A protection can disappear without a frame (task or steering completion). */
  checkIdle(): void {
    if (this.destroyed) return;
    for (const [sid, state] of this.states) {
      if (!state.purged && state.awake && !state.sleepTimer && !this.isConnectionProtected(sid)) {
        this.scheduleIdleSleep(sid);
      }
    }
    this.rebalance();
  }

  /** Recompute only at discrete boundaries (switch, pin, commit, timer, delete). */
  rebalance(): void {
    if (this.destroyed) return;
    const cached = this.cachedSessions();
    const ordinary: Array<{ sid: string; lastUsed: number }> = [];
    let total = 0;
    for (const sid of cached) {
      total += estimateMessagesBytes(this.probe.messages(sid));
      if (!this.isConnectionProtected(sid) && !this.isMemoryProtected(sid)) {
        ordinary.push({ sid, lastUsed: this.states.get(sid)?.lastUsed ?? 0 });
      }
    }
    ordinary.sort((a, b) => a.lastUsed - b.lastUsed);
    let count = ordinary.length;
    const evict = (sid: string) => {
      const state = this.state(sid);
      const bytes = estimateMessagesBytes(this.probe.messages(sid));
      this.cancelRetry(state);
      state.generation += 1;
      this.probe.abortPending(sid);
      this.probe.replaceMessages(sid, [], "lru-evict");
      this.probe.sleepSocket(sid, state.generation);
      state.awake = false;
      state.socketOpen = false;
      state.cached = false;
      this.cancelSleep(state);
      total = Math.max(0, total - bytes);
      count -= 1;
      this.probe.notify?.({ type: "evict", sid, detail: { bytes } });
    };
    for (let i = ordinary.length - 1; i >= 0; i--) {
      if (this.session(ordinary[i].sid)?.archived) evict(ordinary.splice(i, 1)[0].sid);
    }
    while (ordinary.length && (count > ORDINARY_LRU_LIMIT || total > MEMORY_BUDGET_BYTES)) {
      evict(ordinary.shift()!.sid);
    }
    this.probe.notify?.({ type: "rebalance", sid: "", detail: { count, total } });
  }

  /** Introspection for diagnostics and deterministic tests. */
  snapshot(): {
    count: number; totalBytes: number; ordinary: string[]; pinned: string[]; asleep: string[];
    generations: Record<string, number>;
  } {
    const cached = this.cachedSessions();
    let total = 0;
    for (const sid of cached) total += estimateMessagesBytes(this.probe.messages(sid));
    const ordinary = cached.filter((sid) => !this.isConnectionProtected(sid) && !this.isMemoryProtected(sid));
    const pinned = this.knownSessions.filter((s) => s.pinned && !sessionArchived(s)).map((s) => s.id);
    const asleep = [...this.states].filter(([, st]) => !st.purged && !st.awake).map(([sid]) => sid);
    const generations: Record<string, number> = {};
    for (const [sid, st] of this.states) generations[sid] = st.generation;
    return { count: cached.length, totalBytes: total, ordinary, pinned, asleep, generations };
  }

  // ── reading anchors ──────────────────────────────────────────────────────
  saveReadingPosition(sid: string, pos: Omit<ReadingPosition, "updatedAt">): void {
    if (this.state(sid).purged) return;
    saveReadingAnchor(sid, pos);
  }

  getReadingPosition(sid: string): ReadingPosition | undefined {
    return getReadingAnchor(sid);
  }

  // ── purge / destroy ──────────────────────────────────────────────────────
  purge(sid: string): void {
    const state = this.state(sid);
    this.cancelSleep(state);
    this.cancelRetry(state);
    state.generation += 1;
    state.purged = true;
    state.awake = false;
    state.socketOpen = false;
    state.cached = false;
    this.warmQueue = this.warmQueue.filter((job) => job.sid !== sid);
    this.reconnectQueue = this.reconnectQueue.filter((id) => id !== sid);
    clearReadingAnchor(sid);
    clearDismissal(sid);
    this.probe.abortPending(sid);
    if (this.probe.purgeSession) this.probe.purgeSession(sid);
    else {
      this.probe.sleepSocket(sid, state.generation);
      this.probe.replaceMessages(sid, [], "purge");
    }
    this.probe.notify?.({ type: "purge", sid });
  }

  resume(): void { this.destroyed = false; }

  destroy(): void {
    this.destroyed = true;
    for (const [sid, state] of this.states) {
      this.cancelSleep(state);
      this.cancelRetry(state);
      if (state.awake || state.cached) this.sleepSession(sid);
    }
    if (this.warmTimer) clearTimeout(this.warmTimer);
    this.warmTimer = undefined;
    this.warmQueue = [];
    this.reconnectQueue = [];
  }
}
