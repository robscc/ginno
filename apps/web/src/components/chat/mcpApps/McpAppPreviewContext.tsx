"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { ConfirmModal } from "@/components/ConfirmModal";
import { needsDraftChoice, shortCopy } from "./diagramReference";
import { useDiagramCopy } from "./useDiagramCopy";
import { useGinno } from "@/lib/store";
import { readMcpAppResult, type McpAppDisplayResult, type McpAppResult } from "@/lib/mcpApps";
import { isRemoteSession, isSyncReadonly } from "../remoteGuard";
import type { ChatMsg } from "../streamCore";
import {
  EMPTY, isLocalDiagram, tabLabel, appKey, applyResult, arrangeTab, closeTab, layoutJSON, matchesMcpApp, restoreLayout, selectTab,
  type McpAppTarget, type Tab, type Workspace,
} from "./workspace";

export { matchesMcpApp, type McpAppTarget } from "./workspace";

type PreviewContextValue = {
  sessionId: string | null;
  workspace: Workspace;
  copy: ReturnType<typeof useDiagramCopy>;
  draftSession: { current: string | null };
  active?: Tab;
  trackTurn: (turnId: string, replyId?: string) => void;
  recent: Tab[];
  open: (target: McpAppTarget, result: McpAppDisplayResult, callId?: string, fresh?: boolean) => void;
  activate: (key: string | null) => void;
  close: (key: string) => void;
  arrange: (key: string, to?: string) => void;
  toggleReference: () => void;
  receiveApp: (target: McpAppTarget, update: McpAppResult) => void;
  sync: (recent: Tab[]) => void;
};

const PreviewContext = createContext<PreviewContextValue | null>(null);
const storageKey = (sid: string) => `ginno.session.apps.v1.${sid}`;
function load(sid: string) {
  try { return restoreLayout(sid, localStorage.getItem(storageKey(sid))); } catch { return EMPTY; }
}

