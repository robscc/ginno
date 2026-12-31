"use client";

import { hasEmbeddedBrowser } from "@/lib/embeddedBrowser";
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Ellipsis, Maximize2, Minimize2, PanelRightClose } from "lucide-react";
import { useGinno, type RightTab } from "@/lib/store";
import { defaultPanelWidths } from "@/lib/store/useRightPanel";
import { PanelVisible, usePageVisible } from "./panelPolling";
import { useRightPanelDrag } from "./useRightPanelDrag";
import { RIGHT_TAB_BY_ID } from "@/lib/rightTabs";
import { subscribeUnreadCount } from "@/lib/notice";
import {
  refreshTasksCounts,
  setTasksCountsPollMs,
  subscribeTasksCounts,
  TASKS_COUNTS_OPEN_PANEL_POLL_MS,
  TASKS_COUNTS_POLL_MS,
  tasksCountsSnapshot,
} from "@/lib/tasksCounts";
import { PanelResizer } from "@/components/workflow/studio/PanelResizer";
import { BrowserPanel } from "./BrowserPanel";
import { CodePanel } from "./code/CodePanel";
import { ModPaneHost } from "./ModPaneHost";
import { TasksOverviewPanel } from "./TasksOverviewPanel";
import { SessionResources } from "./SessionResources";
import { SessionWorkSection } from "./SessionWorkSection";
import type { SessionWorkTarget } from "@/components/chat/sessionWork";
import { WorkflowPanel } from "./WorkflowPanel";
import { ArtifactsPanel } from "./ArtifactsPanel";
import { MemoryPanel } from "./MemoryPanel";
import { SynthesisPanel } from "./SynthesisPanel";
import { NoticeInboxPanel } from "@/components/notice/NoticeInboxPanel";

// The tab registry — order, labels, icons — lives in `@/lib/rightTabs`: the
// store derives the visible list from it and Settings → 通用设置 reorders it.
// This strip and the collapsed dock both render `g.visibleRightTabs`, so a
// user's order/visibility choice applies to both affordances at once.

