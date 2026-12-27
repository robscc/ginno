"use client";

import { useCallback, useSyncExternalStore } from "react";
import type { ContextChange } from "./types";

export type ContextActivity = {
  id: string;
  kind: "tool_cleanup" | "folder_rules" | "memory" | "compaction" | "compaction_paused" | "role_tools" | "mcp_tools" | "tool_disclosure" | "cleared";
  /** cleared：/clear 清空上下文时移除的消息数与估算释放的 token。 */
  freed?: number;
  /** compaction_paused 的原因：failed/empty（摘要失败）或 ineffective（压不下来）。 */
  reason?: "failed" | "empty" | "ineffective";
  mode?: ToolDisclosureStatus["mode"];
  at?: number;
  count?: number;
  previous_count?: number | null;
  file?: string;
  historical?: boolean;
  outcome?: "saved" | "skipped" | "failed";
  detail?: string;
};

export type ToolDisclosureStatus = {
  mode: "full" | "deferred";
  available: number;
  bound: number;
  loaded: { name: string; source: string }[];
  turn_id: string;
  updated_at: number;
};

type State = { records: ContextActivity[]; seen: string[]; toolDisclosure?: ToolDisclosureStatus };
const LIMIT = 50;
const KINDS = new Set<ContextActivity["kind"]>(["tool_cleanup", "folder_rules", "memory", "compaction", "compaction_paused", "role_tools", "mcp_tools", "tool_disclosure", "cleared"]);
const EMPTY: State = { records: [], seen: [] };
const states = new Map<string, State>();
const listeners = new Map<string, Set<() => void>>();
const storageKey = (sid: string) => `ginno.context-activity.seen:${sid}`;

function readSeen(sid: string): string[] {
  try {
    const values: unknown = JSON.parse(localStorage.getItem(storageKey(sid)) || "[]");
    if (Array.isArray(values)) return values.filter((v): v is string => typeof v === "string").slice(-LIMIT);
  } catch { /* Private or unavailable storage. Keep the in-memory view. */ }
  return [];
}

function update(sid: string, state: State) {
  states.set(sid, state);
  listeners.get(sid)?.forEach((cb) => cb());
}

export function mergeContextActivity(sid: string, entries: readonly ContextActivity[] | undefined) {
  if (!Array.isArray(entries) || !entries.length) return;
  const state = states.get(sid) ?? { ...EMPTY, seen: readSeen(sid) };
  const byId = new Map(state.records.map((r) => [r.id, r]));
  for (const item of entries) {
    if (!item || typeof item.id !== "string" || !item.id || !KINDS.has(item.kind)) continue;
    if (item.at !== undefined && (!Number.isFinite(item.at) || Math.abs(item.at) > 8.64e12)) continue;
    const existing = byId.get(item.id);
    // Prefer the durable copy when a historical snapshot shares the live ID.
    if (!existing || (existing.historical && !item.historical)) byId.set(item.id, item);
  }
  const records = [...byId.values()];
  const hasCleanupEvent = records.some((r) => r.kind === "tool_cleanup" && !r.historical);
  const next = records.filter((r) => !(r.historical && hasCleanupEvent))
    .sort((a, b) => (a.at ?? 0) - (b.at ?? 0)).slice(-LIMIT);
  if (next.length !== state.records.length || next.some((row, i) => row !== state.records[i])) {
    update(sid, { ...state, records: next });
  }
}

export function updateToolDisclosure(sid: string, status: ToolDisclosureStatus | undefined) {
  if (!status || !["full", "deferred"].includes(status.mode) || !Number.isFinite(status.updated_at)
      || !Number.isSafeInteger(status.available) || !Number.isSafeInteger(status.bound)
      || status.available < 0 || status.bound < 0 || status.bound > status.available
      || !Array.isArray(status.loaded)) return;
  const state = states.get(sid) ?? { ...EMPTY, seen: readSeen(sid) };
  if (state.toolDisclosure && state.toolDisclosure.updated_at >= status.updated_at) return;
  update(sid, { ...state, toolDisclosure: status });
}

export function markContextActivityRead(sid: string, records: readonly ContextActivity[]) {
  const state = states.get(sid);
  if (!state) return;
  const seen = [...new Set([...state.seen, ...records.map((r) => r.id)])].slice(-LIMIT);
  update(sid, { ...state, seen });
  try { localStorage.setItem(storageKey(sid), JSON.stringify(seen)); } catch { /* in memory */ }
}

export function clearContextActivity(sid: string) {
  if (states.has(sid) || listeners.has(sid)) update(sid, EMPTY);
  try { localStorage.removeItem(storageKey(sid)); } catch { /* in memory */ }
}

