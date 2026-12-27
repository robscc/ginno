/**
 * MCP Apps（docs/mcp-apps-design.md §2 前端）：tools-with-ui 清单的类型与
 * 缓存 store。零依赖纯逻辑（fetcher 注入）——node 环境可直接 vitest；
 * 真实 fetch 封装与默认实例在 lib/api/mcpApps.ts。
 *
 * 「工具块要不要渲染 app 卡」的判定数据源：runtime GET /api/mcp/tools-with-ui
 * 给 {graphName: {server, tool, resourceUri, csp, permissions}}，前端启动拉
 * 一次 + 过期后台补拉。活动应用的结果随 tool.end 和聊天历史传输。
 */

export type McpToolUiInfo = {
  /** mcp.json 配置名（/api/mcp/call 的 server 参数） */
  server: string;
  /** graph 面向全名（mcp_<prefix>_<tool>，ASCII slug） */
  tool: string;
  /** ui:// resource 地址 */
  resourceUri: string;
  entry?: { name: string; title: string };
  csp?: string | null;
  permissions?: string[] | null;
};

export type McpAppDisplayResult = {
  content: unknown[];
  structuredContent?: unknown;
  isError?: boolean;
};

export type McpAppResult = Pick<McpToolUiInfo, "server" | "tool" | "resourceUri"> & {
  instanceId?: string;
  readOnly?: boolean;
  result: McpAppDisplayResult;
};

// Several tools share a tab and resource. Bind provenance to the actual result,
// never to the last selected tab, serialized layout, or app-provided display fields.
const resultSources = new WeakMap<McpAppDisplayResult, Pick<McpAppResult, "server" | "tool" | "resourceUri">>();
export function resultSource(result: McpAppDisplayResult) { return resultSources.get(result); }

export function readMcpAppResult(value: unknown): McpAppResult | undefined {
  if (!value || typeof value !== "object") return undefined;
  const app = value as Partial<McpAppResult>;
  if (typeof app.server !== "string" || typeof app.tool !== "string"
      || typeof app.resourceUri !== "string" || !app.resourceUri.startsWith("ui://")) return undefined;
  if (app.instanceId !== undefined && (typeof app.instanceId !== "string" || !app.instanceId)) return undefined;
  if (!Array.isArray(app.result?.content) || app.result.isError) return;
  resultSources.set(app.result, { server: app.server, tool: app.tool, resourceUri: app.resourceUri });
  return app as McpAppResult;
}

export type ToolsWithUiMap = Record<string, McpToolUiInfo>;

export type ToolsWithUiFetcher = () => Promise<ToolsWithUiMap>;

export interface ToolsWithUiStore {
  /** 首次拉取（单飞去重）；缓存新鲜时直接回缓存。 */
  get(): Promise<ToolsWithUiMap>;
  /** 强制重拉（同刻多次调用共享同一个 in-flight promise）。 */
  refresh(): Promise<ToolsWithUiMap>;
  /** 同步读缓存（未拉取过为 null）——渲染路径不想 await。 */
  peek(): ToolsWithUiMap | null;
  /** 同步查一个 graph 全名（未命中/未拉取为 null）。 */
  lookup(graphName: string): McpToolUiInfo | null;
}

export interface ToolsWithUiStoreOptions {
  /** 缓存新鲜期（ms）；过期后 get() 重新拉取。默认 5 分钟。 */
  staleMs?: number;
  now?: () => number;
}

export function createToolsWithUiStore(
  fetcher: ToolsWithUiFetcher,
  opts: ToolsWithUiStoreOptions = {},
): ToolsWithUiStore {
  const staleMs = opts.staleMs ?? 5 * 60_000;
  const now = opts.now ?? (() => Date.now());
  let cache: ToolsWithUiMap | null = null;
  let fetchedAt = 0;
  let inflight: Promise<ToolsWithUiMap> | null = null;

  async function refresh(): Promise<ToolsWithUiMap> {
    // 单飞：挂载了 N 张卡的会话也只发一次请求
    if (inflight) return inflight;
    inflight = (async () => {
      try {
        const map = await fetcher();
        // 失败不落缓存（throw 在下面传播），成功才替换
        cache = map && typeof map === "object" ? map : {};
        fetchedAt = now();
        return cache;
      } finally {
        inflight = null;
      }
    })();
    return inflight;
  }

  function get(): Promise<ToolsWithUiMap> {
    // 启动竞态（sidecar 未连完 MCP server）会拿到空清单——空清单不能
    // 享受完整 stale 窗口（否则 app 卡最长哑 5 分钟，2026-11-07 实测），
    // 缩短为 15s 让下一次挂载/lookup 迅速重拉。
    const effStale = cache && Object.keys(cache).length === 0 ? 15_000 : staleMs;
    if (cache && now() - fetchedAt < effStale) return Promise.resolve(cache);
    return refresh();
  }

  function peek(): ToolsWithUiMap | null {
    return cache;
  }

  function lookup(graphName: string): McpToolUiInfo | null {
    const hit = cache?.[graphName] ?? null;
    // 自愈（2026-11-07 实测坑）：启动竞态会缓存到空清单（sidecar 还没连完
    // MCP server），而 lookup 纯读不刷新 → app 卡永远不渲染直到用户恰好
    // 触发一次 get。miss 且缓存已 stale 时后台 refresh——下一次组件渲染
    // （React 状态由消费方驱动）即命中。不阻塞当前渲染路径。
    if (!hit && cache && now() - fetchedAt >= staleMs) {
      void refresh().catch(() => undefined);
    }
    return hit;
  }

  return { get, refresh, peek, lookup };
}
