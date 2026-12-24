"use client";

import { useCallback, useEffect, useRef } from "react";
import { fillSubagentModel } from "./subagentModel";
import { getSession } from "../api/sessions";
import type { SessionMeta, SubagentMeta, SubagentSpawnEvent, SubagentStatusEvent } from "../types";
import { uiText } from "../../i18n/uiText";

function isActiveSubagent(session: SessionMeta): session is SessionMeta & { subagent: SubagentMeta } {
  const status = session.subagent?.status;
  return session.type === "subagent" && (status === "running" || status === "waiting");
}

export function useSubagents({
  sessions,
  sessionsRef,
  setSessions,
  markSessionUnread,
}: {
  sessions: SessionMeta[];
  sessionsRef: { current: SessionMeta[] };
  setSessions: (updater: (prev: SessionMeta[]) => SessionMeta[]) => void;
  markSessionUnread: (id: string) => void;
}) {
  // Stable setter from the sessions slice; the ref keeps the dependency
  // arrays below identical to the pre-split store.
  const setSessionsRef = useRef(setSessions);
  const statusReads = useRef(new Set<string>());
  const hasActiveSubagent = sessions.some(isActiveSubagent);

  useEffect(() => {
    if (!hasActiveSubagent) return;
    const pending = statusReads.current;
    // Status frames are best-effort. Recheck only active rows so a missed
    // frame can settle the sidebar even if its parent socket never reconnects.
    const timer = window.setInterval(() => {
      for (const session of sessionsRef.current) {
        if (!isActiveSubagent(session) || pending.has(session.id)) continue;
        const { id, subagent: before } = session;
        pending.add(id);
        void getSession(id).then((detail) => {
          const { subagent } = detail;
          const changed = subagent && subagent.status !== before.status;
          if (!changed && (session.model || !detail.model)) return;
          setSessionsRef.current((current) => {
            // A newer status frame or session reload can win during the GET.
            const index = current.findIndex((row) => row.id === id && row.subagent === before);
            if (index === -1) return current;
            const next = current.slice();
            const row = fillSubagentModel(current[index], detail);
            next[index] = changed ? { ...row, subagent } : row;
            return next;
          });
        }).catch(() => {
          // Keep the last known status until a later check can reach the runtime.
        }).finally(() => pending.delete(id));
      }
    }, 10_000);
    return () => window.clearInterval(timer);
  }, [hasActiveSubagent, sessionsRef]);

  // ---- subagent（subagent-design.md §4.1/§6.1）----
  const notifySubagentSpawned = useCallback((ev: SubagentSpawnEvent) => {
    if (!ev.session_id) return;
    const now = Date.now() / 1000;
    setSessionsRef.current((prev) => {
      const idx = prev.findIndex((s) => s.id === ev.session_id);
      const patch: Partial<SessionMeta> = {
        type: (ev.type as SessionMeta["type"]) || "subagent",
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
        // 已在列表（boot reload 先到）：只叠加子代字段与标题。
        return prev.map((s, i) =>
          i === idx ? fillSubagentModel({ ...s, ...patch, title: ev.title || s.title }, ev) : s,
        );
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
    // Older runtimes omit the binding. Read the child, never guess from its parent.
    if (ev.type !== "delegation" && (!ev.model || !ev.provider) && !statusReads.current.has(ev.session_id)) {
      const id = ev.session_id;
      const pending = statusReads.current;
      pending.add(id);
      void getSession(id).then((detail) => {
        setSessionsRef.current((rows) => rows.map((row) =>
          row.id === id ? fillSubagentModel(row, detail) : row,
        ));
      }).catch(() => {
        // The active-row poll above also retries missing bindings.
      }).finally(() => pending.delete(id));
    }
  }, []);

  const notifySubagentStatus = useCallback((ev: SubagentStatusEvent) => {
    if (!ev.session_id || !ev.status) return;
    // 终态且用户没在盯这个子会话 → 侧栏未读小圆点（结果再也不会自己消失，
    // 打开子会话看过才清）。watching 判定在 markSessionUnread 内部。
    if (ev.status === "done" || ev.status === "failed" || ev.status === "stopped") {
      markSessionUnread(ev.session_id);
    }
    setSessionsRef.current((prev) =>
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
  }, [markSessionUnread]);

  return { notifySubagentSpawned, notifySubagentStatus };
}
