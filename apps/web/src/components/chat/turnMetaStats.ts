// ↑ 本回合未命中缓存的累计输入。末次请求的上下文仅在明细中展示。


export type TurnMetaCompletion = {
  status: "done" | "failed" | "unknown";
  summary?: string;
  conflicts?: string[];
  claims?: string[];
  evidence?: unknown[];
};

export type TurnMetaTokens = {
  inputTokens?: number;
  outputTokens?: number;
  contextTokens?: number;
  calls?: number;
  cacheReadTokens?: number;
  cacheCreationTokens?: number;
  reasoningTokens?: number;
  completion?: TurnMetaCompletion;
};

const num = (v: unknown): number => (typeof v === "number" && Number.isFinite(v) ? v : 0);

/** usage 事件（一次模型调用）叠加到当前 turn-meta 上的补丁。 */
export function usagePatch(
  cur: TurnMetaTokens | undefined,
  t: Partial<Record<"input_tokens" | "output_tokens" | "cache_read_tokens" | "cache_creation_tokens" | "reasoning_tokens", unknown>>,
): TurnMetaTokens {
  const input = num(t.input_tokens);
  return {
    contextTokens: input,
    inputTokens: num(cur?.inputTokens) + input,
    calls: num(cur?.calls) + 1,
    outputTokens: num(cur?.outputTokens) + num(t.output_tokens),
    cacheReadTokens: num(cur?.cacheReadTokens) + num(t.cache_read_tokens),
    reasoningTokens: num(cur?.reasoningTokens) + num(t.reasoning_tokens),
    cacheCreationTokens: num(cur?.cacheCreationTokens) + num(t.cache_creation_tokens),
  };
}

/** message.end 的 payload.meta（服务端权威值）→ 定格补丁；缺的键不带。 */
export function endMetaPatch(meta: Record<string, unknown> | undefined): TurnMetaTokens {
  const out: TurnMetaTokens = {};
  const completion = meta?.completion;
  if (completion && typeof completion === "object" && "status" in completion) {
    out.completion = completion as TurnMetaCompletion;
  }
  if (!meta) return out;
  const int = (k: string) => {
    const v = meta[k];
    return typeof v === "number" && Number.isFinite(v) ? v : undefined;
  };
  const input = int("input_tokens");
  if (input !== undefined) out.inputTokens = input;
  const output = int("output_tokens");
  if (output !== undefined) out.outputTokens = output;
  const context = int("context_tokens");
  const calls = int("calls");
  if (context !== undefined && calls !== undefined) {
    // 只有一次调用时上下文 == 累计输入；多调用时 context_tokens 是末次值。
    out.contextTokens = context > 0 ? context : calls === 1 ? input : undefined;
    out.calls = calls;
  }
  const cacheRead = int("cache_read_tokens");
  if (cacheRead !== undefined && out.contextTokens !== undefined) out.cacheReadTokens = cacheRead;
  const written = int("cache_creation_tokens");
  if (written !== undefined) out.cacheCreationTokens = written;
  const reasoning = int("reasoning_tokens");
  if (reasoning !== undefined && out.contextTokens !== undefined) out.reasoningTokens = reasoning;
  return out;
}

export type TurnMetaStats = {
  /** 回合末上下文；老记录（只有累计值）时等于累计输入。 */
  context: number;
  /** 记录早于 context_tokens：拿不到上下文大小，只有累计输入。 */
  legacyOnly: boolean;
  /** 累计输入（上下文 × 调用次数）。 */
  totalInput: number;
  calls?: number;
  cacheRead?: number;
  /** 缓存命中占累计输入的百分比（最多两位小数）。 */
  cachePct?: number;
  /** 未缓存输入 = 累计输入 − 缓存读取，含首次写入。 */
  fresh?: number;
  output?: number;
  /** 输出中推理占的百分比；无推理或无输出时不给。 */
  reasoningPct?: number;
};

export function turnMetaStats(block: TurnMetaTokens): TurnMetaStats {
  const totalInput = num(block.inputTokens);
  const context = num(block.contextTokens);
  const output = block.outputTokens;
  const reasoning = num(block.reasoningTokens);
  const stats: TurnMetaStats = {
    context: context > 0 ? context : totalInput,
    legacyOnly: !(context > 0),
    totalInput,
  };
  if (typeof block.calls === "number" && context > 0) {
    stats.calls = block.calls;
    const cacheRead = block.cacheReadTokens;
    if (typeof cacheRead === "number" && cacheRead >= 0 && cacheRead <= totalInput) {
      stats.cacheRead = cacheRead;
      stats.cachePct = totalInput > 0 ? Math.round(cacheRead / totalInput * 10000) / 100 : 0;
      stats.fresh = totalInput - cacheRead;
    }
    stats.output = num(output);
    if (typeof output === "number" && output > 0 && reasoning > 0)
      stats.reasoningPct = Math.round((reasoning / output) * 100);
  }
  return stats;
}

export function turnDuration(seconds: number): string {
  const n = Math.max(0, Math.round(seconds));
  if (seconds < 60) return `${Math.max(0, seconds)}s`;
  return `${n >= 3600 ? `${Math.floor(n / 3600)}h` : ""}${Math.floor(n / 60) % 60}m${n % 60}s`;
}
