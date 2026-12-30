"use client";

import { openWaitingChild } from "@/components/shell/taskNavigation";
import { useTranslations } from "next-intl";
import { BotOff, Check, ChevronDown, CircleAlert, Hourglass, ListX, Square, SquareMinus, Trash2 } from "lucide-react";
import { memo, useId, useState } from "react";
import { splitSidebarTitle } from "./sidebarSessions";
import styles from "./SidebarSessionRow.module.css";
import { SessionActivityIndicator } from "./SessionActivityIndicator";
import { RowFanMenu } from "@/components/shell/RowFanMenu";
import { SessionContextMenu } from "@/components/shell/SessionContextMenu";
import { SessionTagsPanel } from "@/components/shell/SessionTagsPanel";
import { clearableSubsessions } from "@/components/shell/subsessionClear";
import * as api from "@/lib/runtime";
import { agentHex } from "@/lib/theme";
import { relTime } from "@/lib/utils";
import { AgentIcon } from "@/components/icons";
import type { AgentConfig, SessionMeta, WorkflowRun } from "@/lib/types";
import { foldLabels } from "@/lib/sessionTags";
import { SessionTagIcon } from "@/components/shell/sessionTagIcons";
import {
  SUBAGENT_BUCKET_ORDER,
  subagentSessionBucket,
  useStatusLabel,
} from "@/components/chat/blocks";

/** 运行中图标（2026-12-27 用户：彩色的 ongoing 绿色播放键）——绿色渐变
 *  实心圆 + 白色播放三角，取代旧的青色空心 CircleDot。 */
function RunningPlayIcon(props: React.SVGProps<SVGSVGElement>) {
  const gid = `run-play-${useId().replace(/[^a-zA-Z0-9]/g, "")}`;
  return (
    <svg viewBox="0 0 16 16" aria-hidden {...props}>
      <defs>
        <linearGradient id={gid} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#6ee787" />
          <stop offset="1" stopColor="#16a34a" />
        </linearGradient>
      </defs>
      <circle cx="8" cy="8" r="7" fill={`url(#${gid})`} />
      <path d="M6.4 4.7 11.4 8l-5 3.3V4.7Z" fill="#fff" />
    </svg>
  );
}

/** 运行时长（秒 → 33m / 1h05m / 45s），与 SubagentBoard.subagentElapsed 同格式。 */
function taskElapsed(sinceSec: number): string {
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - sinceSec));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  return `${Math.floor(sec / 3600)}h${Math.floor((sec % 3600) / 60)}m`;
}

const taskIcons = {
  done: [Check, "text-muted"],
  failed: [CircleAlert, "text-red"],
  stopped: [SquareMinus, "text-muted"],
  waiting: [Hourglass, "text-yellow"],
  summarizing: [Hourglass, "text-muted"],
  running: [RunningPlayIcon, "text-[var(--st-running)]"],
} as const;

