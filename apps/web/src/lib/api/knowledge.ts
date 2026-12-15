/**
 * Knowledge base / LLMWiki, memory refinery and citations / web sources.
 *
 * Split out of lib/runtime.ts, which re-exports every name unchanged.
 */
import { BASE, H, json } from "./core";

export async function kbServers() {
  return json<Array<{ name: string; tools: string[] }>>(`${BASE}/kb/servers`);
}
export async function kbSearch(q: string) {
  return json<{ q: string; results: string[] }>(`${BASE}/kb/search?q=${encodeURIComponent(q)}`);
}
export async function kbList(path = "") {
  return json<{ path: string; results: string[] }>(`${BASE}/kb/list?path=${encodeURIComponent(path)}`);
}
// ---- knowledge base / LLMWiki (in-memory vault index) ----
export async function kbWikiSearch(q: string) {
  return json<{ ok: boolean; error?: string; results: import("../types").WikiSearchResult[] }>(
    `${BASE}/kb/wiki/search?q=${encodeURIComponent(q)}`,
  );
}
export async function kbWikiSearchByTag(tag: string) {
  return json<{ ok: boolean; error?: string; results: import("../types").WikiSearchResult[] }>(
    `${BASE}/kb/wiki/search?tag=${encodeURIComponent(tag)}`,
  );
}
export async function kbWikiList() {
  return json<{ ok: boolean; error?: string; vault_id?: string; pages: import("../types").WikiPage[] }>(`${BASE}/kb/wiki/list`);
}
export type CitingAnswer = {
  session_id: string;
  message_id: string;
  title: string;
  timestamp: number;
};

export async function kbWikiCitations(path: string, vault: string, offset = 0) {
  const query = new URLSearchParams({ path, vault, offset: String(offset) });
  return json<{ ok: boolean; total: number; answers: CitingAnswer[] }>(`${BASE}/kb/wiki/citations?${query}`);
}

export async function kbWikiArchiveWeb(url: string) {
  return json<{ ok: boolean; code?: string; page?: string; vault_id?: string; reused?: boolean; truncated?: boolean }>(
    `${BASE}/kb/wiki/archive-web`, { method: "POST", headers: H, body: JSON.stringify({ url }) },
  );
}

export async function kbWikiStats() {
  return json<import("../types").WikiStats>(`${BASE}/kb/wiki/stats`);
}
export async function kbWikiReindex() {
  return json<{ ok: boolean; indexed: number; tags: string[] }>(`${BASE}/kb/wiki/index`, {
    method: "POST",
  });
}
export async function kbWikiDiscover() {
  return json<import("../types").WikiDiscover>(`${BASE}/kb/wiki/discover`);
}
export async function kbWikiRelated(title: string, top_k = 10) {
  return json<{ ok: boolean; related: import("../types").WikiRelatedItem[]; clusters: unknown[] }>(
    `${BASE}/kb/wiki/related?title=${encodeURIComponent(title)}&top_k=${top_k}`,
  );
}
export async function kbWikiOrphans() {
  return json<{ ok: boolean; pages: import("../types").WikiPage[] }>(`${BASE}/kb/wiki/orphans`);
}
export async function kbWikiPage(path = "", title = "", vault = "") {
  const q = new URLSearchParams();
  if (path) q.set("path", path);
  if (title) q.set("title", title);
  if (vault) q.set("vault", vault);
  return json<import("../types").WikiPageDoc>(`${BASE}/kb/wiki/page?${q.toString()}`);
}
type WikiSave = { ok: boolean; error?: string; code?: string; path?: string;
  page?: import("../types").WikiPageDoc; current?: import("../types").WikiPageDoc | null };
export async function kbWikiPutPage(path: string, raw: string, ifVersion?: string, vault?: string) {
  return json<WikiSave>(`${BASE}/kb/wiki/page`, {
    method: "PUT",
    headers: H,
    body: JSON.stringify({ path, raw, if_version: ifVersion, vault }),
  });
}
export async function kbWikiCreatePage(path: string, raw: string, vault?: string) {
  return json<WikiSave>(`${BASE}/kb/wiki/page`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ path, raw, vault }),
  });
}
export type WikiProbe = {
    ok: boolean;
    error?: string;
    vault_path?: string;
    detected?: {
      namespace: string;
      wiki_dir: string;
      raw_dir: string;
      research_dir: string;
      memory_dir: string;
      todo_dir: string;
    };
    wiki_pages?: number;
    raw_pages?: number;
    has_index?: boolean;
    total_md?: number;
    indexed_pages?: number;
    skipped_formats?: Record<string, number>;
    auto_inject?: boolean;
};
export async function kbWikiProbe(path: string) {
  return json<WikiProbe>(`${BASE}/kb/wiki/probe?path=${encodeURIComponent(path)}`);
}
export async function kbWikiImport(path: string, autoInject?: boolean) {
  return json<{ ok: boolean; indexed?: number; vault_path?: string; error?: string }>(`${BASE}/kb/wiki/import`, {
    method: "POST", headers: H, body: JSON.stringify({ path, auto_inject: autoInject }),
  });
}
export type WikiCompileReport = {
  written: { doc: string; page: string }[];
  failed: { doc: string; reason: string }[];
  index: { status: "written" | "preserved" | "failed"; path?: string; pages: number } | null;
  remaining: number;
  broken: { page: string; link: string }[];
};
export async function kbWikiCompilePreview() {
  return json<{ ok: boolean; error?: string; raw_dir: string; wiki_dir: string; pending: number;
    files: { path: string; reason: string }[] }>(`${BASE}/kb/wiki/compile`);
}
export async function kbWikiCompileStatus(runId: string) {
  return json<{ ok: boolean; status?: string; error?: string; report?: WikiCompileReport }>(
    `${BASE}/kb/wiki/compile?run_id=${encodeURIComponent(runId)}`,
  );
}
export async function kbWikiPutConfig(data: object) {
  return json<{ ok: boolean }>(`${BASE}/kb/wiki/config`, {
    method: "PUT",
    headers: H,
    body: JSON.stringify(data),
  });
}

