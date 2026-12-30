import type { McpAppDisplayResult, McpAppResult, McpToolUiInfo } from "@/lib/mcpApps";

export type McpAppTarget = {
  sessionId: string;
  app: McpToolUiInfo;
  instanceId?: string;
  view?: { id: string; title: string };
};
export type Tab = {
  target: McpAppTarget;
  pinned?: boolean;
  activityTurn?: { turnId: string; replyId?: string };
  result?: McpAppDisplayResult;
  chatCallId?: string;
  source?: "chat" | "app" | "refresh";
  appUpdated?: boolean;
};
export type Workspace = { tabs: Tab[]; selected: string | null; detached?: boolean };
export const EMPTY: Workspace = { tabs: [], selected: null };

export function matchesMcpApp(target: McpAppTarget, app: Pick<McpAppResult, "server" | "resourceUri" | "instanceId">) {
  return target.app.server === app.server && target.app.resourceUri === app.resourceUri
    && target.instanceId === app.instanceId;
}

export const LOCAL_DRAWIO = { server: "Draw.io", tool: "mcp_ginno_local_drawio", resourceUri: "ui://ginno/local-drawio" };
export function localDiagram(sessionId: string, id: string, name: string, page = 1): McpAppTarget {
  const title = name.replace(/[\u0000-\u001f\u007f\u202a-\u202e\u2066-\u2069]/g, "").slice(0, 64).replace(/[\ud800-\udbff]$/, "").trim();
  return { sessionId, app: LOCAL_DRAWIO, instanceId: id, view: { id: `page-${page}`, title: title || "Draw.io" } };
}
export function isLocalDiagram(t: McpAppTarget) {
  return t.app.tool === LOCAL_DRAWIO.tool && t.app.server === LOCAL_DRAWIO.server &&
    t.app.resourceUri === LOCAL_DRAWIO.resourceUri && /^[a-f0-9]{10}$/.test(t.instanceId ?? "") &&
    /^page-[1-9]\d{0,5}$/.test(t.view?.id ?? "");
}

export function appKey(t: McpAppTarget) {
  return JSON.stringify([t.sessionId, t.app.server, t.app.resourceUri, t.instanceId, isLocalDiagram(t) ? undefined : t.view?.id]);
}

export function tabLabel(t: McpAppTarget) {
  return t.view?.title || [t.app.entry?.title || t.app.server, t.instanceId || t.app.tool].join(" · ");
}

export function selectTab(ws: Workspace, tab: Tab, fresh = false): Workspace {
  const selected = appKey(tab.target);
  const old = ws.tabs.find((item) => appKey(item.target) === selected);
  const sibling = ws.tabs.find(item => item.result && matchesMcpApp(item.target, {
    ...tab.target.app, instanceId: tab.target.instanceId,
  }));
  if (!fresh && !old && sibling) tab = { ...sibling, pinned: false, activityTurn: undefined, target: tab.target };
  // Opening a historical card must not undo more recent app callbacks.
  let tabs = old ? ws.tabs : [...ws.tabs, tab];
  if (isLocalDiagram(tab.target)) {
    return { ...ws, selected, tabs: tabs.map(it => it === old ? { ...it, target: tab.target } : it) };
  }
  if (fresh || !old?.result) {
    tabs = tabs.map((it) => {
      if (!matchesMcpApp(it.target, { ...tab.target.app, instanceId: tab.target.instanceId })) return it;
      if (!fresh && it.result) return it;
      return { ...it, result: tab.result, source: fresh ? "refresh" : tab.source, chatCallId: tab.chatCallId ?? it.chatCallId };
    });
  }
  return { ...ws, tabs, selected };
}

export function closeTab(ws: Workspace, key: string): Workspace {
  const index = ws.tabs.findIndex((t) => appKey(t.target) === key);
  if (index < 0 || ws.tabs[index].pinned) return ws;
  const tabs = ws.tabs.filter((_, i) => index !== i);
  const next = tabs[index] ?? tabs[index - 1];
  return { ...ws, tabs, selected: ws.selected !== key ? ws.selected : next ? appKey(next.target) : null };
}

export function arrangeTab(ws: Workspace, key: string, to?: string): Workspace {
  const tabs = [...ws.tabs];
  const index = tabs.findIndex((t) => appKey(t.target) === key);
  if (index < 0) return ws;
  const tab = tabs[index];
  if (to === undefined) {
    tabs[index] = { ...tab, pinned: !tab.pinned };
    tabs.sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned));
  } else {
    const dest = tabs.findIndex((t) => appKey(t.target) === to);
    if (dest < 0 || !!tabs[dest].pinned !== !!tab.pinned) return ws;
    tabs.splice(index, 1);
    tabs.splice(dest, 0, tab);
  }
  return { ...ws, tabs };
}

export function applyResult(ws: Workspace, update: McpAppResult, callId?: string) {
  let changed = false;
  const tabs = ws.tabs.map((tab): Tab => {
    if (!matchesMcpApp(tab.target, update) || (callId && tab.chatCallId === callId)) return tab;
    changed = true;
    return callId ? { ...tab, result: update.result, source: "chat", chatCallId: callId }
      : { ...tab, result: update.result, source: "app", appUpdated: true };
  });
  return changed ? { ...ws, tabs } : ws;
}

export function validView(value: unknown): value is NonNullable<McpAppTarget["view"]> {
  const v = value as McpAppTarget["view"];
  return !!v && typeof v.id === "string" && /^[a-zA-Z0-9_.-]{1,80}$/.test(v.id)
    && typeof v.title === "string" && v.title.trim().length > 0 && v.title.length <= 64
    && !/[\u0000-\u001f\u007f\u202a-\u202e\u2066-\u2069]/.test(v.title);
}

// The only persistent state is layout + references. No tool output or iframe markup.
export function layoutJSON(ws: Workspace) {
  return JSON.stringify({ selected: ws.selected, detached: ws.detached,
    tabs: ws.tabs.map(({ target: { app, instanceId, view }, pinned }) => ({
      server: app.server, tool: app.tool, resourceUri: app.resourceUri, instanceId, view, pinned,
    })) });
}

export function restoreLayout(sid: string, raw: string | null): Workspace {
  if (!raw) return EMPTY;
  try {
    const data = JSON.parse(raw);
    const tabs: Tab[] = [];
    for (const value of data.tabs) {
      const { server, tool, resourceUri, instanceId, view } = value;
      if (!server || typeof server !== "string" || !tool || typeof tool !== "string"
          || typeof resourceUri !== "string" || !resourceUri.startsWith("ui://")
          || (instanceId !== undefined && typeof instanceId !== "string")
          || (view !== undefined && !validView(view))) continue;
      const target = { sessionId: sid, app: { server, tool, resourceUri }, instanceId, view };
      if (tool === LOCAL_DRAWIO.tool && !isLocalDiagram(target)) continue;
      if (!tabs.some(t => appKey(t.target) === appKey(target))) tabs.push({ target, pinned: value.pinned === true });
    }
    return { tabs, selected: tabs.some(t => appKey(t.target) === data.selected) ? data.selected : null,
      detached: data.detached === true };
  } catch { return EMPTY; }
}
