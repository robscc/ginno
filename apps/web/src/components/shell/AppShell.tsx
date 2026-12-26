"use client";

import Link from "next/link";
import { Focus, PanelLeft, PanelRight } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { GoalEditor } from "@/components/shell/GoalChip";
import { pushNotice } from "@/lib/notice";
import { GinnoProvider, useGinno, LAST_SESSION_KEY, panelWidthMax } from "@/lib/store";
import * as api from "@/lib/runtime";
import { SettingsCorruptBanner } from "@/components/settings/SettingsCorruptBanner";
import { filterByText } from "@/lib/sessionTextFilter";
import { applyFontPrefs, readFontPrefs } from "@/lib/fontPrefs";
import { applyOperationMotion, OPERATION_MOTION_KEY, readOperationMotion } from "@/lib/operationMotion";
import { watchTheme } from "@/lib/themeInit";
import { TopBar } from "@/components/shell/TopBar";
import { SessionSearchModal } from "@/components/shell/SessionSearchModal";
import { ChatStream } from "@/components/chat/ChatStream";
import { SessionRace } from "@/components/chat/race/SessionRace";
import { runReplayable } from "@/components/scheduled/shared";
import { DelegatedLauncher, DelegatedPanel } from "@/components/chat/delegated/DelegatedChat";
import { useDelegatedWorkspace } from "@/components/chat/delegated/useDelegatedWorkspace";
import delegatedStyles from "@/components/chat/delegated/delegated.module.css";
import { DELEGATED_VIEW } from "@/lib/delegatedReferences";
import { RunSubSessionView } from "@/components/chat/RunSubSessionView";
import { ScheduleRunView } from "@/components/chat/ScheduleRunView";
import { FileViewer } from "@/components/chat/FileViewer";
import { NoticeHost, useNoticeNativeFallback } from "@/components/notice/NoticeHost";
import { DevSwapCard } from "@/components/devswap/DevSwapCard";
import { RightPanel } from "@/components/right/RightPanel";
import type { SessionWorkTarget } from "@/components/chat/sessionWork";
import { PanelResizer } from "@/components/workflow/studio/PanelResizer";
import { SESSION_WIDTH_DEFAULT, useWorkspaceLayout } from "./useWorkspaceLayout";
import { McpAppPreviewProvider } from "@/components/chat/mcpApps/McpAppPreviewContext";
import { RightDock } from "@/components/right/RightDock";
import { SidebarArchive } from "@/components/shell/SidebarArchive";
import { SidebarBulkBar } from "@/components/shell/SidebarBulkBar";
import type { BulkSkippedItem } from "@/components/shell/SidebarBulkBar";
import { SidebarConfirmModals } from "@/components/shell/SidebarConfirmModals";
import { SidebarFooter } from "@/components/shell/SidebarFooter";
import { SidebarHeader } from "@/components/shell/SidebarHeader";
import { useTeamBadge } from "@/components/shell/useTeamBadge";
import { SidebarRunRow } from "@/components/shell/SidebarRunRow";
import { SidebarSessionList } from "@/components/shell/SidebarSessionList";
import { SidebarSessionRow } from "@/components/shell/SidebarSessionRow";
import { useShellActivity } from "@/components/shell/useShellActivity";
import { useRuntimeStale, useShellSessionUsage } from "@/components/shell/useShellSessionStatus";
import { useSessionGrouping } from "@/components/shell/useSessionGrouping";
import type { GroupView, TimeGroup } from "@/components/shell/useSessionGrouping";
import { GROUP_VIEW_KEY, readStoredGroupView, resolveInitialGroupView } from "@/lib/sidebarViewPrefs";
import type {
  FolderEntry,
  SessionMeta,
  WorkflowRun,
} from "@/lib/types";

// 侧栏偏好（均 localStorage 持久化；读写都吞异常，隐私模式/无 storage 时退回默认）。
const ARCHIVED_OPEN_KEY = "ginno-sidebar-archived-open";

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  useEffect(watchTheme, []);
  if (pathname === DELEGATED_VIEW) return <>{children}</>;
  return (
    <GinnoProvider>
      <McpAppPreviewProvider><WorkspaceShell>{children}</WorkspaceShell></McpAppPreviewProvider>
    </GinnoProvider>
  );
}

