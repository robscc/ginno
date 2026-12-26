/** Per-session reading anchors survive session switches and cold eviction.
 *  Only a message id + viewport offset is stored (never message content). */
export interface ReadingAnchor {
  messageId: string;
  block?: number | null;
  /** anchor row's top minus the scroll container's top */
  offset: number;
  atBottom?: boolean;
  updatedAt: number;
}

const memory = new Map<string, ReadingAnchor>();
const KEY = "ginno.reading.v1:";
const MAX_ENTRIES = 200;

function storage(): Storage | null {
  try { return typeof sessionStorage === "undefined" ? null : sessionStorage; }
  catch { return null; }
}

export function saveReadingAnchor(sid: string, pos: Omit<ReadingAnchor, "updatedAt">): void {
  if (!sid) return;
  const value = { ...pos, updatedAt: Date.now() };
  memory.set(sid, value);
  if (memory.size > MAX_ENTRIES) {
    const oldest = [...memory.entries()].sort((a, b) => a[1].updatedAt - b[1].updatedAt)[0];
    if (oldest) { memory.delete(oldest[0]); try { storage()?.removeItem(KEY + oldest[0]); } catch { /* ignore */ } }
  }
  try { storage()?.setItem(KEY + sid, JSON.stringify(value)); } catch { /* quota: memory copy still works */ }
}

export function getReadingAnchor(sid: string): ReadingAnchor | undefined {
  if (!sid) return undefined;
  const cached = memory.get(sid);
  if (cached) return cached;
  try {
    const raw = storage()?.getItem(KEY + sid);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw) as ReadingAnchor;
    if (!parsed || typeof parsed.messageId !== "string" || typeof parsed.offset !== "number") return undefined;
    memory.set(sid, parsed);
    return parsed;
  } catch { return undefined; }
}

export function clearReadingAnchor(sid: string): void {
  memory.delete(sid);
  try { storage()?.removeItem(KEY + sid); } catch { /* ignore */ }
}
