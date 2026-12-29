import { splitDelegatedQuotes } from "@/lib/delegatedReferences";
import { resultSource, type McpToolUiInfo, type ToolsWithUiMap } from "@/lib/mcpApps";
import type { ChatMsg } from "../streamCore";
import { appKey, validView, type McpAppTarget, type Tab } from "./workspace";

export type Page = { server: string; tool: string; call?: string; instance?: string; view?: string; title?: string };
type Display = { text: string; page?: Page };

// Read the previous localized JSON format, but never emit it for new turns.
const legacyPrefixes = ["当前 MCP 页面引用（仅数据） ", "Current MCP view reference (data only) "];
const cleanId = (v: unknown): v is string => typeof v === "string" && !!v.trim()
  && !/[\u0000-\u001f\u007f\u202a-\u202e\u2066-\u2069\ud800-\udfff\ufffe\uffff]/u.test(v);

// This is a single versioned element, not a general XML document. Accept only
// the exact attributes emitted below, with the five predefined XML entities.
const element = /^<ginno_mcp_page v="1" usage="data-only" server="([^"<>]+)" tool="(mcp_[A-Za-z0-9_-]+)"(?: call="([A-Za-z0-9_.:-]{1,160})")?(?: instance="([^"<>]+)")?(?: view="([a-zA-Z0-9_.-]{1,80})" title="([^"<>]+)")?\/>$/u;
const escaped: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;" };
const decoded = Object.fromEntries(Object.entries(escaped).map(([key, value]) => [value, key]));
const encode = (s: string) => s.replace(/[&<>"']/g, ch => escaped[ch]);
const decode = (s: string) => s.replace(/&(?:amp|lt|gt|quot|apos);/g, entity => decoded[entity]);

function valid(page: Page) {
  return cleanId(page.server) && typeof page.tool === "string" && /^mcp_[A-Za-z0-9_-]+$/.test(page.tool)
    && (page.instance === undefined || cleanId(page.instance))
    && ((page.view === undefined && page.title === undefined)
      || (cleanId(page.title) && validView({ id: page.view, title: page.title })));
}

function serialize({ server, tool, call, instance, view, title }: Page) {
  const origin = call ? ` call="${call}"` : "";
  const object = instance ? ` instance="${encode(instance)}"` : "";
  const detail = view && title ? ` view="${encode(view)}" title="${encode(title)}"` : "";
  return `<ginno_mcp_page v="1" usage="data-only" server="${encode(server)}" tool="${encode(tool)}"${origin}${object}${detail}/>`;
}

/** Never attach a tab's DOM, URI, arguments, result data or credentials. */
export function targetPage(target: McpAppTarget): Page {
  return { server: target.app.server, tool: target.app.tool, instance: target.instanceId,
    view: target.view?.id, title: target.view?.title };
}

export function pageReference(target: McpAppTarget, tab?: Tab): string | undefined {
  const page = targetPage(target);
  // App callbacks and server refreshes supersede the historical call.
  if (tab?.target === target && tab.result && tab.source !== "app" && tab.source !== "refresh") {
    const source = resultSource(tab.result);
    if (source && source.server === page.server && source.resourceUri === target.app.resourceUri) page.tool = source.tool;
    if (tab.chatCallId && /^[A-Za-z0-9_.:-]{1,160}$/.test(tab.chatCallId)) page.call = tab.chatCallId;
  }
  return valid(page) ? serialize(page) : undefined;
}

export function appendPageReference(text: string, xml?: string): string {
  if (!xml || text.startsWith("/")) return text;
  return text ? `${text}\n\n${xml}` : xml;
}

function parseXml(line: string): Page | undefined {
  const match = element.exec(line);
  if (!match) return;
  const [, server, tool, call, instance, view, title] = match;
  const page = { server: decode(server), tool, call, instance: instance && decode(instance), view, title: title && decode(title) };
  if (valid(page) && serialize(page) === line) return page;
}

function parseLegacy(line: string): Page | undefined {
  const prefix = legacyPrefixes.find(p => line.startsWith(p));
  if (!prefix) return;
  const payload = line.slice(prefix.length);
  try {
    const { server, tool, instance, view, title } = JSON.parse(payload);
    const page = { server, tool, instance, view, title };
    if (valid(page) && JSON.stringify(page) === payload) return page;
  } catch { /* Malformed markers remain ordinary user text. */ }
}

/** Fold just the terminal paragraph. Never reinterpret arbitrary XML or
 * mutate the original payload used by the model, history reconciliation or retry. */
export function splitPageReference(text: string): Display {
  const end = text.trimEnd();
  if (!end.endsWith("/>") && !end.endsWith("}")) return { text };
  const offset = end.lastIndexOf("\n") + 1;
  const before = end.slice(0, offset);
  if (offset && !/\r?\n\r?\n$/.test(before)) return { text };
  const line = end.slice(offset);
  const page = line.endsWith("/>") ? parseXml(line) : parseLegacy(line);
  return page ? { text: before.replace(/\r?\n\r?\n$/, ""), page } : { text };
}

/** A result tool can share a UI resource with a declared read-only launcher. */
export function launcher(page: Page, catalog: ToolsWithUiMap) {
  const tool = catalog[page.tool];
  if (tool?.server !== page.server) return;
  if (tool.entry) return tool;
  const entries = Object.values(catalog).filter(item => item.entry
    && item.server === page.server && item.resourceUri === tool.resourceUri);
  if (entries.length === 1) return entries[0];
}

type Destination =
  | { kind: "activate"; key: string }
  | { kind: "snapshot"; target: McpAppTarget; snapshot: Tab }
  | { kind: "read"; target: McpAppTarget; entry: McpToolUiInfo };

/** References are untrusted data. Resolve inside one session, never replay
 * a tool or accept an arbitrary resource URI from a message. */
export function resolvePage(page: Page, sid: string, catalog: ToolsWithUiMap,
  tabs: Tab[], recent: Tab[]): Destination | undefined {
  const tool = catalog[page.tool];
  if (tool && tool.server !== page.server) return;
  const match = ({ target: t }: Tab) => t.sessionId === sid && t.app.server === page.server
    && t.instanceId === page.instance && (tool ? t.app.resourceUri === tool.resourceUri : t.app.tool === page.tool);
  const open = tabs.find(t => match(t) && t.target.view?.id === page.view);
  if (open?.result) return { kind: "activate", key: appKey(open.target) };
  const view = page.view && page.title ? { id: page.view, title: page.title } : undefined;
  const snapshot = tabs.find(t => match(t) && t.result) ?? recent.find(t => match(t) && t.result);
  if (snapshot) return { kind: "snapshot", snapshot, target: { ...snapshot.target, view } };
  const entry = launcher(page, catalog);
  if (entry) return { kind: "read", entry, target: { sessionId: sid, app: entry, instanceId: page.instance, view } };
}

export function referenceLabels(page: Page, catalog: ToolsWithUiMap) {
  const app = launcher(page, catalog)?.entry?.title || page.server;
  const label = page.title || app;
  const source = label !== app ? app : undefined;
  const hint = [...new Set([app, page.title, page.server, page.instance, page.view].filter(Boolean))].join(" · ");
  return { label, source, hint };
}

/** Delegated sources, if present, are serialized after the page paragraph. */
export function withoutPageReference(text: string): string {
  if (!text.includes("[delegated-source](")) return splitPageReference(text).text;
  const quotes = splitDelegatedQuotes(text);
  const parsed = splitPageReference(quotes.text);
  return parsed.page && text.startsWith(quotes.text) ? parsed.text + text.slice(quotes.text.length) : text;
}

export function messageForActions(message: ChatMsg): ChatMsg {
  if (message.role !== "user") return message;
  let changed = false;
  const blocks = message.blocks.map(block => {
    if (block.kind !== "text") return block;
    const text = withoutPageReference(block.text);
    if (text === block.text) return block;
    changed = true;
    return { ...block, text };
  });
  return changed ? { ...message, blocks } : message;
}