export function RightPanel({
  width, maxWidth, fullWidth, visible, resizable, expanded, focusOnOpen,
  sessionWorkTarget, onSessionWorkReveal, onExpand, onCollapse, onBrowserSession,
}: {
  width: number;
  maxWidth: number;
  fullWidth: boolean;
  visible: boolean;
  resizable: boolean;
  expanded: boolean;
  focusOnOpen: boolean;
  sessionWorkTarget: SessionWorkTarget | null;
  onSessionWorkReveal: (target: SessionWorkTarget) => void;
  onExpand?: () => void;
  onCollapse: () => void;
  onBrowserSession: (sid: string) => void;
}) {
  const g = useGinno();
  // i18n：t 角标 title 等面板框架文案，tb 角标文案，tn 右栏名与 tab 名
  const t = useTranslations("right.panel");
  const tb = useTranslations("right.badges");
  const tn = useTranslations("right");
  const tab = g.rightTab;
  const pageVisible = usePageVisible();
  const panelVisible = visible && pageVisible;
  const runningVisible = panelVisible && tab === "running";
  // PERF-10A：拖动期间只更新本组件内的局部宽度（rAF 合帧），松手才把最终值
  // 提交到全局 store，避免每个 pointermove 都广播整棵应用树。tab 切换/卸载/
  // pointercancel 会丢弃未提交的预览。
  const { displayWidth, onDragStart, onDrag, onDragEnd, onDragCancel, onReset } =
    useRightPanelDrag({
      width,
      maxWidth,
      tab,
      onCommit: g.setRightPanelWidth,
    });
  // 通知 tab 未读数（badge 口径：countInBadge:false 的 session 投影不计）。
  const [noticeUnread, setNoticeUnread] = useState(0);
  useEffect(() => subscribeUnreadCount(setNoticeUnread), []);
  // 「运行」tab 总徽标 = 六类活动总数（tasks-overview §2.2）。面板未挂载时
  // 徽标也要活着。2026-11-21 性能修复：改走轻量 lib/tasksCounts hub（30s
  // 轮询 /api/tasks/counts，服务端 mtime 增量索引）；面板打开期间降到 5s
  // 快轮询（停止动作后徽标 ≤5s 收敛），关闭恢复 30s。明细列表仍走既有
  // tasksOverview 订阅（TasksOverviewPanel 挂载时自起）。
  // 2026-11-21 分类修订：徽标 tooltip/aria 携带三档 breakdown（执行中/等你
  // 处理/已排期）——不进面板就能分清三类；旧 sidecar 无 phases 时退回纯总数。
  const [runningCounts, setRunningCounts] = useState(() => tasksCountsSnapshot().counts);
  useEffect(() => subscribeTasksCounts((s) => setRunningCounts(s.counts)), []);
  const runningTotal = runningCounts.total;
  const runningPhases = runningCounts.phases;
  const runningBadgeTitle = runningPhases
    ? tb("runningBreakdown", {
        n: runningTotal,
        running: runningPhases.running,
        waiting: runningPhases.waiting,
        scheduled: runningPhases.scheduled,
      })
    : tb("running", { n: runningTotal });
  useEffect(() => {
    setTasksCountsPollMs(
      runningVisible ? TASKS_COUNTS_OPEN_PANEL_POLL_MS : TASKS_COUNTS_POLL_MS,
    );
    if (runningVisible) void refreshTasksCounts();
    return () => setTasksCountsPollMs(TASKS_COUNTS_POLL_MS);
  }, [runningVisible]);
  // Budget for both header controls, plus the space between tab buttons.
  const tabSpace = displayWidth - 76;
  const iconWidth = 36;
  const labelWidth = 98;
  const runningWidth = Math.min(144, Math.max(96, tabSpace - 2 * iconWidth));
  const showRunningBadge = runningTotal > 0 && g.visibleRightTabs.includes("running");
  const extraForRunning = showRunningBadge ? runningWidth - labelWidth : 0;
  const compact = g.visibleRightTabs.length * labelWidth + extraForRunning > tabSpace;
  const tabWidth = (id: RightTab) => id === "running" && showRunningBadge ? runningWidth : compact ? iconWidth : labelWidth;
  const allTabsFit = g.visibleRightTabs.reduce((total, id) => total + tabWidth(id), 0) <= tabSpace;
  const keptTabs = new Set<RightTab>([tab]);
  let remaining = tabSpace - iconWidth - tabWidth(tab); // reserve the More button
  if (!allTabsFit) {
    // Preserve the selected tab and the activity counts before filling the remaining slots.
    const priority = showRunningBadge ? ["running" as const, ...g.visibleRightTabs] : g.visibleRightTabs;
    for (const id of priority) {
      const needed = tabWidth(id);
      if (keptTabs.has(id) || needed > remaining) continue;
      keptTabs.add(id);
      remaining -= needed;
    }
  }
  const inlineTabs = allTabsFit ? g.visibleRightTabs : g.visibleRightTabs.filter((id) => keptTabs.has(id));
  const overflowTabs = g.visibleRightTabs.filter((id) => !inlineTabs.includes(id));
  const [moreOpen, setMoreOpen] = useState(false);
  const moreButton = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (focusOnOpen) closeButton.current?.focus({ preventScroll: true });
  }, [focusOnOpen]);

  const renderTab = (id: RightTab, inOverflow = false) => {
    const meta = RIGHT_TAB_BY_ID[id];
    const Ic = meta.icon;
    // Workflow tab badge (work item E): yellow = waiting for a human
    // answer (strongest signal, P1), blue = active runs (pulsing),
    // red = failures the user hasn't looked at yet.
    const showHuman = meta.id === "workflow" && g.pendingHumanCount > 0;
    const showActive = meta.id === "workflow" && g.activeRunCount > 0;
    const showFailed = meta.id === "workflow" && g.unseenFailedCount > 0;
    // 总结 tab: blue pulse dot while a synthesis case is in flight.
    const showSynthActive = meta.id === "synthesis" && g.synthesisActiveCount > 0;
    // Memory tab: violet pulse dot while a distillation draft awaits
    // review (memory.changed WS event drives the badge).
    const showMemoryDraft = meta.id === "memory" && (g.panelBadge.memory ?? 0) > 0;
    // Notice tab: unread count from the notice inbox (P1 §3).
    const showNoticeUnread = meta.id === "notice" && noticeUnread > 0;
    // 「运行」tab：总活动数徽标（蓝色脉冲，六类合计）。
    const showRunningTotal = meta.id === "running" && runningTotal > 0;
    const ariaExtra =
      meta.id === "workflow" && (showHuman || showActive || showFailed)
        ? `, ${tb("workflow", {
            human: g.pendingHumanCount,
            active: g.activeRunCount,
            failed: g.unseenFailedCount,
          })}`
        : showSynthActive
          ? `, ${tb("synthesis", { n: g.synthesisActiveCount })}`
          : showMemoryDraft
            ? `, ${tb("memoryDraft")}`
            : showNoticeUnread
              ? `, ${tb("notice", { n: noticeUnread })}`
              : "";
    const label = tn(`tabs.${meta.id}`);
    return (
      <button
        key={meta.id}
        type="button"
        id={inOverflow ? undefined : `right-panel-tab-${id}`}
        role={inOverflow ? undefined : "tab"}
        aria-controls={inOverflow ? undefined : "right-panel-content"}
        aria-selected={inOverflow ? undefined : tab === meta.id}
        aria-label={showRunningTotal ? `${label}: ${runningBadgeTitle}` : `${label}${ariaExtra}`}
        title={showRunningTotal ? runningBadgeTitle : `${label}${ariaExtra}`}
        onClick={() => {
          g.setRightTab(meta.id, { manual: true });
          if (inOverflow) {
            setMoreOpen(false);
            requestAnimationFrame(() => document.getElementById(`right-panel-tab-${id}`)?.focus());
          }
        }}
        style={!inOverflow && showRunningTotal ? { width: runningWidth - 2 } : undefined}
        className={`relative flex min-h-8 min-w-0 shrink-0 items-center rounded-lg text-[13px] font-medium transition-colors ${
          inOverflow ? "w-full px-2" : showRunningTotal ? "px-2" : compact ? "w-[34px] justify-center" : "max-w-[96px] px-2"
        } ${
          tab === meta.id ? "bg-card2 text-txt" : "text-muted hover:text-txt"
        }`}
      >
        <Ic className="h-3.5 w-3.5 shrink-0" />
        {(inOverflow || (!compact && !showRunningTotal)) && <span className="ml-1 min-w-0 truncate">{label}</span>}
        {!inOverflow && ariaExtra && (
          <span aria-hidden className={`absolute right-1 top-1 h-1.5 w-1.5 rounded-full ${
            showHuman ? "bg-yellow" : showFailed || showNoticeUnread ? "bg-red" : "bg-violet"
          }`} />
        )}
        {inOverflow && showHuman && (
          <span
            className="ml-1 inline-flex h-4 min-w-[16px] animate-pulse items-center justify-center rounded-full bg-yellow px-1 text-[10px] font-semibold leading-none text-black"
            title={t("waitingTitle", { n: g.pendingHumanCount })}
          >
            {g.pendingHumanCount}
          </span>
        )}
        {inOverflow && showActive && (
          <span
            className="ml-1 inline-flex h-4 min-w-[16px] animate-pulse items-center justify-center rounded-full bg-blue px-1 text-[10px] font-semibold leading-none text-white"
            title={t("runningTitle", { n: g.activeRunCount })}
          >
            {g.activeRunCount}
          </span>
        )}
        {inOverflow && showFailed && (
          <span
            className="ml-1 inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-red px-1 text-[10px] font-semibold leading-none text-white"
            title={t("failedTitle", { n: g.unseenFailedCount })}
          >
            {g.unseenFailedCount}
          </span>
        )}
        {inOverflow && showSynthActive && (
          <span
            className="ml-1 inline-block h-2 w-2 animate-pulse rounded-full bg-blue"
            title={tb("synthesis", { n: g.synthesisActiveCount })}
          />
        )}
        {inOverflow && showMemoryDraft && (
          <span
            className="ml-1 inline-block h-2 w-2 animate-pulse rounded-full bg-violet"
            title={tb("memoryDraft")}
          />
        )}
        {inOverflow && showNoticeUnread && (
          <span
            className="ml-1 inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-red px-1 text-[10px] font-semibold leading-none text-white"
            title={tb("notice", { n: noticeUnread })}
          >
            {noticeUnread > 99 ? "99+" : noticeUnread}
          </span>
        )}
        {showRunningTotal && (
          <span className="ml-1 flex min-w-0 flex-wrap items-center gap-x-1 text-left text-[10px] font-semibold" title={runningBadgeTitle}>
            {runningPhases ? (["waiting", "running", "scheduled"] as const).map(phase => runningPhases[phase] > 0 && (
              <span key={phase} className={`max-w-full truncate ${phase === "waiting" ? "text-yellow" : phase === "running" ? "text-blue" : "text-muted"}`}>
                {tn(`tasksOverview.phases.${phase}`)} {runningPhases[phase]}
              </span>
            )) : runningTotal}
          </span>
        )}
      </button>
    );
  };

  return (
    <>
      {resizable && <PanelResizer
        key={tab}
        ariaLabel={t("resize")}
        onDragStart={onDragStart}
        onDrag={onDrag}
        onDragEnd={onDragEnd}
        onDragCancel={onDragCancel}
        onReset={() => onReset(defaultPanelWidths()[tab])}
      />}
      <aside data-workspace-pane="details" aria-label={tn("name")}
        className={`relative flex min-h-0 min-w-0 max-w-full flex-col border-l border-line bg-panel ${fullWidth ? "flex-1" : "shrink-0"}`}
        style={fullWidth ? undefined : { width: displayWidth }}>
        <div className="flex shrink-0 items-center gap-0.5 border-b border-line px-2 py-1.5">
          <div role="tablist" aria-label={tn("name")} className="flex min-w-0 items-center gap-0.5">
            {inlineTabs.map((id) => renderTab(id))}
          </div>
          {overflowTabs.length > 0 && (
            <div className="shrink-0" onBlur={(event) => {
              if (!event.currentTarget.contains(event.relatedTarget)) setMoreOpen(false);
            }} onKeyDown={(event) => {
              if (event.key !== "Escape" || !moreOpen) return;
              event.preventDefault();
              setMoreOpen(false);
              moreButton.current?.focus();
            }}>
              <button ref={moreButton} type="button" onClick={() => setMoreOpen((open) => !open)}
                aria-label={t("moreTabs")} aria-expanded={moreOpen} title={t("moreTabs")}
                className="flex h-8 w-[34px] items-center justify-center rounded-lg text-muted hover:bg-card2">
                <Ellipsis className="h-4 w-4" />
              </button>
              {moreOpen && <div className="absolute right-2 top-12 z-40 flex w-48 max-w-[calc(100%-1rem)] flex-col rounded-lg border border-line bg-card p-1 shadow-lg">
                {overflowTabs.map((id) => renderTab(id, true))}
              </div>}
            </div>
          )}
          <div className="ml-auto flex shrink-0 items-center">
            {onExpand && <button type="button" onClick={onExpand}
              aria-label={t(expanded ? "restoreSize" : "maximize")} title={t(expanded ? "restoreSize" : "maximize")}
              className="shrink-0 rounded-lg p-1.5 text-muted hover:bg-card2 hover:text-txt">
              {expanded ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
            </button>}
            <button
              type="button"
              ref={closeButton}
              onClick={onCollapse}
              aria-label={t("collapse")}
              title={t("collapseTitle")}
              className="shrink-0 rounded-lg p-1.5 text-muted transition-colors hover:bg-card hover:text-txt"
            >
              <PanelRightClose className="h-4 w-4" />
            </button>
          </div>
        </div>
        {/* Mods pane 区(§7.4):有 mod 打开 pane 时出现在 tab 内容之上,
            无 pane 时不占任何空间。 */}
        <ModPaneHost />
        {/* The code panel owns its own internal scrolling and fills the height;
            the other panels are plain vertical scrollers. */}
        <div id="right-panel-content" role="tabpanel" aria-labelledby={`right-panel-tab-${tab}`}
          className={tab === "code" || tab === "browser"
            ? "flex min-h-0 flex-1 flex-col overflow-hidden" : "min-h-0 flex-1 overflow-y-auto"}
          style={tab === "running" ? { overflowAnchor: "none" } : undefined}>
          <PanelVisible.Provider value={panelVisible}>
          {tab === "running" && <>
            {g.activeSessionId && <SessionWorkSection key={g.activeSessionId} sessionId={g.activeSessionId}
              reveal={sessionWorkTarget?.sessionId === g.activeSessionId ? sessionWorkTarget : null} onReveal={onSessionWorkReveal} />}
            {g.activeSessionId && visible && <SessionResources key={`resources-${g.activeSessionId}`} sessionId={g.activeSessionId} />}
            <TasksOverviewPanel />
          </>}
          {tab === "workflow" && <WorkflowPanel />}
          {tab === "synthesis" && <SynthesisPanel />}
          </PanelVisible.Provider>
          {tab === "artifacts" && <ArtifactsPanel />}
          {tab === "memory" && <MemoryPanel />}
          {tab === "code" && <CodePanel panelWidth={displayWidth} />}
          {hasEmbeddedBrowser && tab === "browser" && (
            <BrowserPanel openSession={onBrowserSession} visible={visible} setWidth={g.setRightPanelWidth} />
          )}
          {tab === "notice" && <NoticeInboxPanel />}
        </div>
      </aside>
    </>
  );
}