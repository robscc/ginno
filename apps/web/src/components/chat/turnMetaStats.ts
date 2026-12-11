// turn 右下角 token 小字的换算（纯函数，无 React）。
//
// 语义（2026-12-12）：`inputTokens` 是本回合各次模型调用完整提示词的累计——
// 上下文 × 调用次数，一个 21 万上下文调 30 次的回合会显示 600 多万。主指标
// 改为 `contextTokens`：回合末（最近一次调用）的上下文大小。累计值与缓存
// 命中进点开后的明细。老 sidecar / 老 turns.jsonl 没有 contextTokens，
// 按「只有累计值」显示（legacyOnly），不冒充上下文。

export type TurnMetaTokens = {
  inputTokens?: number;
  outputTokens?: number;
  contextTokens?: number;
  calls?: number;
  cacheReadTokens?: number;
  cacheCreationTokens?: number;
  reasoningTokens?: number;
};

const num = (v: unknown): number => (typeof v === "number" && Number.isFinite(v) ? v : 0);

/** usage 事件（一次模型调用）叠加到当前 turn-meta 上的补丁。 */
export function usagePatch(
  cur: TurnMetaTokens | undefined,
  t: Partial<Record<"input_tokens" | "output_tokens" | "cache_read_tokens" | "cache_creation_tokens", unknown>>,
): TurnMetaTokens {
  const input = num(t.input_tokens);
  return {
    contextTokens: input,
    inputTokens: num(cur?.inputTokens) + input,
    calls: num(cur?.calls) + 1,
    outputTokens: num(cur?.outputTokens) + num(t.output_tokens),
    cacheReadTokens: num(cur?.cacheReadTokens) + num(t.cache_read_tokens),
    cacheCreationTokens: num(cur?.cacheCreationTokens) + num(t.cache_creation_tokens),
  };
}

/** message.end 的 payload.meta（服务端权威值）→ 定格补丁；缺的键不带。 */
export function endMetaPatch(meta: Record<string, unknown> | undefined): TurnMetaTokens {
  const out: TurnMetaTokens = {};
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
  const reasoning = int("reasoning_tokens");
  if (reasoning !== undefined && out.contextTokens !== undefined) out.reasoningTokens = reasoning;
  return out;
}

export type TurnMetaStats = {
  /** 主指标：回合末上下文；老记录（只有累计值）时等于累计输入。 */
  context: number;
  /** 记录早于 context_tokens：拿不到上下文大小，只有累计输入。 */
  legacyOnly: boolean;
  /** 累计输入（上下文 × 调用次数）。 */
  totalInput: number;
  calls?: number;
  cacheRead?: number;
  /** 缓存命中占累计输入的百分比（0–100 整数）。 */
  cachePct?: number;
  /** 新处理的输入 = 累计输入 − 缓存命中 − 缓存写入。 */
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
    const cacheRead = num(block.cacheReadTokens);
    stats.cacheRead = cacheRead;
    stats.cachePct = totalInput > 0 ? Math.round((cacheRead / totalInput) * 100) : 0;
    stats.fresh = Math.max(0, totalInput - cacheRead - num(block.cacheCreationTokens));
    stats.output = num(output);
    if (typeof output === "number" && output > 0 && reasoning > 0)
      stats.reasoningPct = Math.round((reasoning / output) * 100);
  }
  return stats;
}
