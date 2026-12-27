// ---- memory refinery (draft → review → apply) ----
export interface MemoryDraft {
  operation?: "forget" | null;
  id?: string;
  draft: string | null;
  previous?: string;
  diff?: string;
  pool_entries?: number;
  pool_cutoff?: number | null;
  created_at?: number;
  trigger?: string;
  provider?: string;
  model?: string;
  status?: MemoryDraftStatus;
  budget?: number;
  chars?: number;
  over_budget?: boolean;
}

export type MemoryDraftStatus = "pending" | "applied" | "discarded" | "expired";

/** Queue row (no body/diff) — Settings → 智能体 → 记忆 › 草稿队列. */
export interface MemoryDraftSummary {
  operation?: "forget" | null;
  id: string;
  created_at: number | null;
  resolved_at: number | null;
  trigger: string;
  provider: string;
  model: string;
  pool_entries: number;
  budget: number;
  chars: number;
  over_budget: boolean;
  status: MemoryDraftStatus;
  expired_reason?: string | null;
}

export interface MemorySection {
  heading: string;
  title: string;
  chars: number;
  lines: number;
  text: string;
}

export interface MemoryAgentRow {
  id: string;
  name: string;
  chars: number;
  entries: number;
  selected: boolean;
  has_index: boolean;
}

/** What memory is in effect this turn (file view + prompt view). */
export interface MemoryStatus {
  path: string;
  exists: boolean;
  updated_at: number | null;
  chars: number;
  budget: number;
  sections: MemorySection[];
  section_count: number;
  line_count: number;
  agent_id: string;
  agent_chars: number;
  agent_entries: number;
  agents: MemoryAgentRow[];
  injected_chars: number;
  injected_preview: string;
  truncated: boolean;
}

export interface MemoryRun {
  ts: number;
  run_id?: string;
  trigger?: string;
  status?: "success" | "failed" | "skipped" | string;
  reason?: string | null;
  provider?: string;
  model?: string;
  duration_ms?: number;
  input_tokens?: number;
  output_tokens?: number;
  cache_read_tokens?: number;
  pool_entries?: number;
  draft_id?: string;
  chars?: number;
  error?: string | null;
}

export interface MemoryPoolEntry {
  timestamp: number | null;
  session_id: string | null;
  agent_id: string | null;
  cited: boolean;
  chars: number;
  excerpt: string;
}

export interface MemoryPoolPage {
  total: number;
  cited: number;
  first_ts: number | null;
  last_ts: number | null;
  entries: MemoryPoolEntry[];
}

/** Daily watermark snapshot (memory/state.jsonl). */
export interface MemoryTrendRow {
  date: string;
  ts: number;
  pool: number;
  memory_chars: number;
  budget: number;
  drafts_pending: number;
}

export interface MemoryThrottle {
  until: number;
  active: boolean;
}

export interface MemoryUsageSummary {
  days: number;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  failed: number;
}

export interface PromoteSimilar {
  title: string;
  path: string;
  score: number;
}

export interface PromotePreview {
  ok: boolean;
  error?: string;
  suggestion?: "create" | "merge";
  merge_target?: PromoteSimilar | null;
  similar?: PromoteSimilar[];
  draft?: { path: string; raw: string; title: string };
}

export interface WikiPageDoc {
  ok: boolean;
  code?: string;
  version?: string;
  vault_id?: string;
  source_session?: string;
  source_url?: string;
  compiled_page?: string | null;
  exists?: boolean;
  error?: string;
  path: string;
  title: string;
  tags: string[];
  links: string[];
  raw: string;
}

export interface WikiStats {
  ok: boolean;
  error?: string;
  vault_path?: string;
  vault_id?: string;
  auto_inject?: boolean;
  total_pages?: number;
  pages_by_dir?: Record<string, number>;
  total_links?: number;
  total_tags?: number;
  unique_tags?: string[];
  last_indexed?: number;
}

export interface WikiAssocPair {
  a: string;
  b: string;
  score: number;
  type: string;
}
export interface WikiCluster {
  label: string;
  members: string[];
  density: number;
}
export interface WikiRelatedItem {
  title: string;
  score: number;
  type: string;
}
export interface WikiDiscover {
  ok: boolean;
  strong: WikiAssocPair[];
  clusters: WikiCluster[];
  isolated: string[];
  orphan_bridges: WikiAssocPair[];
  merge_candidates: { a: string; b: string; score: number }[];
  stats: { pages: number; edges: number };
}