// ---- memory refinery (draft → review → apply; KB-aware promotion) ----
export async function getMemory(agentId?: string) {
  const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : "";
  return json<{
    ok: boolean;
    content: string;
    pool_count: number;
    draft_pending: boolean;
    drafts_pending: import("../types").MemoryDraftSummary[];
    kb_usable: boolean;
    status: import("../types").MemoryStatus;
    throttle?: import("../types").MemoryThrottle;
  }>(`${BASE}/memory${q}`);
}
export type HindsightStatus = { bank?: string; dashboard?: string | null } & (
  | { state: "connected"; memories: number; observations: number; last_write: string | null }
  | { state: "missing" | "unavailable" | "invalid_config" }
);

export function getHindsightStatus() {
  return json<HindsightStatus>(`${BASE}/memory/hindsight/status`);
}

export async function getMemoryStatus(agentId?: string) {
  const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : "";
  return json<{ ok: boolean } & import("../types").MemoryStatus>(`${BASE}/memory/status${q}`);
}
export async function putMemory(content: string, agentId?: string) {
  return json<{ ok: boolean; status: import("../types").MemoryStatus }>(`${BASE}/memory`, {
    method: "PUT",
    headers: H,
    body: JSON.stringify({ content, ...(agentId ? { agent_id: agentId } : {}) }),
  });
}
export async function removeMemorySection(lines: string[], agentId?: string) {
  return json<{ ok: boolean; removed: number; status: import("../types").MemoryStatus }>(
    `${BASE}/memory/sections/remove`,
    {
      method: "POST",
      headers: H,
      body: JSON.stringify({ lines, ...(agentId ? { agent_id: agentId } : {}) }),
    },
  );
}
export async function listMemoryDrafts(status?: string, limit = 50) {
  const q = new URLSearchParams({ limit: String(limit) });
  if (status) q.set("status", status);
  return json<{ ok: boolean; drafts: import("../types").MemoryDraftSummary[] }>(
    `${BASE}/memory/drafts?${q.toString()}`,
  );
}
export async function getMemoryDraftById(id: string) {
  return json<{ ok: boolean } & import("../types").MemoryDraft>(
    `${BASE}/memory/drafts/${encodeURIComponent(id)}`,
  );
}
export async function applyMemoryDraftById(
  id: string,
  opts: { content?: string; force?: boolean; truncate?: boolean } = {},
) {
  return json<{
    ok: boolean;
    error?: string;
    chars?: number;
    budget?: number;
    summarized_chars?: number;
    pool_remaining?: number;
  }>(`${BASE}/memory/drafts/${encodeURIComponent(id)}/apply`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({
      ...(opts.content !== undefined ? { content: opts.content } : {}),
      ...(opts.force ? { force: true } : {}),
      ...(opts.truncate ? { truncate: true } : {}),
    }),
  });
}
export async function discardMemoryDraftById(id: string) {
  return json<{ ok: boolean; had_draft?: boolean }>(
    `${BASE}/memory/drafts/${encodeURIComponent(id)}/discard`,
    { method: "POST" },
  );
}
export async function deleteExpiredMemoryDrafts() {
  return json<{ ok: boolean; removed: string[] }>(`${BASE}/memory/drafts/expired`, {
    method: "DELETE",
  });
}
export async function getMemoryPool(limit = 20, offset = 0) {
  return json<{ ok: boolean } & import("../types").MemoryPoolPage>(
    `${BASE}/memory/pool?limit=${limit}&offset=${offset}`,
  );
}
export async function clearMemoryPool() {
  return json<{ ok: boolean; removed?: number; error?: string }>(`${BASE}/memory/pool`, {
    method: "DELETE",
    headers: H,
    body: JSON.stringify({ confirm: true }),
  });
}
export async function getMemoryRuns(limit = 50) {
  return json<{ ok: boolean; runs: import("../types").MemoryRun[] }>(
    `${BASE}/memory/runs?limit=${limit}`,
  );
}
export async function retryMemoryRun(runId: string) {
  return json<{
    ok: boolean;
    retried_from?: string;
    draft_exists?: boolean;
    error?: string;
    message?: string;
    skipped?: string;
  }>(
    `${BASE}/memory/runs/${encodeURIComponent(runId)}/retry`,
    { method: "POST" },
  );
}
export async function getMemoryTrend(days = 30) {
  return json<{ ok: boolean; days: number; trend: import("../types").MemoryTrendRow[] }>(
    `${BASE}/memory/trend?days=${days}`,
  );
}
export async function splitMemoryDraft(id: string, keep: string[]) {
  return json<{ ok: boolean; error?: string } & import("../types").MemoryDraft>(
    `${BASE}/memory/drafts/${encodeURIComponent(id)}/split`,
    { method: "POST", headers: H, body: JSON.stringify({ keep }) },
  );
}
export async function getMemoryUsage(days = 7) {
  return json<{ ok: boolean } & import("../types").MemoryUsageSummary>(
    `${BASE}/memory/usage?days=${days}`,
  );
}
export async function summarizeMemory(provider?: string) {
  return json<
    {
      ok: boolean;
      draft_exists?: boolean;
      error?: string;
      message?: string;
      skipped?: string;
    } & import("../types").MemoryDraft
  >(`${BASE}/memory/summarize`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(provider ? { provider } : {}),
  });
}
export async function getMemoryDraft() {
  return json<{ ok: boolean } & import("../types").MemoryDraft>(`${BASE}/memory/draft`);
}
export async function applyMemoryDraft(content?: string, force?: boolean) {
  return json<{ ok: boolean; error?: string; summarized_chars?: number; pool_remaining?: number }>(
    `${BASE}/memory/draft/apply`,
    {
      method: "POST",
      headers: H,
      body: JSON.stringify({ ...(content !== undefined ? { content } : {}), ...(force ? { force: true } : {}) }),
    },
  );
}
export async function discardMemoryDraft() {
  return json<{ ok: boolean }>(`${BASE}/memory/draft/discard`, { method: "POST" });
}
export async function kbPromotePreview(text: string, title?: string) {
  return json<import("../types").PromotePreview>(`${BASE}/kb/wiki/promote/preview`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ text, ...(title ? { title } : {}) }),
  });
}
export async function kbPromoteApply(path: string, raw: string, removeFromMemory?: string[]) {
  return json<{ ok: boolean; error?: string; path?: string; removed_from_memory?: number }>(
    `${BASE}/kb/wiki/promote/apply`,
    {
      method: "POST",
      headers: H,
      body: JSON.stringify({
        path,
        raw,
        ...(removeFromMemory?.length ? { remove_from_memory: removeFromMemory } : {}),
      }),
    },
  );
}