export function useContextActivity(sid: string) {
  const subscribe = useCallback((callback: () => void) => {
    let set = listeners.get(sid);
    if (!set) listeners.set(sid, set = new Set());
    set.add(callback);
    const onStorage = (ev: StorageEvent) => {
      if (ev.key !== storageKey(sid)) return;
      const state = states.get(sid);
      if (state) update(sid, { ...state, seen: readSeen(sid) });
    };
    window.addEventListener("storage", onStorage);
    return () => {
      set.delete(callback);
      if (!set.size) listeners.delete(sid);
      window.removeEventListener("storage", onStorage);
    };
  }, [sid]);
  const getSnapshot = useCallback(() => states.get(sid) ?? EMPTY, [sid]);
  return useSyncExternalStore(subscribe, getSnapshot, () => EMPTY);
}

type Frame = { event: string; [key: string]: unknown };
type LocalizedChange = ContextChange & { i18n_key?: string; params?: Record<string, string | number> };
const LEGACY_GLOBAL = /^(?:Global long-term memory \(MEMORY\.md\) was updated\.|全局长期记忆（MEMORY\.md）已更新。)(?:\s+|$)/;

const LEGACY_ROLE_TOOLS = /^(?:Available tool count in your current role changed: |你在当前角色下的可用工具数量变化：)([0-9]{1,12}|None) → ([0-9]{1,12})[.。]$/;
const LEGACY_MCP_TOOLS = /^(?:MCP tools updated: |MCP 工具已更新：)([0-9]{1,12}) → ([0-9]{1,12})(?:\.| 个。)$/;

/** Manual compaction receipts from older runtimes carry only the outcome and text. */
export function recordCompactionReceipt(sid: string, ev: Frame): boolean {
  const outcome = ev.compaction_outcome;
  if (outcome !== "saved" && outcome !== "skipped" && outcome !== "failed") return false;
  if (Array.isArray(ev.activity)) {
    mergeContextActivity(sid, ev.activity);
  } else {
    const at = Date.now() / 1000;
    const turn = typeof ev.turn_id === "string" && ev.turn_id ? ev.turn_id : `${at}:${Math.random()}`;
    mergeContextActivity(sid, [{
      id: `compaction:${turn}`, kind: "compaction", at, outcome,
      detail: typeof ev.message === "string" ? ev.message : undefined,
    }]);
  }
  return true;
}

/** Route the new side channel and tolerate frames sent before it existed. */
export function recordContextFrame(sid: string, ev: Frame): LocalizedChange[] {
  updateToolDisclosure(sid, ev.tool_disclosure as ToolDisclosureStatus | undefined);
  const activity = ev.activity as ContextActivity[] | undefined;
  const incoming = Array.isArray(ev.changes) ? ev.changes as LocalizedChange[] : [];
  const hasActivity = Array.isArray(activity);
  if (hasActivity) mergeContextActivity(sid, activity);
  const at = Date.now() / 1000;
  const turn = typeof ev.turn_id === "string" ? ev.turn_id : `${at}:${Math.random()}`;
  if (ev.event === "context.microcompacted") {
    if (hasActivity) return [];
    const count = Number(ev.cleared_tool_outputs);
    if (count > 0) mergeContextActivity(sid, [{
      id: typeof ev.notice_id === "string" ? ev.notice_id : `microcompact:${turn}`,
      kind: "tool_cleanup", count, at,
    }]);
    return [];
  }
  if (ev.event === "context.compacted") {
    if (hasActivity) return [];
    const count = Number(ev.compacted_messages);
    if (Number.isSafeInteger(count) && count > 0) mergeContextActivity(sid, [{
      id: `compaction:${turn}`, kind: "compaction", count, at,
    }]);
    return [];
  }
  const visible: LocalizedChange[] = [];
  for (const change of incoming) {
    if (!change || change.section === "environment") continue;
    // Older runtimes put tool deltas in changes, even when activity is present.
    const kind = change.section === "agent" ? "role_tools" : change.section === "mcp" ? "mcp_tools" : null;
    const counts = kind && (kind === "role_tools" ? LEGACY_ROLE_TOOLS : LEGACY_MCP_TOOLS).exec(change.summary);
    if (kind && counts) {
      mergeContextActivity(sid, [{
        id: `world:${turn}:${kind}`, kind, at,
        previous_count: counts[1] === "None" ? null : Number(counts[1]), count: Number(counts[2]),
      }]);
      continue;
    }
    if (!hasActivity && change.section === "folder_rules") {
      mergeContextActivity(sid, [{ id: `world:${turn}:folder_rules`, kind: "folder_rules", at }]);
      continue;
    }
    if (!hasActivity && change.section === "memory" && LEGACY_GLOBAL.test(change.summary)) {
      mergeContextActivity(sid, [{ id: `world:${turn}:memory`, kind: "memory", at }]);
      const summary = change.summary.replace(LEGACY_GLOBAL, "");
      if (summary) visible.push({ section: change.section, summary });
      continue;
    }
    visible.push(change);
  }
  return visible;
}