export interface SidebarSessionRowProps {
  s: SessionMeta;
  depth?: number;
  childRows?: SessionMeta[];
  /** 归档区的行整体压暗（仍可点击打开/恢复）。只在归档区顶层行传。 */
  dimmed?: boolean;
  agents: AgentConfig[];
  activeSessionId: string | null;
  onWorkspace: boolean;
  selectMode: boolean;
  selected: Set<string>;
  unreadSessions: Record<string, number>;
  /** 运行中 turn 的会话 id 集（running-indicator-design §1，/api/running
   *  5s 轮询，AppShell 持有）。子会话行不叠加（已有独立的状态图标）。 */
  runningIds?: ReadonlySet<string>;
  compactingIds?: ReadonlySet<string>;
  blockedGoalIds?: ReadonlySet<string>;
  /** 停在 ask_user/权限 interrupt 等应答的会话（sid → kind）。侧栏行按 kind
   *  渲染琥珀「等待回答」图标——运行指示之外的最高优先级提示。 */
  waitingMap?: Record<string, string>;
  treeCollapsed: Record<string, boolean>;
  editingId: string | null;
  editTitle: string;
  cancelRename: React.MutableRefObject<boolean>;
  subGroupFold: Record<string, boolean>;
  childrenOf: Map<string, SessionMeta[]>;
  runsOf: Map<string, WorkflowRun[]>;
  descendantCount: (id: string) => number;
  onToggleSelect: (id: string) => void;
  /** 打开会话：setActiveSession + 必要时路由回工作区。 */
  onSelectSession: (id: string) => void;
  onStartRename: (s: SessionMeta) => void;
  onEditTitleChange: (value: string) => void;
  /** 退出行内重命名（清 editingId）。 */
  onFinishEditing: () => void;
  onRename: (id: string, title: string) => void;
  onPin: (id: string, pinned: boolean) => void;
  /** Worker 协议「接活」标注（扇形菜单入口）：main 会话行传入，其余不传
   *  （RowFanMenu 缺省不渲染该扇叶）。 */
  onWorker?: (id: string, worker: boolean) => void;
  /** Fork 扇叶：复制会话为新会话（POST /fork），成功后打开新会话。 */
  onForkSession?: (id: string) => void;
  /** Session label/icon（session-label-icon-design.md §3.2）：扇形菜单「标签
   *  与图标」面板的保存回调（PUT tags 全量覆盖；不传则不渲染该扇叶）。 */
  onSetTags?: (id: string, icon: string | null, labels: string[]) => void;
  /** 手动未读标注（2026-11-16）：右键菜单与扇形菜单共用；乐观写 s.unread
   *  （服务端 forced_unread），打开会话随 seen 清除。 */
  onUnread?: (id: string, unread: boolean) => void;
  onRemoveSession: (id: string) => void;
  /** 父行：一键清除该会话下已结束的子会话（ids = 可清的直接子会话；kept = 保留数）。 */
  onClearSubsessions?: (parent: SessionMeta, ids: string[], kept: number) => void;
  onSetTreeCollapsed: (id: string, collapsed: boolean) => void;
  /** 子会话分节折叠：显式传当前展开态（默认值由本组件决定）。 */
  onToggleSubGroupFold: (key: string, open: boolean) => void;
  onDelete: (s: SessionMeta) => void;
  renderRunRow: (r: WorkflowRun, depth: number) => React.ReactNode;
}

const SessionTitle = memo(function SessionTitle({ title, task }: { title: string; task: boolean }) {
  const parts = splitSidebarTitle(title);
  return (
    <span className={`${styles.taskTitle} relative min-w-0 truncate ${task ? "block text-[13px] leading-5 text-txt" : ""}`} title={title}>
      {parts ? (
        // Keep the accessible name contiguous without duplicating the DOM text.
        <span role="group" aria-label={title} className={styles.splitTitle}>
          <span aria-hidden className={styles.prefix}>{parts[0]}</span>
          <span aria-hidden className={styles.suffix} data-sidebar-title-end>{parts[1]}</span>
        </span>
      ) : title}
    </span>
  );
});