export function McpAppPreviewProvider({ children }: { children: ReactNode }) {
  const g = useGinno();
  const local = g.sessions.find(s => s.id === g.activeSessionId && !isRemoteSession(s) && !isSyncReadonly(s)
    && !s.channel && !s.workflow_id && !s.parent_session_id && (!s.type || s.type === "main" || s.type === "quick"));
  const sessionId = local?.id ?? null;
  const [workspaces, setWorkspaces] = useState<Map<string, Workspace>>(() => new Map());
  const [history, setHistory] = useState<{ sid: string; items: Tab[] }>();
  const initial = useMemo(() => sessionId ? load(sessionId) : EMPTY, [sessionId]);
  const workspace = (sessionId && workspaces.get(sessionId)) || initial;
  const active = workspace.tabs.find(t => appKey(t.target) === workspace.selected);
  const copy = useDiagramCopy(active?.target, local?.project_slug);
  const draftSession = useRef<string | null>(null);
  const t = useTranslations("chat.mcpApp");
  const [pending, setPending] = useState<{ from?: McpAppTarget; to: McpAppTarget; apply: () => void }>();
  useEffect(() => setPending(undefined), [sessionId]);
  const change = useCallback((fn: (ws: Workspace) => Workspace) => {
    if (!sessionId) return;
    setWorkspaces(prev => {
      const current = prev.get(sessionId) ?? initial;
      const next = fn(current);
      if (next === current) return prev;
      const updated = new Map(prev);
      updated.delete(sessionId);
      updated.set(sessionId, next);
      // Bound the in-memory result cache. Older layouts rehydrate from chat history.
      if (updated.size > 12) updated.delete(updated.keys().next().value!);
      return updated;
    });
  }, [sessionId, initial]);
  useEffect(() => {
    if (!sessionId) return;
    try {
      if (workspace.tabs.length) localStorage.setItem(storageKey(sessionId), layoutJSON(workspace));
      else localStorage.removeItem(storageKey(sessionId));
    } catch { /* Private browsing still supports in-memory tabs. */ }
  }, [sessionId, workspace]);

  function navigate(update: (ws: Workspace) => Workspace) {
    const next = update(workspace);
    const to = next.tabs.find(tab => appKey(tab.target) === next.selected)?.target;
    const from = active?.target;
    if (to && needsDraftChoice(from, to, draftSession.current === sessionId, workspace.detached)) {
      setPending({ from, to, apply: () => change(update) });
    } else change(update);
  }
  function describe(target?: McpAppTarget) {
    if (!target) return t("conversation");
    if (!isLocalDiagram(target)) return tabLabel(target);
    const targets = [...workspace.tabs.map(tab => tab.target), ...(pending ? [pending.to] : [])];
    return `${tabLabel(target)} ${shortCopy(target.instanceId!, targets)} · ${t("pageNumber", { page: target.view!.id.slice(5) })}`;
  }
  const open: PreviewContextValue["open"] = (target, result, chatCallId, fresh = false) => {
    if (target.sessionId !== sessionId) return;
    navigate(ws => selectTab(ws, { target, result, chatCallId }, fresh));
  };
  const activate = (key: string | null) => navigate(ws => ({ ...ws, selected: key }));
  const close = (key: string) => navigate(ws => closeTab(ws, key));
  const trackTurn = (turnId: string, replyId?: string) => {
    if (!active) return;
    change(ws => ({ ...ws, tabs: ws.tabs.map(tab => tab.target === active.target
      ? { ...tab, activityTurn: { turnId, replyId } } : tab) }));
  };
  const receiveApp = useCallback((target: McpAppTarget, update: McpAppResult) => {
    if (target.sessionId !== sessionId || !matchesMcpApp(target, update)) return;
    change(ws => ws.tabs.some(t => t.target === target) ? applyResult(ws, update) : ws);
  }, [change, sessionId]);
  const sync = useCallback((items: Tab[]) => {
    if (!sessionId) return;
    setHistory(prev => prev?.sid === sessionId && prev.items.length === items.length
      && items.every((t, i) => prev.items[i].chatCallId === t.chatCallId) ? prev : { sid: sessionId, items });
    change(ws => {
      if (!ws.tabs.length) return ws;
      for (const { target, result, chatCallId } of items) {
        if (result) ws = applyResult(ws, { ...target.app, instanceId: target.instanceId, result }, chatCallId);
      }
      return ws;
    });
  }, [change, sessionId]);

  return <PreviewContext.Provider value={{ sessionId, workspace, active, copy, draftSession, trackTurn, open, activate, close, receiveApp,
    recent: history?.sid === sessionId ? history.items : [], sync,
    arrange: (key, to) => change(ws => arrangeTab(ws, key, to)),
    toggleReference: () => change(ws => ({ ...ws, detached: !ws.detached })),
  }}>{children}
    {pending && pending.to.sessionId === sessionId && pending.from === active?.target &&
      <ConfirmModal title={t("moveDraft")} message={t("moveDescription", { from: describe(pending.from), to: describe(pending.to) })}
        cancelLabel={t("stay")} confirmLabel={t("carry")} onCancel={() => setPending(undefined)}
        onConfirm={() => { setPending(undefined); pending.apply(); }} />}
  </PreviewContext.Provider>;
}

export function useMcpAppPreview() {
  return useContext(PreviewContext);
}

export function useMcpAppTranscript(sessionId: string | undefined, messages: readonly ChatMsg[]) {
  const preview = useMcpAppPreview();
  const sync = preview?.sessionId === sessionId ? preview?.sync : undefined;
  useEffect(() => {
    if (!sessionId || !sync) return;
    const latest = new Map<string, Tab>();
    for (let row = messages.length - 1; row >= 0; row -= 1) {
      const blocks = messages[row].blocks;
      for (let index = blocks.length - 1; index >= 0; index -= 1) {
        const block = blocks[index];
        if (block.kind !== "tool" || block.pending || block.failed || !block.id || !block.mcpApp) continue;
        const update = readMcpAppResult(block.mcpApp);
        if (!update) continue;
        const { server, resourceUri, tool, instanceId, result } = update;
        const target = { sessionId, app: { server, resourceUri, tool }, instanceId };
        const key = appKey(target);
        if (!latest.has(key)) latest.set(key, { target, result, chatCallId: block.id });
      }
    }
    sync([...latest.values()]);
  }, [sessionId, messages, sync]);
  const active = preview?.sessionId === sessionId ? preview?.active : undefined;
  return active?.appUpdated ? active.target.app.server : undefined;
}
