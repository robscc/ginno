"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { forgetBrowserTabs } from "../browserTabs";
import { useSessionSync } from "./useSessionSync";
import { hiddenSessionIds } from "../sessionVisibility";
import * as api from "../runtime";
import { markNoticeReadByKey, pushNotice } from "../notice";
import { noteCreateKeyConflict } from "../createKey";
import type { ScheduleRun, SessionMeta } from "../types";

// Last active session, restored on boot (open-experience redesign). Only real
// ids are stored; visiting home (null) keeps the previous id so a relaunch
// still resumes where the user left off.
export const LAST_SESSION_KEY = "ginno-last-session";

export function useSessions({
  sessionsRef,
  setActiveRunId,
  setScheduleRun,
  setSessionError,
  pruneTreeCollapsed,
}: {
  sessionsRef: { current: SessionMeta[] };
  setActiveRunId: (id: string | null) => void;
  setScheduleRun: (run: ScheduleRun | null) => void;
  setSessionError: (message: string | null) => void;
  pruneTreeCollapsed: (doomed: Set<string>) => void;
}) {
  const t = useTranslations("chat.model");
  const [sessions, commit] = useState<SessionMeta[]>([]);
  const revision = useRef(0);
  const removed = useRef(new Set<string>());
  const deleting = useRef(new Set<string>());
  // Update the mirror synchronously: several socket frames and a completed
  // fetch can share one React batch. No side effects in React state updaters.
  const setSessions = useCallback((update: (rows: SessionMeta[]) => SessionMeta[]) => {
    const previous = sessionsRef.current;
    const rows = update(previous);
    if (previous === rows) return;
    revision.current++;
    sessionsRef.current = rows;
    commit(rows);
  }, [sessionsRef]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);

  // Cross-slice handles are stable setState dispatchers / useCallbacks / refs.
  // The refs keep the dependency arrays below identical to the pre-split store
  // (the original captured them as same-scope constants).
  const runViewHandlesRef = useRef({ setActiveRunId, setScheduleRun });
  const setSessionErrorRef = useRef(setSessionError);
  const handlesRef = useRef({ sessionsRef, pruneTreeCollapsed });

  // Persist the last real session so boot can resume it (AppShell reads
  // LAST_SESSION_KEY). Home (null) intentionally keeps the previous id.
  useEffect(() => {
    try {
      if (activeSessionId) localStorage.setItem(LAST_SESSION_KEY, activeSessionId);
    } catch {
      /* storage unavailable */
    }
    // Floating quick-chat "follow" mode (docs/floating-window-design.md §2.3):
    // announce the main window's active session so the pin window can mirror
    // it. The pin's OWN provider instance must never rebroadcast — it would
    // clobber the followed id with its (always null) activeSessionId.
    if (typeof window !== "undefined" && window.location.pathname !== "/pin") {
      try {
        const bc = new BroadcastChannel("ginno-active-session");
        bc.postMessage({ type: "active", sessionId: activeSessionId });
        bc.close();
      } catch {
        /* BroadcastChannel unavailable */
      }
    }
  }, [activeSessionId]);

  const activeSessionRef = useRef<string | null>(null);
  useEffect(() => {
    activeSessionRef.current = activeSessionId;
  }, [activeSessionId]);

  // ---- 侧栏会话未读小圆点（服务端 session_unread 单一事实源）----
  // 内存 map 只是乐观覆盖层：message.end 瞬时先亮，reloadSessions 随后以
  // 服务端装饰的 unread 布尔回写权威态；跨重启的紫点由服务端
  // last_finished/seen 落盘保证（不再走 localStorage）。
  const [unreadSessions, setUnreadSessionsState] = useState<Record<string, number>>({});
  const unreadRef = useRef<Record<string, number>>({});
  // 写时读 ref + 按 sessions 镜像裁剪，均与 treeCollapsed 同模式。
  const setUnreadMap = useCallback((map: Record<string, number>) => {
    const sessions = handlesRef.current.sessionsRef.current;
    let next = map;
    if (sessions.length) {
      const alive = new Set(sessions.map((s) => s.id));
      const pruned: Record<string, number> = {};
      for (const [k, v] of Object.entries(map)) {
        if (alive.has(k)) pruned[k] = v;
      }
      next = pruned;
    }
    revision.current++;
    unreadRef.current = next;
    setUnreadSessionsState(next);
  }, []);
  // 「正在看」判定与 turn-done 通知一致（handle.ts message.end）：窗口可见
  // 且该会话是当前活跃会话 → turn 结束不算未读。窗口隐藏期间活跃会话跑完
  // 会标记，回到窗口即由下方 visibility 监听清除。
  const watchingSession = useCallback((id: string) => {
    return (
      activeSessionRef.current === id &&
      typeof document !== "undefined" &&
      document.visibilityState === "visible"
    );
  }, []);
  const markSessionUnread = useCallback(
    (id: string) => {
      if (!id || watchingSession(id)) return;
      if (unreadRef.current[id] !== undefined) return;
      setUnreadMap({ ...unreadRef.current, [id]: Date.now() / 1000 });
      // 通知域投影（notice-unification-design §3.3）：打未读的同时投一条
      // silent notice 进收件箱——可点的记录，但 countInBadge:false（badge 的
      // 会话部分只信 session store，防双算）；dedupeKey 保证同会话不堆叠。
      const title =
        handlesRef.current.sessionsRef.current.find((s) => s.id === id)?.title?.trim() ||
        id.slice(0, 8);
      pushNotice("info", title, {
        mode: "silent",
        kind: "session",
        countInBadge: false,
        dedupeKey: `session:${id}`,
        actionMeta: { kind: "session", id },
      });
    },
    [setUnreadMap, watchingSession],
  );
  const clearSessionUnread = useCallback(
    (id: string) => {
      if (!id) return;
      // 已读上报服务端（fire-and-forget，幂等）：服务端在 turn 收口时已写
      // last_finished，「正在看」时也要上报才能压掉它。失败不重试——下一次
      // clear 路径或 reloadSessions 会再对齐。
      void api.markSessionSeen(id).catch(() => {});
      // 双写已读（§3.3 原子双写的另一半）：收件箱里的 session 投影条目
      // 一并标已读（幂等；无投影条目时是 no-op）。
      markNoticeReadByKey(`session:${id}`);
      // 清服务端装饰的 s.unread（2026-11-16 修不对称）：
      // setSessionUnread(id,true) 会乐观写 s.unread=true，而本函数原先只清
      // unreadRef map，**不碰 sessions 数组** → 手动标未读后点开会话，
      // 服务端 forced_unread 已清但本地 s.unread 仍 true，紫点与「标为已读」
      // 菜单项都留着，只有下次 reloadSessions 才纠正。清除必须与写入对称。
      setSessions((prev) =>
        prev.some((s) => s.id === id && s.unread)
          ? prev.map((s) => (s.id === id ? { ...s, unread: false } : s))
          : prev,
      );
      if (unreadRef.current[id] === undefined) return;
      const next = { ...unreadRef.current };
      delete next[id];
      setUnreadMap(next);
    },
    [setSessions, setUnreadMap],
  );
  // 窗口重新可见/聚焦：正在盯着的活跃会话即视为已读（隐藏期间跑完的 turn
  // 已标记，回来直接看到结果就不留点）。
  useEffect(() => {
    const clearActiveIfVisible = () => {
      const sid = activeSessionRef.current;
      if (sid && document.visibilityState === "visible") clearSessionUnread(sid);
    };
    window.addEventListener("focus", clearActiveIfVisible);
    document.addEventListener("visibilitychange", clearActiveIfVisible);
    return () => {
      window.removeEventListener("focus", clearActiveIfVisible);
      document.removeEventListener("visibilitychange", clearActiveIfVisible);
    };
  }, [clearSessionUnread]);

  // Consumer-facing setter：切换/清空会话时同步关掉 run 视图（中央区二选一）。
  // 内部 boot 路径仍用裸 setActiveSessionId；newSession / removeSession 里也
  // 各自清一次。
  const setActiveSession = useCallback(
    (id: string | null) => {
      activeSessionRef.current = id;
      setActiveSessionId(id);
      runViewHandlesRef.current.setActiveRunId(null);
      runViewHandlesRef.current.setScheduleRun(null);
      // 打开会话 = 读过它 → 清未读小圆点
      if (id) clearSessionUnread(id);
    },
    [clearSessionUnread],
  );

  const applySnapshot = useCallback((snapshot: SessionMeta[]) => {
    const rows = snapshot.filter(row => !deleting.current.has(row.id));
    const previous = handlesRef.current.sessionsRef.current;
    const alive = new Set(rows.map(row => row.id));
    const gone = new Set(previous.filter(row => !alive.has(row.id)).map(row => row.id));
    for (const id of gone) removed.current.add(id);
    for (const row of rows) removed.current.delete(row.id);
    if (gone.size) handlesRef.current.pruneTreeCollapsed(gone);
    const current = activeSessionRef.current;
    setSessions(() => rows);
    // On remote deletion, only a child should return to its parent. AppShell
    // retains a deleted main chat's editor until an explicit send or switch.
    if (current && gone.has(current) && previous.find(row => row.id === current)?.parent_session_id) {
      setActiveSession(nearestParent(current, previous, rows));
    }
    // 服务端未读权威态回写（收件箱语义，session_unread）：服务端说未读而
    // 乐观层没标的补上（时间戳沿用旧值），服务端已读的撤掉本地残留。正在
    // 看的会话即便服务端还有未读（例：重连 reconcile 竞态）也不亮点——
    // 顺带上报已读自愈。
    const next: Record<string, number> = {};
    for (const s of rows) {
      // The runtime deliberately excludes child sessions from is_unread.
      // Their terminal badges live until opened, including across list refreshes.
      const child = s.type === "subagent" || s.type === "delegation";
      if (!s.unread && !(child && unreadRef.current[s.id] !== undefined)) continue;
      if (watchingSession(s.id)) {
        void api.markSessionSeen(s.id).catch(() => {});
        continue;
      }
      next[s.id] = unreadRef.current[s.id] ?? Date.now() / 1000;
    }
    setUnreadMap(next);
  }, [setActiveSession, setSessions, setUnreadMap, watchingSession]);
  const { sync, reloadSessions, probeSessions } = useSessionSync(applySnapshot, revision);

  const creatingRef = useRef(false);
  const newSession = useCallback(
    async (
      agent_id?: string,
      opts?: {
        title?: string;
        provider?: string;
        model?: string;
        /** 思考档位（thinking-effort-design §2）；"auto"/缺省走 agent 默认链 */
        thinking_effort?: string;
        reasoning_mode?: SessionMeta["reasoning_mode"];
        service_tier?: SessionMeta["service_tier"];
        workflow_id?: string;
        /** 出生即挂载(home-mount-picker-design.md §3)——首页 composer 的 pending 目录 */
        context_folders?: string[];
        primary_folder?: string | null;
        /** 远端会话（remote-session-design.md R3）：执行方选择器选了 A2A
         *  peer 时随建会话下发；缺省 = 本地。 */
        remote_peer?: string;
        project_slug?: string;
        type?: "quick";
        replaceMissingSessionId?: string;
        /** 创建幂等键（P02-02）：首页首条消息重试时复用，服务端按键返回同一会话。 */
        create_key?: string;
      },
    ) => {
      if (creatingRef.current) return null;
      creatingRef.current = true;
      setSessionErrorRef.current(null);
      try {
        const s = await api.createSession({
          workspace: process.env.NEXT_PUBLIC_WORKSPACE ?? "/tmp/gw",
          agent_id,
          title: opts?.title,
          provider: opts?.provider,
          model: opts?.model,
          reasoning_mode: opts?.reasoning_mode,
          thinking_effort: opts?.reasoning_mode === "persistent" ? "auto" : opts?.thinking_effort,
          service_tier: opts?.service_tier,
          workflow_id: opts?.workflow_id,
          context_folders: opts?.context_folders,
          primary_folder: opts?.primary_folder ?? undefined,
          remote_peer: opts?.remote_peer,
          project_slug: opts?.project_slug ?? "default",
          type: opts?.type,
          create_key: opts?.create_key,
        });
        if (s && s.ok !== false && s.id) {
          // A legacy runtime may silently ignore unknown POST fields. Keep the draft unsent.
          if (opts?.reasoning_mode === "persistent" && (
            s.reasoning_mode !== "persistent" || (s.thinking_effort ?? "auto") !== "auto" ||
            s.provider !== opts.provider || s.model !== opts.model
          )) {
            setSessionErrorRef.current(t("persistentFailed"));
            return null;
          }
          const replaced = opts?.replaceMissingSessionId;
          setSessions((prev) => [s, ...prev.filter((x) => x.id !== s.id && x.id !== replaced)]);
          if (!replaced || activeSessionRef.current === replaced) {
            activeSessionRef.current = s.id;
            setActiveSessionId(s.id);
            runViewHandlesRef.current.setActiveRunId(null);
            runViewHandlesRef.current.setScheduleRun(null);
          }
          setSessionErrorRef.current(null);
          return s;
        }
        // server returned ok:false (e.g. no provider enabled / missing key)
        setSessionErrorRef.current(s?.error || "Failed to create session: enable a model provider in Settings → Model API");
        if (s?.code === "create_key_conflict") {
          noteCreateKeyConflict();
          setSessionErrorRef.current(t("createConflict"));
        }
        // P02-03 目标失效：服务端 422 只带 code（message 缺失 → 上面会落成「HTTP 422」）。
        // 给出可读的失效原因与「重新选择」指引；文本/附件仍在草稿里，不回退默认人。
        // 归档的角色走 409 AGENT_ARCHIVED，与删除（422 AGENT_UNAVAILABLE）同一处理。
        if (s?.code === "AGENT_UNAVAILABLE" || s?.code === "AGENT_ARCHIVED") {
          setSessionErrorRef.current(t("agentUnavailable"));
        }
      } catch {
        setSessionErrorRef.current("Failed to create session: cannot reach the runtime (is the sidecar running?)");
      } finally {
        creatingRef.current = false;
      }
      return null;
    },
    [setSessions, t],
  );

  /** 从本地会话状态里移除一批已删会话（乐观移除 / 服务端回执共用）：
   *  折叠覆盖键、未读点、活跃会话与 run 视图一并收尾。返回当前活跃会话是否
   *  被移除（调用方据此决定跳转）。 */
  const dropLocalSessions = useCallback((doomed: Set<string>) => {
    if (!doomed.size) return false;
    // 被删会话的折叠覆盖键一并剪掉并持久化（不走 persistTreeCollapsed：它按
    // sessions 镜像裁剪，而镜像此刻还没更新，会把待删键又加回来）。
    handlesRef.current.pruneTreeCollapsed(doomed);
    // 未读小圆点同理：被删会话（含级联后代）的标记一并剪掉（服务端的
    // last_finished/seen 随会话删除一并消失，无需上报）。
    const doomedUnread = Object.keys(unreadRef.current).filter((k) => doomed.has(k));
    if (doomedUnread.length) {
      const next = { ...unreadRef.current };
      for (const k of doomedUnread) delete next[k];
      unreadRef.current = next;
      setUnreadSessionsState(next);
    }
    // 正在查看的会话（或其祖先被级联删除）没了，run 视图也一并关闭。
    const cur = activeSessionRef.current;
    const activeDoomed = !!cur && doomed.has(cur);
    for (const id of doomed) {
      removed.current.add(id);
      deleting.current.add(id);
    }
    const previous = handlesRef.current.sessionsRef.current;
    const remaining = previous.filter(row => !doomed.has(row.id));
    setSessions(() => remaining);
    if (activeDoomed) setActiveSession(nearestParent(cur, previous, remaining));
    return activeDoomed;
  }, [setActiveSession, setSessions]);

  const finishDelete = useCallback((ids: Set<string>) => {
    for (const id of ids) deleting.current.delete(id);
    revision.current++;
  }, []);

  const removeSession = useCallback(async (id: string, opts?: { cascade?: boolean }) => {
    // 删除当前子会话时回到最近的可见父级，无可用父级时回首页。
    // 级联删除（subagent-design.md §5.8）时把全部后代一并从列表移除——后端沿
    // parent_session_id 反向索引删除，前端这里只做 UI 即时一致性。
    // 被删集合先在 sessions 镜像上算出（含嵌套后代）——折叠覆盖的清理复用它。
    const doomed = new Set<string>([id]);
    if (opts?.cascade) {
      let grew = true;
      while (grew) {
        grew = false;
        for (const s of handlesRef.current.sessionsRef.current) {
          if (s.parent_session_id && doomed.has(s.parent_session_id) && !doomed.has(s.id)) {
            doomed.add(s.id);
            grew = true;
          }
        }
      }
    }
    dropLocalSessions(doomed);
    // 失败必须回报：core.json 不看 HTTP status，409（被团队引用）以
    // ok:false + references 的 body 正常 resolve。此前一律静默，会话行已经
    // 乐观移除 → 看起来“删成功”，实际服务端什么都没删，刷新又回来。
    // 失败时立即 reload 拉回真实列表 + 未读权威态（折叠覆盖的剪除不恢复，
    // 可接受的次要损失）。返回结果交调用方落侧栏提示条。
    try {
      const r = await api.deleteSession(id, opts?.cascade).finally(() => finishDelete(doomed));
      if (r && r.ok !== false) {
        forgetBrowserTabs(doomed);
        return { ok: true };
      }
      await reloadSessions();
      return { ok: false, references: r?.references };
    } catch {
      await reloadSessions();
      return { ok: false };
    }
  }, [dropLocalSessions, finishDelete, reloadSessions]);

  /** 快速清除某个父会话下的一批已结束子会话：乐观移除提交的直接子会话及其
   *  本地镜像里的后代（与后端级联删除同构）→ 调用批量端点（服务端二次校验
   *  终态 / 后代 / 引用）→ 失败或后端 skipped（状态已变化 / 被引用）时 reload
   *  拉回权威列表。返回回执交给调用方落提示与跳转。 */
  const clearSubSessions = useCallback(async (parentId: string, ids: string[]) => {
    const empty = { ok: true, cleared: [] as string[], skipped: [] as api.SubsessionSkip[], keptRunning: 0 };
    if (!ids.length) return empty;
    const doomed = new Set(ids);
    let grew = true;
    while (grew) {
      grew = false;
      for (const s of handlesRef.current.sessionsRef.current) {
        if (s.parent_session_id && doomed.has(s.parent_session_id) && !doomed.has(s.id)) {
          doomed.add(s.id);
          grew = true;
        }
      }
    }
    dropLocalSessions(doomed);
    try {
      const r = await api.clearSubsessions(parentId, ids).finally(() => finishDelete(doomed));
      if (!r || r.ok !== true) {
        await reloadSessions();
        return { ok: false, cleared: [] as string[], skipped: [] as api.SubsessionSkip[], keptRunning: 0 };
      }
      const cleared = r.cleared ?? [];
      forgetBrowserTabs(cleared);
      const skipped = r.skipped ?? [];
      if (skipped.length) await reloadSessions();
      return { ok: true, cleared, skipped, keptRunning: r.kept_running ?? 0 };
    } catch {
      await reloadSessions();
      return { ok: false, cleared: [] as string[], skipped: [] as api.SubsessionSkip[], keptRunning: 0 };
    }
  }, [dropLocalSessions, finishDelete, reloadSessions]);

  const renameSession = useCallback(async (id: string, title: string) => {
    const trimmed = title.trim();
    if (!trimmed) return;
    setSessions((prev) =>
      prev.map((s) => (s.id === id ? { ...s, title: trimmed, title_auto: false } : s)),
    );
    try {
      const r = await api.patchSession(id, { title: trimmed });
      if (r?.session) {
        setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, ...r.session } : s)));
      }
    } catch {
      /* ignore */
    }
  }, [setSessions]);

  const pinSession = useCallback(async (id: string, pinned: boolean) => {
    setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, pinned } : s)));
    try {
      const r = await api.patchSession(id, { pinned });
      if (r?.session) {
        setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, ...r.session } : s)));
      }
    } catch {
      /* ignore — reconcile on next reload */
    }
  }, [setSessions]);

  // Worker 协议「接活」标注（扇形菜单入口）：乐观写 worker，随后提交后端。
  const setSessionWorker = useCallback(async (id: string, worker: boolean) => {
    setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, worker } : s)));
    try {
      const r = await api.patchSession(id, { worker });
      if (r?.session) {
        setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, ...r.session } : s)));
      }
    } catch {
      /* ignore — reconcile on next reload */
    }
  }, [setSessions]);

  /** 手动未读标注（2026-11-16，session 行右键/扇形菜单）：置未读 = 服务端
   *  forced_unread + 本地未读投影（markSessionUnread 的 silent notice 收件
   *  联动、正在看守卫都复用）+ s.unread 乐观写；标已读 = clearSessionUnread
   *  （seen 上报 + 本地清 + notice 双写已读，一条不漏）。 */
  const setSessionUnread = useCallback(
    async (id: string, unread: boolean) => {
      if (!id) return;
      if (unread) {
        setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, unread: true } : s)));
        markSessionUnread(id);
        try {
          await api.markSessionUnread(id);
        } catch {
          /* ignore — reconcile on next reload */
        }
      } else {
        setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, unread: false } : s)));
        clearSessionUnread(id);
      }
    },
    [markSessionUnread, clearSessionUnread, setSessions],
  );

  /** Session label/icon（session-label-icon-design.md §3.2）：乐观写 + PUT
   *  tags 全量覆盖；失败 toast 由面板负责（这里静默，下次 reload 对齐）。 */
  const setSessionTags = useCallback(
    async (id: string, icon: string | null, labels: string[]) => {
      setSessions((prev) =>
        prev.map((s) => (s.id === id ? { ...s, label_icon: icon, labels } : s)),
      );
      try {
        const r = await api.setSessionTags(id, icon, labels);
        if (r?.session) {
          setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, ...r.session } : s)));
        }
      } catch {
        /* ignore — reconcile on next reload */
      }
    },
    [setSessions],
  );

  const applySessionPatch = useCallback((id: string, patch: Partial<SessionMeta>, expected?: Pick<SessionMeta, "provider" | "model" | "thinking_effort" | "reasoning_mode" | "service_tier">) => {
    setSessions((prev) => prev.map((s) => (
      s.id === id && (!expected || Object.entries(expected).every(([key, value]) => s[key as keyof SessionMeta] === value)) ? { ...s, ...patch } : s
    )));
  }, [setSessions]);

  return {
    sessions,
    sync,
    removed,
    setSessions,
    setSessionTags,
    activeSessionId,
    activeSessionRef,
    unreadSessions,
    markSessionUnread,
    clearSessionUnread,
    watchingSession,
    setActiveSession,
    reloadSessions,
    probeSessions,
    newSession,
    removeSession,
    clearSubSessions,
    renameSession,
    pinSession,
    setSessionUnread,
    setSessionWorker,
    applySessionPatch,
  };
}

function nearestParent(id: string, previous: SessionMeta[], remaining: SessionMeta[]) {
  const parents = new Map(previous.map(row => [row.id, row.parent_session_id]));
  const hidden = hiddenSessionIds(remaining);
  const alive = new Set(remaining.map(row => row.id));
  while (parents.has(id)) {
    const parent = parents.get(id);
    if (!parent) return null;
    if (alive.has(parent) && !hidden.has(parent)) return parent;
    parents.delete(id);
    id = parent;
  }
  return null;
}
