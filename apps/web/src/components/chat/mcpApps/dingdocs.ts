import { resultSource, type McpAppDisplayResult, type McpToolUiInfo } from "@/lib/mcpApps";

export type DocumentTarget = { host: string; nodeId: string; title: string; documentRef: string };
export function documentTarget(app: McpToolUiInfo, result?: McpAppDisplayResult): DocumentTarget | undefined {
  const source = result && resultSource(result);
  if (app.server !== "dingdocs" || source?.server !== app.server || source.resourceUri !== app.resourceUri
      || source.tool !== "mcp_dingdocs_open_document" || result?.isError) return;
  const data = result?.structuredContent as Partial<DocumentTarget> & { kind?: unknown; view?: unknown } | undefined;
  if (data?.kind !== "adoc" || data.view !== "document") return;
  const { host, nodeId, title, documentRef } = data;
  if ((host !== "sf-alidocs.dingtalk.com" && host !== "alidocs.dingtalk.com")
      || typeof nodeId !== "string" || !/^[a-zA-Z0-9]{32}$/.test(nodeId)
      || typeof title !== "string" || !title.trim() || typeof documentRef !== "string" || !documentRef.trim()) return;
  return { host, nodeId, title, documentRef };
}

export type ViewState = "loading" | "login" | "original" | "focused" | "fallback" | "blocked" | "failed" | "hidden";
type Command = { action: "open"; host: string; node: string } | { action: "close" | "hide" }
  | { action: "layout"; rect: number[]; focus: boolean };
type Send = (request: Command) => Promise<ViewState>;

// One in-flight layout per lease. Close queues behind open even when React unmounts immediately.
export function lease(target: DocumentTarget, send: Send, report: (state: ViewState) => void) {
  let closed = false, busy = true, previous = "", last = 0;
  let pending = send({ action: "open", host: target.host, node: target.nodeId });
  function finish() {
    if (closed) return;
    closed = true;
    void pending.catch(() => undefined).then(() => send({ action: "close" })).catch(() => undefined);
  }
  function observe() {
    void pending.then(state => {
      busy = false;
      if (!closed) report(state);
    }, () => {
      if (!closed) report("failed");
      finish();
    });
  }
  observe();
  return { finish, update(rect: number[] | undefined, focus: boolean, now: number) {
    if (closed || busy) return;
    const key = `${rect}:${focus}`;
    if (key === previous && now - last < 500) return;
    previous = key;
    last = now;
    busy = true;
    pending = send(rect ? { action: "layout", rect, focus } : { action: "hide" });
    observe();
  } };
}

export function visibleRect(surface: HTMLElement): number[] | undefined {
  if (document.hidden || !surface.isConnected || surface.closest('[inert], [aria-hidden="true"]')) return;
  const { left, top, right, bottom } = surface.getBoundingClientRect();
  const x = Math.ceil(left), y = Math.ceil(top), w = Math.floor(right) - x, h = Math.floor(bottom) - y;
  if (x < 0 || y < 0 || w < 80 || h < 60 || right > innerWidth || bottom > innerHeight) return;
  for (const overlay of document.querySelectorAll('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"], [role="menu"], [popover]')) {
    if (!overlay.contains(surface) && overlay.getClientRects().length) return;
  }
  for (const floating of document.querySelectorAll(".fixed, .absolute[class*='z-'], [role='tooltip'], [role='listbox']")) {
    if (floating.contains(surface)) continue;
    const box = floating.getBoundingClientRect();
    if (box.width && box.height && box.left < right && box.right > left && box.top < bottom && box.bottom > top) {
      const px = (Math.max(left, box.left) + Math.min(right, box.right)) / 2;
      const py = (Math.max(top, box.top) + Math.min(bottom, box.bottom)) / 2;
      if (document.elementFromPoint(px, py) !== surface) return;
    }
  }
  // Native siblings paint over HTML. Withhold the entire rectangle on clipping or overlap.
  for (const dx of [1, w/2, w-1]) for (const dy of [1, h/2, h-1]) {
    if (document.elementFromPoint(x+dx, y+dy) !== surface) return;
  }
  return [x, y, w, h, innerWidth, innerHeight];
}

export function changesDocument(tool: string): boolean {
  return tool === "mcp_dingdocs_open_document" || tool === "mcp_dingdocs_show_workspace";
}
