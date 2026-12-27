"use client";

// useSidebarRowRenderers — 侧栏「运行伪条目」与「会话行」的渲染回调（自
// AppShell.tsx 机械拆出，行为逐字一致）。两处 useCallback 的依赖表原样保留。

import { useCallback } from "react";
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import type { SessionMeta, WorkflowDef, WorkflowRun } from "@/lib/types";
import { SidebarRunRow } from "@/components/shell/SidebarRunRow";
import { SidebarSessionRow, type SidebarSessionRowProps } from "@/components/shell/SidebarSessionRow";

type PushRouter = { push: (href: string) => void };
type RowProps = SidebarSessionRowProps;

export function useRenderRunRow({
  onWorkspace,
  activeRunId,
  workflows,
  openRunView,
  router,
  reloadWorkflowRuns,
  closeRunView,
}: {
  onWorkspace: boolean;
  activeRunId: string | null;
  workflows: WorkflowDef[];
  openRunView: (id: string) => void;
  router: PushRouter;
  reloadWorkflowRuns: () => Promise<unknown> | void;
  closeRunView: () => void;
}) {
  return useCallback((r: WorkflowRun, depth: number) => (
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
}

export function useRenderSessionRow({
  childrenOf, agents, activeSessionId, onWorkspace, selectMode, selected, unreadSessions,
  runningIds, compactingIds, blockedGoalIds, waitingMap, treeCollapsed, editingId, editTitle,
  cancelRename, subGroupFold, runsOf, descendantCount, toggleSelect, selectSidebarSession,
  renameSession, pinSession, setSessionWorker, setSessionUnread, setSessionTags, forkAndOpen,
  sessions, removeSession, requestClearSubs, reportRemoveFailure, setTreeCollapsed, renderRunRow,
  setEditTitle, setEditingId, setSubGroupFold, setDeleteTarget,
}: {
  childrenOf: RowProps["childrenOf"];
  agents: RowProps["agents"];
  activeSessionId: RowProps["activeSessionId"];
  onWorkspace: RowProps["onWorkspace"];
  selectMode: RowProps["selectMode"];
  selected: RowProps["selected"];
  unreadSessions: RowProps["unreadSessions"];
  runningIds: RowProps["runningIds"];
  compactingIds: RowProps["compactingIds"];
  blockedGoalIds: RowProps["blockedGoalIds"];
  waitingMap: RowProps["waitingMap"];
  treeCollapsed: RowProps["treeCollapsed"];
  editingId: RowProps["editingId"];
  editTitle: RowProps["editTitle"];
  cancelRename: RowProps["cancelRename"];
  subGroupFold: RowProps["subGroupFold"];
  runsOf: RowProps["runsOf"];
  descendantCount: RowProps["descendantCount"];
  toggleSelect: RowProps["onToggleSelect"];
  selectSidebarSession: RowProps["onSelectSession"];
  renameSession: (id: string, title: string) => unknown;
  pinSession: (id: string, pinned: boolean) => unknown;
  setSessionWorker: (id: string, worker: boolean) => unknown;
  setSessionUnread: (id: string, unread: boolean) => unknown;
  setSessionTags: (id: string, icon: string | null, labels: string[]) => unknown;
  forkAndOpen: (id: string) => unknown;
  sessions: SessionMeta[];
  removeSession: (id: string) => Promise<{ ok: boolean; references?: string[] }>;
  requestClearSubs: NonNullable<RowProps["onClearSubsessions"]>;
  reportRemoveFailure: (id: string, title: string, r?: { ok: boolean; references?: string[] }) => void;
  setTreeCollapsed: RowProps["onSetTreeCollapsed"];
  renderRunRow: RowProps["renderRunRow"];
  setEditTitle: (value: string) => void;
  setEditingId: (value: string | null) => void;
  setSubGroupFold: React.Dispatch<React.SetStateAction<Record<string, boolean>>>;
  setDeleteTarget: (s: SessionMeta | null) => void;
}) {
  const t = useTranslations("shell");
  return useCallback((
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
}