// ---- citations & web sources (docs/citations-design.md) ----
export type WikiSourceTarget = { identity: string; title?: string; vault_id?: string; modified?: number };
export type SourceItem = { kind: "wiki" | "web"; ref: string; note?: string;
  status?: "verified" | "index_only" | "unverified" | "ambiguous";
  identity?: string; title?: string; vault_id?: string; modified?: number; candidates?: WikiSourceTarget[] };

export async function openExternal(url: string, localPreview = false) {
  return json<{ ok: boolean; error?: string }>(`${BASE}/open-external`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(localPreview ? { url, local_preview: true } : { url }),
  });
}

/** Click handler for rendered external links: WKWebView silently ignores
 *  target=_blank / window.open, so clicks route through the sidecar's
 *  /api/open-external (which launches the OS default browser, with the
 *  public-host guard). window.open stays as the fallback for a down
 *  sidecar (covers plain-browser dev, where it actually works). */
export function openLinkExternal(url: string, localPreview = false) {
  openExternal(url, localPreview)
    .then((r) => {
      if (!r.ok) window.open(url, "_blank", "noopener");
    })
    .catch(() => {
      window.open(url, "_blank", "noopener");
    });
}
export async function getCitationUsage(sort = "cited", limit = 20) {
  return json<{ ok: boolean; rows: Array<Record<string, unknown>> }>(
    `${BASE}/kb/wiki/usage?sort=${encodeURIComponent(sort)}&limit=${limit}`,
  );
}
export async function getWebUsage() {
  return json<{
    ok: boolean;
    engines: Array<{ engine: string; searches: number; hits_cited: number; cite_rate: number }>;
    top_domains: Array<{ domain: string; cited: number; fetched: number }>;
    total_searches: number;
    total_cited: number;
  }>(`${BASE}/kb/wiki/web-usage`);
}
export async function testWebSearch(engine: string) {
  return json<{ ok: boolean; results?: number; error?: string }>(`${BASE}/web/test-search`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ engine }),
  });
}
