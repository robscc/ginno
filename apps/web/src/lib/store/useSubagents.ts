"use client";

import { useCallback, useEffect, useRef } from "react";
import { fillSubagentModel } from "./subagentModel";
import type { SessionMeta, SubagentSpawnEvent, SubagentStatusEvent } from "../types";
import { uiText } from "../../i18n/uiText";

export function useSubagents({
  sessionsRef, setSessions, markSessionUnread, removed, reloadSessions,
}: {
  sessionsRef: { current: SessionMeta[] };
  removed: { current: Set<string> };
  reloadSessions: () => Promise<void>;
  setSessions: (updater: (prev: SessionMeta[]) => SessionMeta[]) => void;
  markSessionUnread: (id: string) => void;
}) {
  // Batch legacy model bindings and unknown parents/statuses into one snapshot.
  const timer = useRef<number>();
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const reconcile = useCallback(() => {
    if (timer.current !== undefined) return;
    timer.current = window.setTimeout(() => {
      timer.current = undefined;
      void reloadSessions();
    }, 150);
  }, [reloadSessions]);

  // ---- subagent（subagent-design.md §4.1/§6.1）----
  const notifySubagentSpawned = useCallback((ev: SubagentSpawnEvent) => {
    if (!ev.session_id || removed.current.has(ev.session_id)) return;
    const parent = sessionsRef.current.find(row => row.id === ev.parent_session_id);
    if (!parent || parent.type === "channel" || (parent.project_slug && parent.project_slug !== "default")) {
      reconcile();
      return;
    }
    const now = Date.now() / 1000;
    setSessions((prev) => {
      const idx = prev.findIndex((s) => s.id === ev.session_id);
      const patch: Partial<SessionMeta> = {
        type: ev.type === "delegation" ? "delegation" : "subagent",
        parent_session_id: ev.parent_session_id,
        depth: typeof ev.depth === "number" ? ev.depth : 0,
        subagent: {
          goal: ev.goal ?? "",
          constraints: ev.constraints ?? "",
          acceptance: ev.acceptance ?? "",
          origin: ev.origin ?? "agent",
          status: "running",
          result_summary: "",
          agent_type: ev.agent_type ?? "",
        },
      };
      if (idx >= 0) {
        const row = prev[idx];
        const filled = fillSubagentModel(row, ev);
        return row === filled ? prev : prev.map((s, i) => i === idx ? filled : s);
      }
      // The live child can be opened before the next session-list reload.
      return [
        fillSubagentModel({
          id: ev.session_id,
          title: ev.title || ev.goal || uiText("subtask.fallbackTitle"),
          icon: ev.icon ?? "boxes",
          agent_id: null,
          provider: "",
          model: "",
          created: now,
          updated: now,
          ...patch,
        }, ev),
        ...prev,
      ];
    });
    if (ev.type !== "delegation" && (!ev.model || !ev.provider)) reconcile();
  }, [reconcile, removed, sessionsRef, setSessions]);

  const notifySubagentStatus = useCallback((ev: SubagentStatusEvent) => {
    if (!ev.session_id || !ev.status) return;
    if (removed.current.has(ev.session_id)) return;
    const row = sessionsRef.current.find(s => s.id === ev.session_id);
    if (!row || (ev.parent_session_id && row.parent_session_id !== ev.parent_session_id)) return reconcile();
    if (row.type !== "subagent" && row.type !== "delegation") return;
    // 终态且用户没在盯这个子会话 → 侧栏未读小圆点（结果再也不会自己消失，
    // 打开子会话看过才清）。watching 判定在 markSessionUnread 内部。
    if (row.subagent?.status !== ev.status && (ev.status === "done" || ev.status === "failed" || ev.status === "stopped")) {
      markSessionUnread(ev.session_id);
    }
    setSessions((prev) =>
      prev.map((s) =>
        s.id === ev.session_id
          ? {
              ...s,
              updated: Date.now() / 1000,
              // delegation 行的终态打在顶层 stop_reason 上(meta 无 subagent 对象);
              // 不回填则回放页的 3s 轮询永不停、侧栏状态点一直转 running
              stop_reason:
                s.type === "delegation"
                  ? ev.status === "done"
                    ? "success"
                    : ev.status === "failed"
                      ? "error"
                      : s.stop_reason
                  : s.stop_reason,
              subagent: s.subagent
                ? {
                    ...s.subagent,
                    status: ev.status,
                    delivery: ev.status === "done" ? ev.delivery : undefined,
                    error: ev.status === "failed" ? ev.error : undefined,
                    result_summary: ev.result_summary ?? s.subagent.result_summary,
                  }
                : s.subagent,
            }
          : s,
      ),
    );
  }, [markSessionUnread, reconcile, removed, sessionsRef, setSessions]);

  return { notifySubagentSpawned, notifySubagentStatus };
}