function WorkspaceShell({ children }: { children: React.ReactNode }) {
  const g = useGinno();
  // shell 域文案（侧栏项目列表/导航按钮/窗口控件提示/菜单/空态引导）
  const t = useTranslations("shell");
  const tc = useTranslations("chat");
  const pathname = usePathname();
  const router = useRouter();
  // 失焦期间 error 级通知的 OS 原生兜底（notice-unification §1 ③，P1 降级范围
  // 见 NoticeHost.tsx 的 useNoticeNativeFallback 注释）。
  useNoticeNativeFallback();
  // inline session rename (double-click title or pencil icon)
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const cancelRename = useRef(false);
  const [deleteTarget, setDeleteTarget] = useState<SessionMeta | null>(null);
  const confirmDelete = () => {
    // 有后代时级联删除（subagent-design.md §5.8）：后端沿 parent_session_id
    // 一并停止/删除；store 的乐观移除同步清掉后代行。失败（如仍被团队引用）
    // 由 reportRemoveFailure 落侧栏提示，会话行 reload 回来。
    if (deleteTarget) {
      const target = deleteTarget;
      void g
        .removeSession(target.id, { cascade: descendantCount(target.id) > 0 })
        .then((r) => reportRemoveFailure(target.id, target.title || t("session.untitled"), r));
    }
    setDeleteTarget(null);
  };
  // C+ 方案③：侧边栏按 agent 筛选会话（null = 全部，再点一次取消）
  const [agentFilter, setAgentFilter] = useState<string | null>(null);
  // 就地文本过滤（2026-11-18 旅程走查 P1-3）：分组前对全量会话按标题打分
  // （contains > 拼音首字母 > 子序列），空查询 = 不过滤。⌘K 全局搜索负责跨
  // 会话找内容，这里只管「列表里快速缩小到那个会话」。
  const [sidebarFilter, setSidebarFilter] = useState("");
  // 子会话三档分节的折叠覆盖（2026-10-12 收纳优化）：key = "<父会话>:<桶>"。
  // 父级展开/折叠本身在 store（treeCollapsed）；节级折叠是会话内的 UI 态，
  // 刷新后回到默认（运行中/失败展开、成功收起）即可。单子会话不分节。
  const [subGroupFold, setSubGroupFold] = useState<Record<string, boolean>>({});
  // 子会话树的展开/折叠覆盖（subagent-design.md §6.1）已上收到 store
  // （g.treeCollapsed / g.setTreeCollapsed，ginno-sidebar-tree 持久化）；
  // 语义不变：undefined = 跟随默认，true = 用户折叠，false = 用户显式展开。

  // Goal-first session (goal-design.md P2): create a session titled by the
  // objective and immediately set it as the active goal so the driver starts.
  const [goalSessionModal, setGoalSessionModal] = useState(false);
  const onGoalSession = async (objective: string) => {
    const title = objective.length > 40 ? objective.slice(0, 40) + "…" : objective;
    const s = await g.newSession(g.agents[0]?.id, { title });
    if (s) {
      await g.setGoalObjective(s.id, objective);
      setGoalSessionModal(false);
      router.push("/");
    }
  };

  // ── Workspace state lifted here so ChatStream is always mounted ──────────
  // ChatStream holds per-session WebSocket connections, message store, error
  // cards, and draft text in useRef. If it lived inside the "/" page it would
  // unmount whenever the user navigates to /settings or /kb, wiping all that
  // state (including the in-flight retry affordance on error cards). By keeping
  // the workspace here and toggling visibility with `hidden`, ChatStream's refs
  // survive any route change.
  const didInit = useRef(false);

  // hash 路由兼容（2026-11-18 旅程走查 P2-7）：Next 静态导出只认 path 路由，
  // 外部书签/文档常写 `#/schedule` 这类 hash 形式——挂载时一次性把 #/xxx
  // 规范化为 /xxx 并 replace（不留历史项），仅路径形 hash 生效，锚点不动。
  useEffect(() => {
    const h = window.location.hash;
    const m = h && h.match(/^#(\/[\w/-]*)$/);
    if (m && m[1] !== window.location.pathname) router.replace(m[1]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const { runtimeStale, dismissRuntimeStale } = useRuntimeStale();

  const { usage, setUsageDelta, contextState, setContextState } = useShellSessionUsage(g.activeSessionId);

  // Sidebar ordering (reactivated sessions float up): the runtime bumps each
  // session's `updated` on every invoke, but a session reactivated from the
  // PIN window or another client bumps only the server copy — this window's
  // list would sit in its old day-group until restart. Cheap re-fetch on
  // focus (the list is one JSON read).
  const reloadSessions = g.reloadSessions;
  useEffect(() => {
    const onFocus = () => void reloadSessions();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [reloadSessions]);

  useEffect(() => {
    if (didInit.current) return;
    if (!g.ready) return;
    didInit.current = true;
    // Restore the last-used session; otherwise stay on the landing home —
    // sessions are created lazily on first send (open-experience redesign).
    if (!g.activeSessionId && g.sessions.length) {
      let last: string | null = null;
      try {
        last = localStorage.getItem(LAST_SESSION_KEY);
      } catch {
        /* storage unavailable */
      }
      if (last && g.sessions.some((s) => s.id === last)) g.setActiveSession(last);
    }
  }, [g.ready, g.sessions, g.activeSessionId, g]);

  const listedSession = g.sessions.find((s) => s.id === g.activeSessionId);
  const lastViewedSession = useRef<SessionMeta | null>(null);
  // Refreshing the sidebar can discover a cross-window deletion before the
  // next send. Keep the current composer mounted with its draft and context.
  const session = listedSession ?? (lastViewedSession.current?.id === g.activeSessionId
    ? lastViewedSession.current : null);
  useEffect(() => {
    if (listedSession || lastViewedSession.current?.id !== g.activeSessionId) {
      lastViewedSession.current = listedSession ?? null;
    }
  }, [listedSession, g.activeSessionId]);
  const agent = session ? g.agents.find((a) => a.id === session.agent_id) ?? null : null;
  // ─────────────────────────────────────────────────────────────────────────

  // "New session" = go home; the session itself is created on first send.
  const [searchOpen, setSearchOpen] = useState(false);
  // 上次从 ⌘K 打开的结果（P01-03）：返回再打开时恢复关键词与焦点行。只在内存。
  const searchMemoryRef = useRef<{ q: string; scope: "personal" | "all"; key: string } | null>(null);
  // ── 侧栏组织方式（P1-1/P1-2/P1-4）────────────────────────────────────────
  // 分组视图（时间/项目）与「已归档」折叠态都持久化。首帧用默认值避免 SSR/
  // 水合不一致，挂载后再读 storage；写入跳过首轮，免得默认值覆盖已存偏好。
  const [groupView, setGroupView] = useState<GroupView>("time");
  // 智能体视图里被展开（显示全部行）的组（P01-02：初显 5 条，展开更多）。
  const [expandedAgentGroups, setExpandedAgentGroups] = useState<Set<string>>(() => new Set());
  const [archivedOpen, setArchivedOpen] = useState(false);
  // P0-2 归档检索：已归档区展开时的本地搜索框，200ms 防抖后走
  // /api/search?scope=archived（标题命中 + 消息片段命中）。关键词本身留在
  // 这里——批量栏「恢复所选」与删除确认都会清空它；检索结果/防抖在
  // SidebarArchive 内部。
  const [archivedQuery, setArchivedQuery] = useState("");
  const sidebarPrefsLoaded = useRef(false);
  useEffect(() => {
    if (!sidebarPrefsLoaded.current) {
      sidebarPrefsLoaded.current = true;
      try {
        if (localStorage.getItem(ARCHIVED_OPEN_KEY) === "1") setArchivedOpen(true);
        // P01-05：升级保留已存视图（含旧版项目视图）；首装默认智能体，老用户
        // 未存偏好时保持原时间视图。
        setGroupView(resolveInitialGroupView(readStoredGroupView(), g.sessions.length > 0));
      } catch {
        /* storage unavailable */
      }
      return;
    }
    try {
      localStorage.setItem(ARCHIVED_OPEN_KEY, archivedOpen ? "1" : "0");
      localStorage.setItem(GROUP_VIEW_KEY, groupView);
    } catch {
      /* storage unavailable */
    }
    // 首帧一次性读取：老用户判定用的会话数只在挂载时看一眼。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [archivedOpen, groupView]);

  // 项目视图的 id → 名称映射：切到项目视图时按需拉一次文件夹库并缓存
  // （listFolders 失败就当作全部未分组，不阻塞侧栏）。
  const [folders, setFolders] = useState<FolderEntry[] | null>(null);
  useEffect(() => {
    if (groupView !== "project" || folders !== null) return;
    let alive = true;
    api
      .listFolders()
      .then((r) => {
        if (alive) setFolders(r.folders ?? []);
      })
      .catch(() => {
        if (alive) setFolders([]);
      });
    return () => {
      alive = false;
    };
  }, [groupView, folders]);

  // 多选清理（P1-4）：selectMode 下点行 = 勾选，不再打开会话。
  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [bulkBusy, setBulkBusy] = useState(false);
  // 删除被引用拒绝的会话（后端 skipped）：批量动作结束后仍留在侧栏提示。
  const [bulkNotice, setBulkNotice] = useState<BulkSkippedItem[]>([]);
  const [bulkError, setBulkError] = useState<string | null>(null);
  // 单条删除失败回报（removeSession 不再静默吞错）：被引用 → 复用批量删除
  // 的侧栏提示条（bulk.skipped 文案同样适用 count=1）；其他失败（网络等）
  // → 红色错误条。定义晚于 confirmDelete 但点击时才执行，无 TDZ 问题。
  const reportRemoveFailure = useCallback((
    id: string,
    title: string,
    r?: { ok: boolean; references?: string[] },
  ) => {
    if (r?.ok) return;
    if (r?.references?.length) {
      setBulkNotice([{ id, title, references: r.references }]);
    } else {
      setBulkError(t("bulk.deleteFailed"));
    }
  }, [t]);
  const [archiveAllConfirm, setArchiveAllConfirm] = useState(false);
  const [bulkDeleteConfirm, setBulkDeleteConfirm] = useState(false);
  // 已归档选中项的「删除所选」确认（只作用于归档子集，不动普通选中行）。
  const [archivedDeleteConfirm, setArchivedDeleteConfirm] = useState(false);
  // 归档区「清理已归档」确认：删光当前列表的全部已归档会话。
  const [clearArchivedConfirm, setClearArchivedConfirm] = useState(false);
  const toggleSelect = useCallback((id: string) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    }), []);
  const exitSelect = () => {
    setSelectMode(false);
    setSelected(new Set());
  };
  const setActiveSessionForNav = g.setActiveSession;
  const [narrowPane, setNarrowPane] = useState<"sessions" | "chat" | "details">("chat");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [focusMode, setFocusMode] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [detailsExpanded, setDetailsExpanded] = useState(false);
  const detailsToggleRef = useRef<HTMLButtonElement>(null);
  const narrowChatRef = useRef<HTMLButtonElement>(null);
  const [sessionWorkTarget, setSessionWorkTarget] = useState<SessionWorkTarget | null>(null);
  const sessionWorkOrigin = useRef<{ sessionId: string; trigger: HTMLButtonElement } | null>(null);
  const [pendingOpen, setPendingOpen] = useState<{ sid: string; messageId?: string; resumeReading: boolean } | null>(null);
  const openSession = useCallback((sid: string, messageId?: string, resumeReading = false) => {
    if (!sid) return;
    setNarrowPane("chat");
    setPendingOpen({ sid, messageId, resumeReading });
    setActiveSessionForNav(sid);
    if (window.location.pathname !== "/") router.push("/");
  }, [setActiveSessionForNav, router]);
  useEffect(() => {
    function onOpenSession(event: Event) {
      const { id, messageId } = (event as CustomEvent<{ id: string; messageId?: string }>).detail;
      openSession(id, messageId);
    }
    window.addEventListener("ginno:open-session", onOpenSession);
    return () => window.removeEventListener("ginno:open-session", onOpenSession);
  }, [openSession]);

  const { setDraftAgentId, closeAgentHome, openAgentDraft: startDraft, openAgentHome: showAgentHome } = g;
  const goHome = useCallback(() => {
    // 全局新建/⌘N 以用户默认人为预选（P02）；入口指定的草稿人只在组名/＋进入时设置。
    setDraftAgentId(null);
    closeAgentHome();
    setNarrowPane("chat");
    setActiveSessionForNav(null);
    if (pathname !== "/") router.push("/");
  }, [setDraftAgentId, closeAgentHome, setActiveSessionForNav, pathname, router]);
  const onNewSession = goHome;
  // 从团队空间返回个人（P01-01 双入口）：恢复离开前的选中项与草稿人。不是
  // 「全局新建」——不清 draftAgentId（那会把某人名下的草稿换成默认人）。
  const returnFromTeam = () => {
    setNarrowPane("chat");
    if (pathname !== "/") router.push("/");
  };

  const openRaceSession = async (source: SessionMeta, signal: AbortSignal) => {
    if (source.type !== "scheduled") {
      openSession(source.id);
      return;
    }
    if (source.schedule_run_id) {
      try {
        const run = await api.getScheduleRun(source.schedule_run_id, signal);
        if (signal.aborted) return;
        if (run.session_id === source.id && runReplayable(run)) {
          void api.markScheduleRunsSeen({ run_id: run.run_id }).catch(() => {});
          g.openScheduleRun(run);
          return;
        }
      } catch (error) {
        if (signal.aborted) return;
        if ((error as { ginnoStatus?: number }).ginnoStatus !== 404) throw error;
      }
    }
    router.push("/scheduled");
  };

  useEffect(() => {
    applyFontPrefs(readFontPrefs());
    const syncOperationMotion = (event?: StorageEvent) => {
      if (!event || event.key === OPERATION_MOTION_KEY || event.key === null) {
        applyOperationMotion(readOperationMotion(), false);
      }
    };
    syncOperationMotion();
    window.addEventListener("storage", syncOperationMotion);
    return () => window.removeEventListener("storage", syncOperationMotion);
  }, []);

  const {
    connectorDot, runningIds, compactingIds, blockedGoalIds, waitingMap, activityStatus, scheduleDot, scheduleRunning, scheduleUnseen,
  } = useShellActivity(g, router, pathname, openSession);

  const onWorkspace = pathname === "/";
  // 窄屏的面板切换（会话 / 聊天 / 详情）在团队空间同样提供（P01-01：两个入口
  // 同级可达——否则 390px 下进了团队就再也没有侧栏，回不到「智能体」入口）。
  const onTeamSpace = pathname.startsWith("/team");
  // 侧栏滚动位置按空间记忆（P01-01：个人 ↔ 团队往返「滚动位置不跳到顶端」）。
  // 窄屏下侧栏会 display:none，浏览器把 scrollTop 归零——所以离开前记下，回到
  // 该空间且侧栏可见时再恢复。隐藏期间触发的滚动事件（归零）一律忽略。
  const sidebarScrollRef = useRef<HTMLDivElement | null>(null);
  const sidebarScrollTop = useRef<Record<"agents" | "team", number>>({ agents: 0, team: 0 });
  const sidebarSpace = onTeamSpace ? "team" : "agents";
  const onSidebarScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => {
    const el = e.currentTarget;
    if (el.offsetParent === null) return; // display:none 的归零不是用户滚动
    sidebarScrollTop.current[sidebarSpace] = el.scrollTop;
  }, [sidebarSpace]);
  const layout = useWorkspaceLayout(!sidebarCollapsed);
  const single = layout.mode === "single";
  const drawer = layout.mode === "drawer";
  const focused = focusMode && !single;
  const expanded = detailsExpanded && !focused && !single;
  const homeVisible = g.ready && onWorkspace && !g.activeSessionId && !g.activeRunId && !g.activeScheduleRunId
    && !expanded && (!single || narrowPane === "chat");
  const showSidebar = !single && !focused && !expanded && !sidebarCollapsed;
  useLayoutEffect(() => {
    const el = sidebarScrollRef.current;
    // 侧栏此刻不可见（窄屏收起）时无处恢复：等它重新可见、本 effect 再跑。
    if (!el || el.offsetParent === null) return;
    const top = sidebarScrollTop.current[sidebarSpace];
    if (Math.abs(el.scrollTop - top) > 1) el.scrollTop = top;
    // 只在「空间 / 面板 / 侧栏可见性」切换时恢复；列表增删不干预用户当前滚动。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sidebarSpace, narrowPane, onWorkspace, onTeamSpace, showSidebar, single]);
  const showRight = !focused && (single ? narrowPane === "details" : expanded || (drawer ? drawerOpen : g.rightPanelOpen));
  const rightMax = Math.min(layout.rightMax, panelWidthMax(g.rightTab));
  const rightWidth = single || expanded ? layout.viewport
    : Math.min(g.rightPanelWidth, drawer ? layout.viewport - (showSidebar ? layout.left : 0) - 48 : rightMax);
  const [delegatedConnected, setDelegatedConnected] = useState(false);
  const delegated = useDelegatedWorkspace({
    session: pathname === "/pin" ? null : session,
    sessions: g.sessions, ready: g.ready,
    visible: onWorkspace && !expanded && (!single || narrowPane === "chat") && !g.activeRunId && !g.activeScheduleRunId,
    connected: delegatedConnected, selectSession: openSession,
  });
  const onSettings = pathname.startsWith("/settings");
  const onKb = pathname.startsWith("/kb");
  const onInstincts = pathname.startsWith("/instincts");
  const onWorkflows = pathname.startsWith("/workflows");
  const onConnectors = pathname.startsWith("/connectors");
  const onScheduled = pathname.startsWith("/scheduled");
  const onTasks = pathname.startsWith("/tasks");
  const onTeam = pathname.startsWith("/team");
  const teamBadge = useTeamBadge(); // 顶部「团队」页签徽标（入口上移后数据源不变）
  const onDelegatedInbox = pathname.startsWith("/delegated-inbox");

  // 就地过滤派生（P1-3）：过滤在分组 hook 之前——置顶/天分组/父子/归档全部
  // 基于过滤后的集合自然派生；无查询时零成本直通。
  const filteredSessions = useMemo(
    () => filterByText(g.sessions, sidebarFilter, (s) => s.title || ""),
    [g.sessions, sidebarFilter],
  );

  // 远程 peer chips（2026-11-21 用户需求）：A2A 远程会话按 remote_peer_name
  // 聚合，侧栏 agent 筛选区追加「vpsnode」等 peer chip（过滤键 peer:<name>，
  // 消费在 useSessionGrouping）。去重 + 稳定排序（出现次数降序，同数按名）。
  const sidebarPeers = useMemo(() => {
    const counts = new Map<string, number>();
    for (const s of g.sessions) {
      if (s.remote_peer_name) counts.set(s.remote_peer_name, (counts.get(s.remote_peer_name) ?? 0) + 1);
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([name]) => name);
  }, [g.sessions]);

  // 侧栏分组派生数据（天分组 / 项目分组 / 归档 / 批量候选）——纯计算，
  // 逻辑细节见 useSessionGrouping。
  const {
    hiddenIds,
    childrenOf,
    runsOf,
    descendantCount,
    sortedSessions,
    pinnedSessions,
    sessionGroups,
    projectGroups,
    archivedSessions,
    archivedMonthGroups,
    archiveCandidates,
    selectedArchivedIds,
    agentGroups,
  } = useSessionGrouping({
    sessions: filteredSessions,
    workflowRuns: g.workflowRuns,
    agents: g.agents,
    agentFilter,
    folders,
    groupView,
    selected,
    ungroupedLabel: t("groups.ungrouped"),
  });

  // 组名 / ＋（P02）：回首页并以该智能体为草稿目标；各自的草稿槽独立，
  // 不创建会话、不改任何已有会话。
  const openAgentDraft = useCallback((agentId: string | null) => {
    if (agentId) startDraft(agentId);
    else goHome();
    if (pathname !== "/") router.push("/");
  }, [startDraft, goHome, pathname, router]);
  // 组名：智能体首页（P02-04）——职责 / 快捷任务 / 最近工作，首次发送前不建会话。
  const openAgentHome = useCallback((agentId: string | null) => {
    if (!agentId) {
      goHome(); // 未分配组（历史身份缺失）没有首页，回通用首页
      return;
    }
    showAgentHome(agentId);
    setNarrowPane("chat");
    if (pathname !== "/") router.push("/");
  }, [showAgentHome, goHome, pathname, router]);
  const toggleAgentGroup = useCallback((key: string) => {
    setExpandedAgentGroups((prev) => {
      const next = new Set(prev);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  }, []);

  // 天分组标题的本地化展示名（内部 key 保持英文，分组/比较逻辑不受影响）。
  const groupLabel = useMemo<Record<TimeGroup, string>>(() => ({
    Today: t("groups.today"),
    Yesterday: t("groups.yesterday"),
    Last7: t("groups.last7"),
    Earlier: t("groups.earlier"),
  }), [t]);

  // P1-4 批量动作：归档/取消归档/删除共用。删除被引用时后端会跳过并回报
  // skipped —— 这里把标题和引用落成侧栏提示，其余情况清空旧提示。
  const runBulk = async (action: "archive" | "unarchive" | "delete", idsOverride?: string[]) => {
    const ids = idsOverride ?? [...selected];
    if (!ids.length || bulkBusy) return;
    // 删除后 store 会把行移除，先快照标题供 skipped 提示使用。
    const titles = new Map(g.sessions.map((s) => [s.id, s.title || t("session.untitled")]));
    // 正在看的会话**真的被删掉**时，reload 不会自动清 activeSessionId（单条
    // 删除走 removeSession 才清）——这里主动回首页，避免停在已不存在的会话上。
    // 被引用跳过（skipped）的会话不算。
    const currentId = g.activeSessionId;
    setBulkBusy(true);
    setBulkError(null);
    try {
      const r = await api.bulkSessions(action, ids);
      const deletedActive =
        action === "delete" && !!currentId && (r.done ?? []).includes(currentId);
      if (action === "delete" && r.skipped?.length) {
        setBulkNotice(
          r.skipped.map((k) => ({
            id: k.id,
            title: titles.get(k.id) ?? k.id,
            references: k.references,
          })),
        );
      } else {
        setBulkNotice([]);
      }
      exitSelect();
      await g.reloadSessions();
      if (deletedActive) {
        g.setActiveSession(null);
        if (pathname !== "/") router.push("/");
      }
    } catch {
      setBulkError(t("bulk.failed"));
    } finally {
      setBulkBusy(false);
    }
  };
  const archiveAll = async () => {
    const ids = archiveCandidates.map((s) => s.id);
    setArchiveAllConfirm(false);
    if (!ids.length || bulkBusy) return;
    setBulkBusy(true);
    setBulkError(null);
    try {
      await api.bulkSessions("archive", ids);
      setBulkNotice([]);
      await g.reloadSessions();
    } catch {
      setBulkError(t("bulk.failed"));
    } finally {
      setBulkBusy(false);
    }
  };

  // The chat stays mounted off-route. Deliver a pick once its own transcript
  // is visible and its listeners have committed, including same-session picks.
  const visibleSessionId = onWorkspace && !g.activeRunId && !g.activeScheduleRunId ? session?.id : undefined;
  useEffect(() => {
    if (!pendingOpen) return;
    if (pendingOpen.sid === g.activeSessionId) {
      if (visibleSessionId !== pendingOpen.sid) {
        if (!g.ready || session || !onWorkspace) return;
        let current = true;
        void api.getSession(pendingOpen.sid).then(() => {
          if (current) void reloadSessions();
        }).catch((error: unknown) => {
          if (!current || !(error instanceof Error) || !("ginnoStatus" in error) || error.ginnoStatus !== 404) return;
          pushNotice("warn", tc("sendFailed.sessionMissing"), { inbox: false });
          setActiveSessionForNav(null);
          setPendingOpen(null);
        });
        return () => { current = false; };
      }
      if (pendingOpen.messageId) {
        window.dispatchEvent(new CustomEvent("ginno:scroll-to-message", { detail: pendingOpen.messageId }));
      } else if (!pendingOpen.resumeReading) {
        window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: pendingOpen.sid }));
      }
    }
    setPendingOpen(null);
  }, [pendingOpen, visibleSessionId, g.activeSessionId, g.ready, session, onWorkspace, reloadSessions, setActiveSessionForNav, tc]);

  // workflow 运行行（侧栏运行伪条目）：事件语义在 SidebarRunRow 内保持与原先
  // 一致——取消/删除运行记录（正在查看时一并退出 run 视图）。
  const {
    activeRunId, workflows, openRunView, reloadWorkflowRuns, closeRunView,
    agents, activeSessionId, unreadSessions, treeCollapsed, renameSession, pinSession,
    setSessionWorker, setSessionUnread, setSessionTags, sessions, removeSession, clearSubSessions,
    setTreeCollapsed,
  } = g;
  const renderRunRow = useCallback((r: WorkflowRun, depth: number) => (
    <SidebarRunRow
      key={r.id}
      run={r}
      depth={depth}
      selected={onWorkspace && activeRunId === r.id}
      workflowName={workflows.find((w) => w.id === r.workflow_id)?.name}
      onOpen={() => {
        openRunView(r.id);
        if (!onWorkspace) router.push("/");
      }}
      onCancel={() => {
        void api
          .cancelWorkflowRun(r.id)
          .then(() => reloadWorkflowRuns())
          .catch(() => {
            /* 端点不可达——状态以 run.status 事件/轮询为准 */
          });
      }}
      onDelete={() => {
        void api
          .deleteWorkflowRun(r.id)
          .then(async () => {
            if (activeRunId === r.id) closeRunView();
            await reloadWorkflowRuns();
          })
          .catch(() => {
            /* ignore — reconcile on next reload */
          });
      }}
    />
  ), [onWorkspace, activeRunId, workflows, openRunView, router, reloadWorkflowRuns, closeRunView]);

  /** Fork 扇叶动作：复制会话 → 刷新侧栏 → 直接打开新会话。busy（turn 在
   * 跑）等拒绝只提示，不打断当前视图。 */
  const forkAndOpen = useCallback(async (id: string) => {
    try {
      const r = await api.forkSession(id);
      if (r?.ok && r.new_id) {
        await reloadSessions();
        openSession(r.new_id);
        // P03-04：源会话回合进行中时副本只含完整回合——提示里注明，避免用户
        // 以为进行中的那轮也复制过来了。
        if (r.partial) pushNotice("info", t("session.forkedPartial"));
      } else if (r?.error === "busy") {
        pushNotice("error", t("session.forkBusy"));
      } else {
        pushNotice("error", t("session.forkFailed"));
      }
    } catch {
      pushNotice("error", t("session.forkFailed"));
    }
  }, [reloadSessions, openSession, t]);

  // 父行「清除已结束的子会话」：行内按钮/菜单只负责提交候选（ids = 已结束且
  // 后代皆结束的直接子会话），这里落确认弹窗 → 调用批量端点 → 按服务端回执
  // 移除本地行；有 skipped 时提示并 reload（store 负责）。
  const [clearSubsTarget, setClearSubsTarget] = useState<{
    parent: SessionMeta; ids: string[]; kept: number;
  } | null>(null);
  const requestClearSubs = useCallback((parent: SessionMeta, ids: string[], kept: number) => {
    setClearSubsTarget({ parent, ids, kept });
  }, []);
  const confirmClearSubs = useCallback(() => {
    if (!clearSubsTarget) return;
    const target = clearSubsTarget;
    setClearSubsTarget(null);
    const activeId = activeSessionId;
    void clearSubSessions(target.parent.id, target.ids).then((r) => {
      if (!r.ok) {
        pushNotice("error", t("session.clearFinishedFailed"));
        return;
      }
      if (r.skipped.length) {
        pushNotice("warn", t("session.clearFinishedPartial", {
          cleared: r.cleared.length,
          skipped: r.skipped.length,
        }));
      }
      // 正在看的子会话被清掉：落回父会话（与删除当前会话回首页的兜底一致）。
      if (activeId && r.cleared.includes(activeId)) openSession(target.parent.id);
    });
  }, [clearSubsTarget, activeSessionId, clearSubSessions, openSession, t]);

  // PERF-07B: a sidebar switch must not cancel the destination's reading anchor.
  // Re-selecting the current session and explicit notification jumps still go to the tail.
  const selectSidebarSession = useCallback((id: string) => {
    openSession(id, undefined, id !== activeSessionId);
  }, [activeSessionId, openSession]);
  const renderSessionRow = useCallback((
    s: SessionMeta,
    depth = 0,
    childRows?: SessionMeta[],
    dimmed = false,
  ) => (
    <SidebarSessionRow
      key={s.id}
      s={s}
      depth={depth}
      // 调用方不传时按父会话的直属子会话补全（归档区就是这么用的）。
      childRows={childRows ?? childrenOf.get(s.id) ?? []}
      dimmed={dimmed}
      agents={agents}
      activeSessionId={activeSessionId}
      onWorkspace={onWorkspace}
      selectMode={selectMode}
      selected={selected}
      unreadSessions={unreadSessions}
      runningIds={runningIds}
      compactingIds={compactingIds}
      blockedGoalIds={blockedGoalIds}
      waitingMap={waitingMap}
      treeCollapsed={treeCollapsed}
      editingId={editingId}
      editTitle={editTitle}
      cancelRename={cancelRename}
      subGroupFold={subGroupFold}
      childrenOf={childrenOf}
      runsOf={runsOf}
      descendantCount={descendantCount}
      onToggleSelect={toggleSelect}
      onSelectSession={selectSidebarSession}
      onStartRename={(row) => {
        setEditTitle(row.title || "");
        setEditingId(row.id);
      }}
      onEditTitleChange={setEditTitle}
      onFinishEditing={() => setEditingId(null)}
      onRename={(id, title) => void renameSession(id, title)}
      onPin={(id, pinned) => void pinSession(id, pinned)}
      onWorker={(id, worker) => void setSessionWorker(id, worker)}
      onUnread={(id, unread) => void setSessionUnread(id, unread)}
      onSetTags={(id, icon, labels) => void setSessionTags(id, icon, labels)}
      onForkSession={(id) => void forkAndOpen(id)}
      onRemoveSession={(id) => {
        // 行内删除同样要回报失败：先快照标题（乐观移除后行就没了）。
        const title =
          sessions.find((s) => s.id === id)?.title || t("session.untitled");
        void removeSession(id).then((r) => reportRemoveFailure(id, title, r));
      }}
      onClearSubsessions={requestClearSubs}
      onSetTreeCollapsed={setTreeCollapsed}
      // 存的是「新的折叠态」：当前展开 → 收起（true）。
      onToggleSubGroupFold={(key, open) => setSubGroupFold((m) => ({ ...m, [key]: !open }))}
      onDelete={setDeleteTarget}
      renderRunRow={renderRunRow}
    />
  ), [
    childrenOf, agents, activeSessionId, onWorkspace, selectMode, selected, unreadSessions,
    runningIds, compactingIds, blockedGoalIds, waitingMap, treeCollapsed, editingId, editTitle,
    subGroupFold, runsOf, descendantCount, toggleSelect, selectSidebarSession, renameSession, pinSession,
    setSessionWorker, setSessionUnread, setSessionTags, forkAndOpen, sessions, t, removeSession,
    requestClearSubs, reportRemoveFailure, setTreeCollapsed, renderRunRow,
  ]);

  const openSessionError = useCallback(() => router.push("/settings/connections/model-api"), [router]);
  // 归档插槽也是列表的浅比较输入，保持无关 shell 更新时的元素引用。
  const archiveSlot = useMemo(() => (
    <SidebarArchive
      archivedSessions={archivedSessions}
      archivedMonthGroups={archivedMonthGroups}
      hiddenIds={hiddenIds}
      open={archivedOpen}
      onToggle={() => setArchivedOpen((v) => !v)}
      query={archivedQuery}
      onQueryChange={setArchivedQuery}
      onOpenFromSearch={openSession}
      onClearArchived={() => setClearArchivedConfirm(true)}
      bulkBusy={bulkBusy}
      renderSessionRow={renderSessionRow}
    />
  ), [archivedSessions, archivedMonthGroups, hiddenIds, archivedOpen, archivedQuery, openSession, bulkBusy, renderSessionRow]);

  const { rightPanelOpen, rightPanelOpenRequest, setRightPanelOpen } = g;
  const lastRightRequest = useRef(rightPanelOpenRequest);
  // A drawer opens on an explicit action (including links to files and notices).
  // Resizing an inline panel into drawer mode leaves the composer accessible.
  useEffect(() => setDrawerOpen(false), [layout.mode, onWorkspace]);
  // 窄屏（single）右栏是整屏「详情」面板：记下打开前的面板与焦点元素（通知铃等触发项），
  // 关闭时回到原面板并把焦点还给仍可见的触发项（P10-01；此前 Esc 后一律回「聊天」，
  // 铃铛随「会话」面板隐藏，焦点落到面板切换按钮——qa-shell D3）。
  const narrowRightOrigin = useRef<{ pane: "sessions" | "chat"; trigger: HTMLElement | null } | null>(null);
  useEffect(() => {
    if (!onWorkspace || lastRightRequest.current === rightPanelOpenRequest) return;
    lastRightRequest.current = rightPanelOpenRequest;
    setFocusMode(false);
    if (single) {
      narrowRightOrigin.current = {
        pane: narrowPane === "sessions" ? "sessions" : "chat",
        trigger: document.activeElement instanceof HTMLElement ? document.activeElement : null,
      };
      setNarrowPane("details");
    }
    if (drawer) setDrawerOpen(true);
  }, [drawer, narrowPane, onWorkspace, rightPanelOpenRequest, single]);

  const openSessionWork = (target: SessionWorkTarget, trigger: HTMLButtonElement) => {
    sessionWorkOrigin.current = { sessionId: target.sessionId, trigger };
    setSessionWorkTarget(target);
    g.setRightTab("running", { manual: true });
    setRightPanelOpen(true);
  };
  const completeSessionWorkReveal = useCallback((target: SessionWorkTarget) => {
    setSessionWorkTarget((current) => current === target ? null : current);
  }, []);
  useEffect(() => {
    setSessionWorkTarget((current) => current?.sessionId === g.activeSessionId ? current : null);
    if (sessionWorkOrigin.current?.sessionId !== g.activeSessionId) sessionWorkOrigin.current = null;
  }, [g.activeSessionId]);

  // toPane：用户显式点了某个面板按钮（如「聊天」）时回该面板，否则回打开前的面板。
  const closeRight = useCallback((toPane?: "sessions" | "chat") => {
    setDetailsExpanded(false);
    setSessionWorkTarget(null);
    const back = narrowRightOrigin.current;
    narrowRightOrigin.current = null;
    if (single) {
      setNarrowPane(toPane === "sessions" || toPane === "chat" ? toPane : (back?.pane ?? "chat"));
    } else if (drawer) setDrawerOpen(false);
    else setRightPanelOpen(false);
    const origin = sessionWorkOrigin.current;
    sessionWorkOrigin.current = null;
    const restoreFocus = () => {
      const trigger = origin?.sessionId === g.activeSessionId
        ? origin?.trigger
        : (single ? back?.trigger : null);
      const fallback = single ? narrowChatRef.current : detailsToggleRef.current;
      // 触发项已隐藏（面板收起）时不抢焦点，落到可见的兜底按钮。
      (trigger?.getClientRects().length ? trigger : fallback)?.focus({ preventScroll: true });
    };
    // In single-pane and expanded mode the chat trigger is hidden until the commit.
    requestAnimationFrame(restoreFocus);
  }, [drawer, g.activeSessionId, setRightPanelOpen, single]);
  const toggleRight = useCallback(() => {
    if (showRight) closeRight();
    else if (single) setNarrowPane("details");
    else if (drawer) setDrawerOpen(true);
    else setRightPanelOpen(!rightPanelOpen);
  }, [closeRight, drawer, rightPanelOpen, setRightPanelOpen, showRight, single]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!onWorkspace || e.defaultPrevented) return;
      if (e.key === "Escape" && (drawer || single) && showRight && !expanded) {
        const right = document.getElementById("workspace-details");
        if (e.target instanceof Node && right?.contains(e.target)) {
          e.preventDefault();
          closeRight();
        }
      }
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key === "\\") {
        e.preventDefault();
        if (focused) setFocusMode(false);
        else toggleRight();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [closeRight, drawer, expanded, focused, onWorkspace, showRight, single, toggleRight]);

  // ⌘N → home (new session is created lazily on first send); ⌘K → session
  // search. Global on purpose: reachable from settings/kb/workflows too.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      // The /pin window mounts AppShell only for its hooks — navigation
      // shortcuts must not hijack it (⌘↵/Esc belong to PinApp there).
      if (window.location.pathname === "/pin") return;
      if (!(e.metaKey || e.ctrlKey) || e.shiftKey || e.altKey) return;
      const k = e.key.toLowerCase();
      if (k === "n") {
        e.preventDefault();
        setActiveSessionForNav(null);
        if (window.location.pathname !== "/") router.push("/");
      } else if (k === "k") {
        e.preventDefault();
        setSearchOpen(true);
      } else if (k === "f") {
        // ⌘F 会话内搜索（session-find-bar-design §6.1）：经 window 事件转发
        // 给 ChatStream 的 useSessionFind；⌘K modal 打开时不响应（门控）。
        if (searchOpen) return;
        e.preventDefault(); // 接管：WKWebView 无原生 find；兜住 dev Chrome 原生 Ctrl+F
        window.dispatchEvent(new CustomEvent("ginno:find-open"));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [setActiveSessionForNav, router, searchOpen]);

  // Backspace 不触发页面后退（2026-10-11 用户反馈）。macOS WKWebView 的
  // 默认行为：非可编辑焦点处按 Backspace = history.back()，在 Tauri 壳里
  // 会把用户「弹」回上一个路由。输入框/文本域/contentEditable（含
  // CodeMirror 类编辑器）里的退格是删字符，必须放行；带修饰键的组合
  // （Cmd/Ctrl/Alt+Backspace）不是后退路径，也不拦。
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Backspace" || e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Floating quick-chat window (docs/floating-window-design.md §4 Phase 3):
  // the /pin route renders PinApp bare — no sidebar, workspace, or ChatStream.
  // Placed after every hook so the rules-of-hooks order is untouched; the
  // effects above are inert on /pin (workspace-gated or bridge registration
  // the pin window can also use).
  if (pathname === "/pin") return <>{children}</>;

  return (
    <div data-workspace-shell className={`relative flex h-screen w-full overflow-hidden bg-base text-txt ${onWorkspace || onTeamSpace ? "max-sm:pt-14" : ""}`}>
      {(onWorkspace || onTeamSpace) && <nav aria-label={t("workspacePane.label")}
        className="absolute inset-x-0 top-0 flex h-14 items-center gap-2 border-b border-line bg-panel px-2 sm:hidden">
        {(["sessions", "chat", "details"] as const).map((pane) => <button key={pane} type="button"
          ref={pane === "chat" ? narrowChatRef : undefined}
          aria-pressed={narrowPane === pane} onClick={() => {
            if (pane === "chat" && narrowPane === "details") closeRight("chat");
            else setNarrowPane(pane);
          }}
          className="min-h-11 flex-1 rounded-lg px-2 text-sm text-muted aria-pressed:bg-card aria-pressed:text-txt">
          {t(`workspacePane.${pane}`)}
        </button>)}
      </nav>}
      {/* left nav */}
      {/* 团队空间窄屏：切到「会话」面板时显示侧栏（双入口可达），其余面板收起。 */}
      <aside id="workspace-sessions" data-workspace-pane="sessions"
        className={`min-h-0 shrink-0 select-none flex-col border-r border-line bg-panel ${
          onWorkspace
            ? `${(single ? narrowPane === "sessions" : showSidebar) ? "flex" : "hidden"} ${narrowPane !== "sessions" ? "max-sm:hidden" : ""}`
            : `flex ${onTeamSpace && narrowPane === "sessions" ? "" : "max-sm:hidden"}`
        }`}
        style={{ width: single ? "100%" : layout.left }}>
        <SidebarHeader
          groupView={groupView}
          onGroupViewChange={setGroupView}
          space={pathname.startsWith("/team") ? "team" : "agents"}
          teamHref="/team"
          teamBadge={teamBadge}
          teamLabel={t("space.team")}
          agentsSpaceLabel={t("space.agents")}
          onAgentsSpace={returnFromTeam}
          scrollRef={sidebarScrollRef}
          onScroll={onSidebarScroll}
          filterQuery={sidebarFilter}
          onFilterQueryChange={setSidebarFilter}
          filteredCount={filteredSessions.length}
          totalCount={g.sessions.length}
          archiveCandidatesCount={archiveCandidates.length}
          bulkBusy={bulkBusy}
          onArchiveAll={() => setArchiveAllConfirm(true)}
          selectMode={selectMode}
          onToggleSelectMode={() => {
            if (selectMode) {
              exitSelect();
            } else {
              setEditingId(null);
              setBulkNotice([]);
              setBulkError(null);
              setSelectMode(true);
            }
          }}
          onNewSession={onNewSession}
          onSearch={() => setSearchOpen(true)}
          agents={g.agents}
          peers={sidebarPeers}
          agentFilter={agentFilter}
          onAgentFilterChange={setAgentFilter}
        >
          <SidebarSessionList
            pinnedSessions={pinnedSessions}
            sessionGroups={sessionGroups}
            projectGroups={projectGroups}
            agentGroups={agentGroups}
            expandedAgentGroups={expandedAgentGroups}
            onToggleAgentGroup={toggleAgentGroup}
            onOpenAgentDraft={openAgentDraft}
            onOpenAgentHome={openAgentHome}
            unassignedLabel={t("groups.unassigned")}
            agents={g.agents}
            groupView={groupView}
            groupLabel={groupLabel}
            childrenOf={childrenOf}
            renderSessionRow={renderSessionRow}
            ready={g.ready}
            sessionsCount={g.sessions.length}
            sortedCount={sortedSessions.length}
            sessionError={g.sessionError}
            onOpenSessionError={openSessionError}
          >
            {archiveSlot}
          </SidebarSessionList>
        </SidebarHeader>

        {/* 批量动作提示 + 多选操作条（P1-4） */}
        <SidebarBulkBar
          selectMode={selectMode}
          selectedCount={selected.size}
          selectedArchivedCount={selectedArchivedIds.length}
          bulkBusy={bulkBusy}
          bulkNotice={bulkNotice}
          bulkError={bulkError}
          onDismissNotice={() => setBulkNotice([])}
          onDismissError={() => setBulkError(null)}
          onExitSelect={exitSelect}
          onArchive={() => void runBulk("archive")}
          onUnarchive={() => void runBulk("unarchive")}
          onRequestDelete={() => setBulkDeleteConfirm(true)}
          onRestoreArchived={() => {
            const ids = selectedArchivedIds;
            setArchivedQuery("");
            void runBulk("unarchive", ids);
          }}
          onRequestArchivedDelete={() => setArchivedDeleteConfirm(true)}
        />

        <SidebarFooter
          onTeam={onTeam}
          onDelegatedInbox={onDelegatedInbox}
          delegatedInboxProject={session?.project_slug ?? "default"}
          instinctAgentId={session ? (session.agent_id ?? null) : (g.draftAgentId ?? g.defaultAgentId)}
          onConnectors={onConnectors}
          onScheduled={onScheduled}
          onTasks={onTasks}
          onKb={onKb}
          onInstincts={onInstincts}
          onWorkflows={onWorkflows}
          onSettings={onSettings}
          connectorDot={connectorDot}
          scheduleDot={scheduleDot}
          scheduleRunning={scheduleRunning}
          scheduleUnseen={scheduleUnseen}
        />
      </aside>

      {onWorkspace && showSidebar && <PanelResizer
        ariaLabel={t("layout.resizeSessions")}
        className="max-sm:hidden"
        onDrag={(delta) => layout.setLeftPreference((previous) => {
          const current = Math.min(previous, layout.leftMax);
          const next = Math.min(current + delta, layout.leftMax);
          return next === current ? previous : next;
        })}
        onReset={() => layout.setLeftPreference(SESSION_WIDTH_DEFAULT)}
      />}
      <main className={`flex min-h-0 min-w-0 flex-1 flex-col ${(onWorkspace || onTeamSpace) && single && narrowPane === "sessions" ? "hidden" : ""}`}>
        {!onWorkspace && <Link href="/" className="shrink-0 border-b border-line px-4 py-2.5 text-sm text-muted sm:hidden">
          {t("layout.backToWorkspace")}
        </Link>}
        {/* Workspace: always mounted so ChatStream refs (WS, store, error cards)
            survive navigating to /settings or /kb and back. Hidden off-route.
            打开 run 视图时同样用 hidden（不卸载）——会话流的 WS/草稿等 ref 状态
            在回看运行期间保持存活。 */}
        <div className={`min-h-0 min-w-0 flex-1 flex-col ${onWorkspace && !g.activeScheduleRunId ? "flex" : "hidden"}`}>
          {!single && <div role="toolbar" aria-label={t("layout.label")} className="flex shrink-0 items-center gap-1 border-b border-line bg-panel px-2 py-0.5 max-sm:hidden">
            <button type="button" className="rounded p-1.5 text-muted hover:bg-card2 aria-pressed:bg-card2 disabled:opacity-40"
              aria-label={t("layout.sessions")} title={t("layout.sessions")} aria-controls="workspace-sessions" aria-pressed={showSidebar}
              disabled={focused || expanded} onClick={() => setSidebarCollapsed((collapsed) => !collapsed)}>
              <PanelLeft className="h-4 w-4" />
            </button>
            <button type="button" className="rounded p-1.5 text-muted hover:bg-card2 aria-pressed:bg-card2"
              aria-label={t("layout.focus")} title={t("layout.focus")} aria-pressed={focused} onClick={() => setFocusMode((enabled) => !enabled)}>
              <Focus className="h-4 w-4" />
            </button>
            <button ref={detailsToggleRef} type="button" className="ml-auto rounded p-1.5 text-muted hover:bg-card2 aria-expanded:bg-card2 disabled:opacity-40"
              aria-label={t("layout.details")} title={t("layout.details")} aria-expanded={showRight} aria-controls="workspace-details"
              disabled={focused} onClick={toggleRight}>
              <PanelRight className="h-4 w-4" />
            </button>
          </div>}
          <div className="relative flex min-h-0 min-w-0 flex-1">
            <div data-workspace-pane="chat" className={`min-h-0 min-w-0 flex-1 flex-col ${
              g.activeRunId || g.activeScheduleRunId || expanded || (single && narrowPane === "details") ? "hidden" : "flex"
            }`}>
              {runtimeStale && (
                <div className="flex items-center gap-2 border-b border-red/40 bg-red/[0.04] px-4 py-2 text-xs">
                  <span className="selectable font-medium text-red">{t("runtimeStale.title")}</span>
                  <span className="selectable text-muted">{t("runtimeStale.hint")}</span>
                  <button
                    onClick={dismissRuntimeStale}
                    className="ml-auto shrink-0 rounded border border-line px-2 py-0.5 text-faint hover:text-txt"
                  >
                    {t("runtimeStale.dismiss")}
                  </button>
                </div>
              )}
              {/* settings.json 损坏（契约 §1 health 三态）：app 级紧凑提示——
                  主页不弹恢复流程全文，给「保存已锁定 + 查看恢复步骤」入口即可；
                  完整流程在设置页顶部（SettingsView 的 panel 横幅）。 */}
              <SettingsCorruptBanner variant="app" />
              {session && (
                <TopBar
                  session={session}
                  agent={agent}
                  running={runningIds.has(session.id)}
                  waiting={Object.hasOwn(waitingMap, session.id)}
                  compacting={compactingIds.has(session.id)}
                  usage={usage}
                  context={contextState}
                  delegated={<DelegatedLauncher surface={delegated.surface} />}
                />
              )}
              <div className={`${delegatedStyles.layout} relative flex min-h-0 min-w-0 flex-1`}>
                <div className={`${delegated.surface.target ? delegatedStyles.covered : ""} flex min-h-0 min-w-0 flex-1`}>
                  <ChatStream
                    session={session}
                    onUsageChange={(turn) =>
                      setUsageDelta((d) => ({
                        input_tokens: (d?.input_tokens ?? 0) + turn.input_tokens,
                        output_tokens: (d?.output_tokens ?? 0) + turn.output_tokens,
                        cache_read_tokens: (d?.cache_read_tokens ?? 0) + turn.cache_read_tokens,
                        cache_creation_tokens: (d?.cache_creation_tokens ?? 0) + turn.cache_creation_tokens,
                        calls: (d?.calls ?? 0) + 1,
                      }))
                    }
                    onContextChange={setContextState}
                    onOpenGoal={() => setGoalSessionModal(true)}
                    delegated={delegated}
                    onSocketLive={setDelegatedConnected}
                    onOpenSessionWork={openSessionWork}
                    homeCover={homeVisible ? (
                      <SessionRace sessions={g.sessions} reloadSessions={reloadSessions} onOpen={openRaceSession}
                        activity={{ runningIds, compactingIds, blockedGoalIds, waitingMap, activityStatus }} />
                    ) : undefined}
                  />
                </div>
                <DelegatedPanel surface={delegated.surface} ownerTitle={session?.title ?? ""} onQuote={delegated.quote} />
              </div>
            </div>
            {/* run 视图：workflow 运行的中央回看区（RunSubSessionView 自取数据） */}
            {g.activeRunId && onWorkspace && (
              <div className={`${expanded || (single && narrowPane === "details") ? "hidden" : "flex"} min-w-0 flex-1 flex-col`}>
                <RunSubSessionView runId={g.activeRunId} />
              </div>
            )}
            {/* Right panel or its collapsed edge dock (right-panel-redesign.md) */}
            <div id="workspace-details" className={!showRight ? "hidden" : expanded || single
              ? "flex min-w-0 flex-1"
              : drawer ? "absolute inset-y-0 right-0 z-30 flex max-w-full shadow-xl" : "contents max-sm:hidden"}>
              {(showRight || rightPanelOpen) && <RightPanel
                width={Math.max(0, rightWidth)}
                maxWidth={rightMax}
                fullWidth={expanded || single}
                visible={showRight && onWorkspace}
                resizable={!single && !drawer && !expanded}
                expanded={expanded}
                focusOnOpen={(drawer || single) && showRight && !expanded}
                sessionWorkTarget={showRight ? sessionWorkTarget : null}
                onSessionWorkReveal={completeSessionWorkReveal}
                onExpand={single ? undefined : () => setDetailsExpanded((value) => !value)}
                onCollapse={closeRight}
              />}
            </div>
            {!showRight && !focused && !drawer && !single && <RightDock />}
          </div>
        </div>
        {/* Non-workspace routes (settings, kb, workflows, scheduled)。定时回放期间
            用 CSS hidden（不卸载）——/scheduled 的页签/过滤/时间条日期在「返回」后
            无缝还原（同工作区的 hidden 不卸载骨架，§3.6）。 */}
        {!onWorkspace && (
          <div className={`min-h-0 min-w-0 flex-1 ${g.activeScheduleRunId ? "hidden" : "flex"}`}>{children}</div>
        )}
        {/* 定时任务回放（scheduled-tasks-design §3.6）：与 run 视图互斥，挂载在
            main 顶层——/scheduled 里点执行记录也直接全屏回看，不离开当前路由；
            返回即还原（children/工作区都只是被 hidden，状态无损）。 */}
        {g.activeScheduleRunId && g.activeScheduleRun && (
          <div className="flex min-h-0 min-w-0 flex-1 flex-col">
            <ScheduleRunView run={g.activeScheduleRun} />
          </div>
        )}
      </main>

      {/* 文件预览弹层（FileViewer）：fixed 全局 modal，挂在 main 顶层——
          2026-11-08 修复：原挂工作区行内，/scheduled 等非工作区路由（或定时
          回放/RunSubSessionView 期间）工作区行被 CSS hidden，display:none
          祖先连 fixed 子层一起吃掉——定时任务实例里点 artifact「点不开」、
          切回 session 又突然显示。预览是全局 store 状态，弹层就该全应用常驻。 */}
      <FileViewer />

      {/* 右下角统一通知容器（notice-unification-design.md §2.2/§4）：全应用唯一
          悬浮 toast 层，fixed 定位类只在这里持有。NoticeHost（notice 总线）与
          DevSwapCard（持久交互卡，非 toast）作为流式子元素在此堆叠，天然避让
          不重叠；容器壳 pointer-events-none，子层各自恢复 pointer-events-auto。 */}
      <div className="pointer-events-none fixed bottom-6 right-6 z-50 flex flex-col items-end gap-2">
        <NoticeHost />
        <DevSwapCard />
      </div>

      {goalSessionModal && (
        <GoalEditor
          initial=""
          title={t("goalSession.title")}
          onClose={() => setGoalSessionModal(false)}
          onSubmit={onGoalSession}
        />
      )}

      {searchOpen && (
        <SessionSearchModal
          onClose={() => setSearchOpen(false)}
          onOpen={openSession}
          memory={searchMemoryRef.current}
          onRemember={(m) => { searchMemoryRef.current = m; }}
        />
      )}

      <SidebarConfirmModals
        archiveAllConfirm={archiveAllConfirm}
        archiveCandidateCount={archiveCandidates.length}
        onCancelArchiveAll={() => setArchiveAllConfirm(false)}
        onConfirmArchiveAll={() => void archiveAll()}
        bulkDeleteConfirm={bulkDeleteConfirm}
        selectedCount={selected.size}
        onCancelBulkDelete={() => setBulkDeleteConfirm(false)}
        onConfirmBulkDelete={() => {
          setBulkDeleteConfirm(false);
          void runBulk("delete");
        }}
        archivedDeleteConfirm={archivedDeleteConfirm}
        selectedArchivedCount={selectedArchivedIds.length}
        onCancelArchivedDelete={() => setArchivedDeleteConfirm(false)}
        onConfirmArchivedDelete={() => {
          const ids = selectedArchivedIds;
          setArchivedDeleteConfirm(false);
          setArchivedQuery("");
          void runBulk("delete", ids);
        }}
        clearArchivedConfirm={clearArchivedConfirm}
        clearArchivedCount={archivedSessions.length}
        onCancelClearArchived={() => setClearArchivedConfirm(false)}
        onConfirmClearArchived={() => {
          // 快照当前列表里的全部已归档 id（archivedSessions 已含 agent 筛选/
          // 隐藏过滤，即「所见即所清」）；被引用的由后端跳过并列在提示条。
          const ids = archivedSessions.map((s) => s.id);
          setClearArchivedConfirm(false);
          setArchivedQuery("");
          void runBulk("delete", ids);
        }}
        deleteTarget={deleteTarget}
        descendantCount={descendantCount}
        onCancelDelete={() => setDeleteTarget(null)}
        onConfirmDelete={confirmDelete}
        clearSubsTarget={clearSubsTarget}
        onCancelClearSubs={() => setClearSubsTarget(null)}
        onConfirmClearSubs={confirmClearSubs}
      />
    </div>
  );
}
