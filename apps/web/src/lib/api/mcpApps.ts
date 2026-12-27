/**
 * MCP Apps 的 sidecar HTTP 封装（docs/mcp-apps-design.md §2 ③）：
 * GET /api/mcp/tools-with-ui、GET /api/mcp/ui、POST /api/mcp/call。
 * 默认清单 store 也在这里组装（fetcher = getMcpToolsWithUi）。
 */

import { currentLocale } from "../../i18n/provider";
import { createToolsWithUiStore, readMcpAppResult, type McpAppResult, type McpToolUiInfo, type ToolsWithUiMap } from "../mcpApps";
import { BASE, H, json } from "./core";

export type { McpToolUiInfo, ToolsWithUiMap, ToolsWithUiStore } from "../mcpApps";

/** GET /api/mcp/ui 的 200 载荷（404 时 getMcpToolUi 返回 null）。 */
export type McpToolUiPayload = {
  html: string;
  appVersion?: string;
  sourceVersion?: string;
  resourceUri?: string;
  csp?: string | null;
  permissions?: string[] | null;
  server: string;
  tool: string;
};

/** POST /api/mcp/call 的 200 载荷。 */
export type McpAppCallPayload = {
  ok: boolean;
  content: string[];
  structured?: unknown;
  isError?: boolean;
  mcpApp?: McpAppResult;
};

/** 403：被权限策略拒绝（P0 收敛：deny 与 ask 同 403）。 */
export class McpAppPermissionError extends Error {
  decision?: string;
  constructor(message: string, decision?: string) {
    super(message);
    this.name = "McpAppPermissionError";
    this.decision = decision;
  }
}

export async function getMcpToolsWithUi(): Promise<ToolsWithUiMap> {
  const r = await json<{ tools?: ToolsWithUiMap }>(`${BASE}/mcp/tools-with-ui`);
  return r.tools ?? {};
}

export async function getMcpToolUi(server: string, tool: string): Promise<McpToolUiPayload | null> {
  const q = new URLSearchParams({ server, tool });
  const r = await fetch(`${BASE}/mcp/ui?${q.toString()}`, {
    headers: { "X-Ginno-Language": currentLocale() },
  });
  if (r.status === 404) return null; // 无 UI：调用方回退普通渲染
  if (!r.ok) throw new Error(`mcp ui fetch failed (${r.status})`);
  return (await r.json()) as McpToolUiPayload;
}

export async function mcpAppCall(
  server: string,
  tool: string,
  args: Record<string, unknown>,
  entryUri?: string,
  sourceVersion?: string,
): Promise<McpAppCallPayload> {
  const r = await fetch(`${BASE}/mcp/call`, {
    method: "POST",
    headers: { ...H, "X-Ginno-Language": currentLocale() },
    body: JSON.stringify({ server, tool, arguments: args, origin: "mcp-app", entryUri, sourceVersion }),
  });
  const data = (await r.json().catch(() => null)) as
    | (McpAppCallPayload & { error?: string; decision?: string; detail?: { error?: string; decision?: string } })
    | null;
  const failure = data?.detail ?? data;
  if (r.status === 403) {
    throw new McpAppPermissionError(
      failure?.error ?? "denied by permission policy",
      failure?.decision,
    );
  }
  if (!r.ok || !data?.ok) {
    throw new Error(failure?.error ?? `mcp call failed (${r.status})`);
  }
  if (data.mcpApp) data.mcpApp = readMcpAppResult(data.mcpApp);
  return data;
}

/** Only the catalog may name an entry. The runtime rechecks read-only, URI and empty arguments. */
export async function readAppEntry(app: McpToolUiInfo) {
  if (!app.entry) return;
  const reply = await mcpAppCall(app.server, app.entry.name, {}, app.resourceUri);
  const update = readMcpAppResult(reply.mcpApp);
  if (update?.server === app.server && update.resourceUri === app.resourceUri) return update;
}

/** 默认清单 store：组件层经 @/lib/runtime 引用。 */
export const toolsWithUi = createToolsWithUiStore(getMcpToolsWithUi);