/** 侧栏会话行，含子会话递归树。 */
export function SidebarSessionRow(props: SidebarSessionRowProps) {
  const {
    s,
    depth = 0,
    childRows = [],
    dimmed = false,
    agents,
    activeSessionId,
    onWorkspace,
    selectMode,
    selected,
    unreadSessions,
    runningIds,
    compactingIds,
    blockedGoalIds,
    waitingMap,
    treeCollapsed,
    editingId,
    editTitle,
    cancelRename,
    subGroupFold,
    childrenOf,
    runsOf,
    descendantCount,
    onToggleSelect,
    onSelectSession,
    onStartRename,
    onEditTitleChange,
    onFinishEditing,
    onRename,
    onPin,
    onWorker,
    onForkSession,
    onSetTags,
    onUnread,
    onRemoveSession,
    onClearSubsessions,
    onSetTreeCollapsed,
    onToggleSubGroupFold,
    onDelete,
    renderRunRow,
  } = props;
  const t = useTranslations("shell");
  // 状态枚举的 key 渲染（chat.status.* 命中即译）：子会话行的状态标签经
  // hook 翻译后拼进既有 statusPrefix title 模板。
  const subStatusLabel = useStatusLabel();
  // 运行提示 tooltip 直接用 chat.status 的现有词（设计 §2）。
  const statusT = useTranslations("chat.status");

  const sel = onWorkspace && s.id === activeSessionId;
  const checked = selectMode && selected.has(s.id);
  const rowAgent = agents.find((a) => a.id === s.agent_id) ?? null;
  const hex = agentHex(rowAgent?.color);
  const editing = editingId === s.id;
  const isSub = s.type === "subagent";
  // 主会话行的运行中强提示（§2 A 强视觉）：边缘条 + 脉冲点。归档区行照常
  // 显示（运行中被手动归档是合法态，§4）；子会话行不叠加。
  const waiting = !isSub && !!waitingMap && Object.hasOwn(waitingMap, s.id);
  const compacting = !!compactingIds?.has(s.id);
  const activity = waiting ? "waiting" : compacting ? "compacting" : null;
  const running = !!runningIds?.has(s.id) && !isSub && !activity;
  // The live event can carry summarizing even though persisted metadata never does.
  const subStatus: string | undefined = s.subagent?.status;
  const subT = useTranslations("chat.subagent");
  const taskTitle = s.title || (isSub && s.subagent?.goal) || t("session.untitled");
  const isTask = isSub || s.type === "delegation";
  const taskStatus = isSub ? subStatus : isTask ? subagentSessionBucket(s) : undefined;
  // 子任务运行中 → 显示「已运行 Xm」（created 起算，随轮询实时走字）；
  // 结束态 → 显示上次更新距今。旧实现一律 relTime(updated)：updated 只在
  // 元数据落盘（spawn/状态变更）时 bump，长时间跑工具的子代理会一直停在
  // 「N 分钟前」，看着像卡死（2026-12-27 用户反馈不准）。
  const taskActive =
    taskStatus === "running" || taskStatus === "waiting" || taskStatus === "summarizing";
  const time = isTask && taskActive && s.created
    ? subT("runningFor", { time: taskElapsed(s.created) })
    : relTime(s.updated ?? s.created);
  const [StatusIcon, taskColor] = taskStatus && Object.hasOwn(taskIcons, taskStatus)
    ? taskIcons[taskStatus as keyof typeof taskIcons] : taskIcons.running;
  // 右键菜单锚点 + 行级「标签与图标」面板开合（onUnread 态取任一未读源：
  // 服务端 s.unread（含 forced）或本地 turn 结束计数——都未读时菜单显示
  // 「标为已读」，清除走 clearSessionUnread 全链）。
  const [ctxAnchor, setCtxAnchor] = useState<{ x: number; y: number } | null>(null);
  const [ctxTagsOpen, setCtxTagsOpen] = useState(false);
  const unreadNow = !!s.unread || unreadSessions[s.id] !== undefined;

  const subActive = subStatus === "running" || subStatus === "waiting" || subStatus === "summarizing";
  const runRows = runsOf.get(s.id) ?? [];
  const hasKids = childRows.length > 0 || runRows.length > 0;
  const groups = !childRows.length ? [] : SUBAGENT_BUCKET_ORDER.map((bucket) => ({
    bucket, rows: childRows.filter((child) => subagentSessionBucket(child) === bucket),
  })).filter(({ rows }) => rows.length);
  const activeKids = (groups.find(({ bucket }) => bucket === "running")?.rows.length ?? 0)
    + runRows.filter((r) => r.status === "running" || r.status === "paused").length;
  // Keep the completed count discoverable in the parent. A single click shows the rows.
  const doneOnly = !runRows.length && groups.length === 1 && groups[0].bucket === "done"
    && childRows.every((child) => !childrenOf.get(child.id)?.length && !runsOf.get(child.id)?.length);
  // 父行（非子会话行）：已结束（成功 / 失败 / 已停止）且后代皆已结束的子会话可一键清除。
  const clearInfo = !isTask && childRows.length > 0
    ? clearableSubsessions(childRows, childrenOf)
    : null;
  const isCurrent = (child: SessionMeta) => child.id === activeSessionId;
  const isUnread = (child: SessionMeta) => !isCurrent(child) && (child.unread || unreadSessions[child.id] !== undefined);
  const unreadDot = <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-violet" title={t("session.unreadHint")} />;
  const expanded = treeCollapsed[s.id] === undefined
    ? !doneOnly || childRows.length === 1 || childRows.some(isCurrent) || selectMode || !!subGroupFold[`${s.id}:done`]
    : !treeCollapsed[s.id];
  const needsInput = (row: SessionMeta) => ["user_question", "permission_request", "ask_user"].includes(waitingMap?.[row.id] ?? "");
  const pending = childRows.filter(needsInput).length;
  const taskHint = needsInput(s) ? t("session.needsInput") : taskStatus === "waiting" ? t("session.waitKids") : "";
  const summary = pending ? `${t("session.needsInput")} · ${pending}` : doneOnly ? `${subStatusLabel("done")} · ${childRows.length}`
    : activeKids ? t("session.activeKids", { count: activeKids }) : "";
  const toggleLabel = [expanded ? t("session.collapse") : t("session.expand"), summary].filter(Boolean).join(" · ");
  const openChild = () => {
    // 多选模式下行点击 = 勾选；打开会话要退出多选后再点。
    if (selectMode) {
      onToggleSelect(s.id);
      return;
    }
    if (isTask && taskStatus === "waiting") return openWaitingChild(s.id);
    onSelectSession(s.id);
  };
  // 递归子会话行：除 s/depth/childRows/dimmed 外沿用本行的全部上下文。
  const renderChildRow = (c: SessionMeta) => (
    <SidebarSessionRow
      key={c.id}
      {...props}
      s={c}
      depth={depth + 1}
      childRows={childrenOf.get(c.id) ?? []}
      dimmed={false}
    />
  );

  return (
    <div>
      {/* 右键上下文菜单（2026-11-16）：动作与扇形菜单同源（useRowActions），
          竖列 icon+label。「标签与图标」项由行级 tags 面板承载（右键菜单的
          onTags 打开它——RowFanMenu 内部那份面板独立存在，两入口不共享
          开合状态）。 */}
      <div
        onContextMenu={(e) => {
          if (editing) return; // 重命名中的行不弹菜单（textarea 原生菜单留给复制粘贴）
          e.preventDefault();
          setCtxTagsOpen(false);
          setCtxAnchor({ x: e.clientX, y: e.clientY });
        }}
        className={`nav-item group ${styles.row} text-body ${sel ? "text-txt" : ""} ${
          isTask ? "gap-1 py-1.5 pr-1" : "gap-1.5 py-1.5"
        } ${dimmed ? "opacity-60" : ""} ${activity ? "relative pr-8" : running ? "relative" : ""}`}
        style={{
          ...(sel ? { background: "rgba(99,102,241,0.14)" } : undefined),
          ...(depth > 0 ? { paddingLeft: `${Math.min(12 + depth * 12, 48)}px` } : undefined),
        }}
      >
        {/* 运行中左边缘强调条（§2）：余光可辨、不抢标题空间。2026-11-17 用户
            选定「彩虹边缘条」——流动彩虹竖条取代静态青色脉冲（Tesla 彩虹路）。
            色谱主题无关，reduced-motion 降级回 --st-running（globals.css）。 */}
        {running && (
          <span
            aria-hidden
            title={statusT("running")}
            className="running-rainbow-edge absolute left-0 top-1/2 h-[60%] w-[3px] -translate-y-1/2 rounded-full"
          />
        )}
        {activity && (
          <span className="absolute right-1.5 top-1/2 z-10 flex -translate-y-1/2">
            <SessionActivityIndicator activity={activity} />
          </span>
        )}
        {editing ? (
          <input
            autoFocus
            value={editTitle}
            onChange={(e) => onEditTitleChange(e.target.value)}
            onBlur={() => {
              if (cancelRename.current) {
                cancelRename.current = false;
                onFinishEditing();
                return;
              }
              onRename(s.id, editTitle);
              onFinishEditing();
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                onRename(s.id, editTitle);
                onFinishEditing();
              } else if (e.key === "Escape") {
                e.preventDefault();
                cancelRename.current = true; // suppress the onBlur commit
                onFinishEditing();
              }
            }}
            onClick={(e) => e.stopPropagation()}
            className="min-w-0 flex-1 rounded border border-line2 bg-base/60 px-1 text-sm text-txt outline-none focus:border-violet"
          />
        ) : (
          <>
            <button
              onClick={openChild}
              aria-current={sel ? "page" : undefined}
              onDoubleClick={(e) => {
                if (selectMode) return; // 多选模式下双击不进入重命名
                e.stopPropagation();
                onStartRename(s);
              }}
              title={[taskTitle, isTask && s.subagent?.agent_type, isTask && s.model, time].filter(Boolean).join(" · ")}
              className="flex min-w-0 flex-1 items-center gap-1.5 rounded text-left focus-visible:ring-2 focus-visible:ring-violet"
            >
              {/* 多选勾选框（P1-4）：纯指示器，点击事件由整行承接。 */}
              {selectMode && (
                <span
                  aria-hidden
                  className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
                    checked ? "border-violet bg-violet text-white" : "border-line2 text-transparent"
                  }`}
                >
                  <Check className="h-3 w-3" />
                </span>
              )}
              {isTask ? (
                <span aria-hidden={taskHint ? true : undefined} className={`shrink-0 self-start pt-1 ${taskColor}`}
                  title={t("session.statusPrefix", { status: taskHint || subStatusLabel(taskStatus) })}>
                  <StatusIcon aria-hidden className="h-3 w-3" />
                  {!taskHint && <span className="sr-only">{subStatusLabel(taskStatus)}</span>}
                </span>
              ) : s.label_icon ? (
                // 2026-11-05 用户反馈：会话设了 label icon 时，行首用 label
                // icon 替代 agent 鸭——手动分类的视觉优先于 agent 归属
                // （归属仍在 ⋯ 菜单/详情可见）。
                <SessionTagIcon id={s.label_icon} className="h-4 w-4" />
              ) : (
                // 归属由行首图标表达：agent 配置了 icon 就显示它（按 agent 色
                // 着色），未配置（或 agent 已删除）统一回退到品牌鸭。
                <span className="shrink-0" style={{ color: hex }} title={rowAgent?.name}>
                  <AgentIcon name={rowAgent?.icon} className="h-4 w-4" />
                </span>
              )}
              {isTask ? (
                <span className="min-w-0 flex-1">
                  <SessionTitle title={taskTitle} task />
                  <span className={`${styles.details} flex min-w-0 items-center gap-1.5 text-[11px] leading-4 text-muted`}>
                    {taskHint && <span className="truncate text-yellow" title={taskHint}>{taskHint}</span>}
                    {s.subagent?.mode === "fork" && (
                      <span className="truncate text-violet" title={subT("forkTitle")}>{subT("forkBadge")}</span>
                    )}
                    {s.subagent?.agent_type && (
                      <span className="truncate" title={subT("typeTitle", { type: s.subagent.agent_type })}>
                        {s.subagent.agent_type}
                      </span>
                    )}
                    {s.model && (
                      <span className="truncate" title={t("session.modelBadge", { model: s.model })}>{s.model}</span>
                    )}
                    <span className={`${styles.time} ml-auto shrink-0 tabular-nums`}>{time}</span>
                  </span>
                </span>
              ) : <SessionTitle title={taskTitle} task={false} />}
              {/* label chips：标题右、靠右收敛之前；最多 2 个 + "+N" 折叠，
                  hover title 展示全量；子会话行不渲染；无标签不占位。 */}
              {!isTask && (s.labels?.length ?? 0) > 0 && (
                <span
                  className={`${styles.labels} flex max-w-[35%] shrink-0 items-center gap-1`}
                  title={(s.labels ?? []).join(", ")}
                >
                  {foldLabels(s.labels).shown.map((l) => (
                    <span
                      key={l}
                      className="max-w-[72px] truncate rounded-full border border-line2 bg-white/[0.03] px-1.5 py-px text-[10px] leading-4 text-muted"
                    >
                      {l}
                    </span>
                  ))}
                  {foldLabels(s.labels).extra > 0 && (
                    <span className="text-[10px] leading-4 text-faint">
                      +{foldLabels(s.labels).extra}
                    </span>
                  )}
                </span>
              )}
              {/* Worker 协议「停止接活」角标（worker-protocol-design §2）：仅
                  main 行且显式关掉时渲染——接活是缺省态不标（满屏角标是
                  噪音），关掉是例外态要让状态在行内常驻可见（扇形菜单之外
                  也能一眼看出这个会话不在员工花名册）。 */}
              {s.worker === false && (!s.type || s.type === "main") && (
                <span
                  className="shrink-0 text-faint"
                  title={t("session.workerOffBadge")}
                >
                  <BotOff className="h-3 w-3" />
                </span>
              )}
              {/* 悬浮速聊窗创建的 quick 会话角标（floating-window-design.md §1.1） */}
              {s.type === "quick" && (
                <span title={t("session.quickBadge")} className="shrink-0 text-[10px] text-yellow">
                  ⚡
                </span>
              )}
              {/* 渠道会话角标（wecom-connector/dingtalk-connector）：桌面只读，
                  对话在 IM 侧进行——标题已带「企业微信/钉钉 ·」前缀，这里只标渠道名。 */}
              {s.type === "channel" && (
                <span
                  title={t("session.channelBadge", {
                    channel: s.channel === "wecom" ? "WeCom" : s.channel === "dingtalk" ? "DingTalk" : "",
                  })}
                  className={`${styles.channel} shrink-0 rounded border border-line2 px-1 text-[10px] leading-4 text-muted`}
                >
                  {s.channel === "wecom" ? "WeCom" : s.channel === "dingtalk" ? "DingTalk" : "IM"}
                </span>
              )}
              {/* 子树还有更深的后代：行尾 +N 尾标（设计 §6.1） */}
              {hasKids && descendantCount(s.id) > childRows.length && (
                <span
                  className="shrink-0 text-[10px] text-faint"
                  title={t("session.moreNested", { count: descendantCount(s.id) - childRows.length })}
                >
                  +{descendantCount(s.id) - childRows.length}
                </span>
              )}
              {/* 未读小圆点：turn 在别处跑完、还没回来读过 → 标题右侧紫点，
                  打开该会话即清除（会话行选中态本身意味着已读）。内存乐观层
                  或服务端装饰（s.unread，session_unread 单一事实源）任一命中。 */}
              <span className="ml-auto flex shrink-0 items-center gap-1.5 empty:hidden">
                {blockedGoalIds?.has(s.id) && <SessionActivityIndicator activity="goal-blocked" />}
                {running && (
                  <span
                    className="h-1.5 w-1.5 animate-pulse rounded-full"
                    style={{ background: "var(--st-running)" }}
                    title={statusT("running")}
                  />
                )}
                {(unreadSessions[s.id] !== undefined || s.unread) && !sel && unreadDot}
                {!isTask && !summary && <span className={`${styles.time} text-[11px] text-muted`}>{time}</span>}
              </span>
            </button>
            {/* 行内动作（展开/置顶/改名/删除）在多选模式下整体隐去，避免
                误触单条删除；子会话的停止/清除同理。 */}
            <span className={`flex shrink-0 items-center gap-0.5 ${selectMode ? "hidden" : ""}`}>
              {hasKids && (
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    // 存的是「新的折叠态」：当前展开 → 收起（true）。
                    onSetTreeCollapsed(s.id, expanded);
                  }}
                  aria-label={toggleLabel}
                  aria-expanded={expanded}
                  title={toggleLabel}
                  className="flex min-h-7 min-w-7 items-center justify-center gap-1 rounded px-1 text-xs tabular-nums text-muted hover:bg-card2 hover:text-txt focus-visible:ring-2 focus-visible:ring-violet"
                >
                  {!expanded && childRows.some(isUnread) && unreadDot}
                  {pending ? <><CircleAlert aria-hidden className="h-3 w-3 text-yellow" />{pending}</>
                    : doneOnly ? <><Check aria-hidden className="h-3 w-3" />{childRows.length}</>
                    : activeKids > 0 && <><RunningPlayIcon className="h-3 w-3" />{activeKids}</>}
                  <ChevronDown
                    className={`h-3.5 w-3.5 transition-transform ${expanded ? "" : "-rotate-90"}`}
                  />
                </button>
              )}
              {isSub || s.type === "delegation" ? (
                // 子会话行 hover 入口（P2 共享契约 4）：运行中/等待 → 停止
                // （HTTP 端点，running 走协作式停止、waiting 级联停后代；
                // 状态刷新依赖既有 subagent.status 事件）；结束态 → 清除行
                // （删除该子会话）。delegation 回放同属子会话家族——不进
                // 父会话的 pin/重命名/删除组（pin 对子会话是死按钮，
                // 2026-10-12 用户定稿子会话一律无 pin）。
                subActive ? (
                  <button
                    onClick={(e) => {
                      e.stopPropagation();
                      void api.stopSession(s.id).catch(() => {
                        /* 端点不可达——状态仍以 subagent.status 事件为准 */
                      });
                    }}
                    aria-label={t("session.stop")}
                    title={t("session.stopHint")}
                    className={`${styles.action} rounded p-1.5 text-muted opacity-0 focus-visible:opacity-100 transition-opacity hover:bg-card2 hover:text-yellow group-hover:opacity-100`}
                  >
                    <Square className="h-3 w-3" />
                  </button>
                ) : (
                  <button
                    onClick={(e) => {
                      e.stopPropagation();
                      onRemoveSession(s.id);
                    }}
                    aria-label={t("session.clearSub")}
                    title={t("session.clearSubHint")}
                    className={`${styles.action} rounded p-1.5 text-muted opacity-0 focus-visible:opacity-100 transition-opacity hover:bg-card2 hover:text-red group-hover:opacity-100`}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                )
              ) : (
                <>
                  {clearInfo && clearInfo.ids.length > 0 && onClearSubsessions && (
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        onClearSubsessions(s, clearInfo.ids, clearInfo.kept);
                      }}
                      aria-label={t("session.clearFinished", { count: clearInfo.ids.length })}
                      title={t("session.clearFinishedHint", { count: clearInfo.ids.length })}
                      className={`${styles.action} rounded p-1.5 text-muted opacity-0 transition-opacity hover:bg-card2 hover:text-red focus-visible:opacity-100 group-hover:opacity-100`}
                    >
                      <ListX className="h-3.5 w-3.5" />
                    </button>
                  )}
                  {/* 置顶/改名/删除收进扇形菜单（RowFanMenu）：行尾只留一个
                      hover 出现的 ⋯，给标题腾宽度；置顶态由「置顶」分组表达。 */}
                  <RowFanMenu
                    title={s.title || t("session.untitled")}
                    tagsIcon={s.label_icon}
                    tagsLabels={s.labels}
                    onTags={
                      onSetTags
                        ? (icon, labels) => onSetTags(s.id, icon, labels)
                        : undefined
                    }
                    pinned={!!s.pinned}
                    onPin={(pinned) => onPin(s.id, pinned)}
                    onRename={() => onStartRename(s)}
                    onDelete={() => onDelete(s)}
                    worker={s.worker !== false}
                    onWorker={
                      // 只给 main 会话行「接活」扇叶（task-typed 天生 worker、
                      // channel 是 IM 实时对话面——都无需标注）
                      onWorker && (!s.type || s.type === "main")
                        ? (w) => onWorker(s.id, w)
                        : undefined
                    }
                    forkSid={s.id}
                    onFork={
                      // Fork 扇叶：任何会话都可复制（渠道 /fork 同核心）；
                      // 正在跑的会话端点会 busy 拒绝，提示不打断。
                      onForkSession ? () => onForkSession(s.id) : undefined
                    }
                    unread={unreadNow}
                    onUnread={onUnread ? (u) => onUnread(s.id, u) : undefined}
                    clearSubs={clearInfo?.ids.length ?? 0}
                    onClearSubs={clearInfo && clearInfo.ids.length && onClearSubsessions
                      ? () => onClearSubsessions(s, clearInfo.ids, clearInfo.kept)
                      : undefined}
                  />
                </>
              )}
            </span>
          </>
        )}
      </div>
      {hasKids && expanded && (
        <div className="space-y-0.5">
          {childRows.length > 1 && !doneOnly
            ? groups.map(({ bucket, rows }) => {
                const key = `${s.id}:${bucket}`;
                const open = subGroupFold[key] ?? (bucket !== "done" || rows.some(isCurrent));
                const label = subStatusLabel(bucket);
                const [, color] = taskIcons[bucket];
                // 运行中分节标题：流动彩虹字（2026-12-27 用户），与侧栏
                // running-rainbow-edge 同色谱；其余分节沿用状态色。
                const labelClass = bucket === "running" ? "running-rainbow-text" : color;
                return (
                  <div key={bucket}>
                    <button
                      onClick={() => onToggleSubGroupFold(key, open)}
                      aria-expanded={open}
                      aria-label={`${label} · ${rows.length}`}
                      style={{ paddingLeft: `${Math.min(6 + depth * 10, 36)}px` }}
                      className="flex min-h-7 w-full items-center gap-1.5 rounded text-xs text-muted hover:bg-card2/50 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-violet"
                    >
                      <ChevronDown aria-hidden className={`h-3 w-3 shrink-0 ${open ? "" : "-rotate-90"}`} />
                      <span className={labelClass}>{label}</span>
                      <span className="tabular-nums">{rows.length}</span>
                      {!open && rows.some(isUnread) && unreadDot}
                    </button>
                    {open && rows.map(renderChildRow)}
                  </div>
                );
              })
            : childRows.map(renderChildRow)}
          {runRows.map((r) => renderRunRow(r, depth + 1))}
        </div>
      )}
      {/* 右键菜单（portal fixed，锚点=鼠标点）：动作同源扇形菜单。 */}
      {ctxAnchor && (
        <SessionContextMenu
          anchor={ctxAnchor}
          onClose={() => setCtxAnchor(null)}
          pinned={!!s.pinned}
          onPin={(pinned) => onPin(s.id, pinned)}
          onRename={() => onStartRename(s)}
          onDelete={() => onDelete(s)}
          worker={s.worker !== false}
          onWorker={
            onWorker && (!s.type || s.type === "main")
              ? (w) => onWorker(s.id, w)
              : undefined
          }
          forkSid={s.id}
          onFork={onForkSession ? () => onForkSession(s.id) : undefined}
          onTags={onSetTags ? () => setCtxTagsOpen(true) : undefined}
          unread={unreadNow}
          onUnread={onUnread ? (u) => onUnread(s.id, u) : undefined}
          clearSubs={clearInfo?.ids.length ?? 0}
          onClearSubs={clearInfo && clearInfo.ids.length && onClearSubsessions
            ? () => onClearSubsessions(s, clearInfo.ids, clearInfo.kept)
            : undefined}
        />
      )}
      {/* 右键菜单入口的「标签与图标」面板（与 RowFanMenu 内那份独立）。 */}
      {ctxTagsOpen && ctxAnchor && onSetTags && (
        <SessionTagsPanel
          anchor={ctxAnchor}
          title={s.title || t("session.untitled")}
          initialIcon={s.label_icon ?? null}
          initialLabels={s.labels ?? []}
          onClose={() => setCtxTagsOpen(false)}
          onSave={(icon, labels) => onSetTags(s.id, icon, labels)}
        />
      )}
    </div>
  );
}
