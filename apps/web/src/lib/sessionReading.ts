/** A viewport bookmark and a separate, confirmed end of the visible reply.
 * Only identities, lengths and geometry are persisted. Never store prose. */
export interface ReadingPoint {
  messageId: string;
  turnId?: string;
  role?: "user" | "assistant" | "system";
  block?: number | null;
  /** Row top relative to the viewport, also used by task return. */
  offset: number;
  blockOffset?: number;
  /** Rendered text length at the end of a partially streamed block. */
  chars?: number;
}

export interface ReadingAnchor extends ReadingPoint {
  atBottom?: boolean;
  lastSeen?: ReadingPoint;
  updatedAt: number;
}

const memory = new Map<string, ReadingAnchor>();
const KEY = "ginno.reading.v1:";
const DURABLE = "ginno.reading.progress.v1";
const MAX_ENTRIES = 200;

function storage(): Storage | null {
  try { return typeof sessionStorage === "undefined" ? null : sessionStorage; }
  catch { return null; }
}

function validPoint(point: ReadingPoint) {
  return point && typeof point.messageId === "string" && Number.isFinite(point.offset) &&
    (point.blockOffset == null || Number.isFinite(point.blockOffset)) &&
    (point.block == null || Number.isSafeInteger(point.block)) &&
    (point.chars == null || Number.isSafeInteger(point.chars));
}

function durable(): Map<string, ReadingAnchor> {
  try {
    const entries = JSON.parse(localStorage.getItem(DURABLE) ?? "[]");
    return new Map(entries.slice(-MAX_ENTRIES));
  } catch { return new Map(); }
}

// The hot scroll path only writes a tiny per-window bookmark. Flush to the
// bounded cross-restart list after a dwell, on leaving the chat or on pagehide.
export function persistReadingAnchor(sid: string): void {
  const value = memory.get(sid);
  if (!value) return;
  try {
    const entries = durable();
    if ((entries.get(sid)?.updatedAt ?? 0) > value.updatedAt) return;
    entries.delete(sid);
    entries.set(sid, value);
    localStorage.setItem(DURABLE, JSON.stringify([...entries].slice(-MAX_ENTRIES)));
  } catch { /* private window or quota */ }
}

export function saveReadingAnchor(sid: string, pos: Omit<ReadingAnchor, "updatedAt">): void {
  if (!sid) return;
  const value = { ...pos, updatedAt: Date.now() };
  memory.delete(sid);
  memory.set(sid, value);
  if (memory.size > MAX_ENTRIES) {
    const oldest = memory.keys().next().value;
    if (oldest) { memory.delete(oldest); try { storage()?.removeItem(KEY + oldest); } catch { /* ignore */ } }
  }
  try { storage()?.setItem(KEY + sid, JSON.stringify(value)); } catch { /* quota: memory copy still works */ }
}

export function getReadingAnchor(sid: string): ReadingAnchor | undefined {
  if (!sid) return undefined;
  const cached = memory.get(sid);
  if (cached) return cached;
  try {
    const raw = storage()?.getItem(KEY + sid);
    const parsed: ReadingAnchor | undefined = raw ? JSON.parse(raw) : durable().get(sid);
    if (!parsed || !validPoint(parsed) || (parsed.lastSeen && !validPoint(parsed.lastSeen))) return undefined;
    memory.set(sid, parsed);
    return parsed;
  } catch { return undefined; }
}

export function clearReadingAnchor(sid: string): void {
  memory.delete(sid);
  try { storage()?.removeItem(KEY + sid); } catch { /* ignore */ }
  try {
    const entries = durable();
    if (entries.delete(sid)) localStorage.setItem(DURABLE, JSON.stringify([...entries]));
  } catch { /* ignore */ }
}
