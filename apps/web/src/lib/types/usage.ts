// ---- usage telemetry (usage-stats-design.md) ----
// Canonical token counters: input_tokens is the WHOLE prompt (cache portions
// included), so cache_hit_ratio = cache_read / input is always in [0, 1].
export interface UsageCounters {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  calls: number;
  /** 自动压缩次数（usage 流水 source=compaction 计数；老记录/无压缩为 0）。 */
  compactions?: number;
  cache_hit_ratio: number;
}
export interface UsageDailyPoint extends UsageCounters {
  date: string; // YYYY-MM-DD
  /** Per-model SKU rows for the day (bar-hover breakdown), tokens desc. */
  models?: UsageModelAgg[];
}
export interface UsageProviderAgg extends UsageCounters {
  provider: string;
  /** 展示名（API 层由 settings 的 provider 配置解析；未知 id 回退 provider 原值）。 */
  provider_name?: string;
}
export interface UsageModelAgg extends UsageCounters {
  provider: string;
  model: string;
  provider_name?: string;
}
export interface UsageSourceAgg extends UsageCounters {
  source: string; // usage-stats-design §3.6: chat / goal / workflow / …
}
export interface UsageOverview {
  ok: boolean;
  window: { days: number; from: string; to: string };
  today: UsageCounters;
  totals: UsageCounters;
  sessions_active: number;
  daily: UsageDailyPoint[];
  providers: UsageProviderAgg[];
  models: UsageModelAgg[];
  sources?: UsageSourceAgg[];
}
/** 一个 2 小时桶的用量：[gross, net, out, cache, requests] */
export type UsageGridCell = [gross: number, net: number, out: number, cache: number, requests: number];

/** 连续日历的 2 小时点格矩阵。grid[i] 对应 days[i]，每天固定 12 个桶（本地时间 00:00–24:00）。
 *  没有 jsonl 文件的日子也占一列，整行全 0 —— 前端不区分「无文件」与「零请求」。 */
export interface UsageGrid {
  ok: boolean;
  days: string[];
  grid: UsageGridCell[][];
}
export interface UsageSessionRow extends UsageCounters {
  session_id: string;
  project_slug: string | null;
  agent_id: string | null;
  last_active: number;
  title: string;
  icon: string;
  provider: string;
  model: string;
  deleted: boolean;
}
export interface UsageSessions {
  ok: boolean;
  sessions: UsageSessionRow[];
}
export interface UsageRequest {
  ts: number;
  session_id: string | null;
  project_slug: string | null;
  agent_id: string | null;
  turn_id: string | null;
  source: string;
  provider: string;
  model: string;
  provider_name?: string;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  latency_ms: number | null;
  ok: boolean;
  error: string | null;
}
export interface UsageRequests {
  ok: boolean;
  date: string;
  total: number;
  page: number;
  page_size: number;
  rows: UsageRequest[];
}
