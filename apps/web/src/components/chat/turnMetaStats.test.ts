// turn 右下角 token 小字的换算：主指标 = 回合末上下文，累计/缓存进明细。
import { describe, expect, it } from "vitest";
import { endMetaPatch, turnDuration, turnMetaStats, usagePatch } from "./turnMetaStats";
import type { Block } from "./blocks/types";

type Meta = Extract<Block, { kind: "turn_meta" }>;

/** 最小块：kind + 一个鉴别字段 + 可选的累计输入/输出。 */
function bare(key: "t0Ms" | "elapsedS" | "inputTokens", v: number, input = 0, output = 0): Meta {
  return { kind: "turn_meta", [key]: v, inputTokens: input, outputTokens: output } as Meta;
}

describe("usagePatch（live：逐次调用叠加）", () => {
  it("主指标取最近一次调用的输入，累计输入与调用次数才叠加", () => {
    let cur = usagePatch(undefined, { input_tokens: 211_593, output_tokens: 1_304, cache_read_tokens: 131_072 });
    cur = usagePatch(cur, { input_tokens: 214_070, output_tokens: 274, cache_read_tokens: 211_584 });
    cur = usagePatch(cur, { input_tokens: 215_951, output_tokens: 695, cache_read_tokens: 214_528 });
    expect(cur.contextTokens).toBe(215_951);
    expect(cur.inputTokens).toBe(211_593 + 214_070 + 215_951);
    expect(cur.calls).toBe(3);
    expect(cur.outputTokens).toBe(1_304 + 274 + 695);
    expect(cur.cacheReadTokens).toBe(131_072 + 211_584 + 214_528);
  });

  it("已有块（turn.start 的计时块或上一帧）没有 token 字段时从 0 起", () => {
    const cur = usagePatch(bare("t0Ms", 1), { input_tokens: 10, output_tokens: 2 });
    expect(cur).toMatchObject({ contextTokens: 10, inputTokens: 10, calls: 1, outputTokens: 2 });
  });

  it("缺失/非法字段按 0 计，不产生 NaN", () => {
    const cur = usagePatch(undefined, { input_tokens: 10 });
    expect(cur).toMatchObject({ contextTokens: 10, calls: 1, outputTokens: 0, cacheReadTokens: 0 });
    expect(usagePatch(cur, {}).calls).toBe(2);
  });
});

describe("endMetaPatch（message.end 权威值定格）", () => {
  it("带明细键时原样换算", () => {
    expect(
      endMetaPatch({ input_tokens: 1000, output_tokens: 50, context_tokens: 400, calls: 3, cache_read_tokens: 900, reasoning_tokens: 20 }),
    ).toEqual({ inputTokens: 1000, outputTokens: 50, contextTokens: 400, calls: 3, cacheReadTokens: 900, reasoningTokens: 20 });
  });

  it("单次调用且 context 为 0（无 usage 的调用）时上下文取该次输入", () => {
    expect(endMetaPatch({ input_tokens: 120, output_tokens: 1, context_tokens: 0, calls: 1 })).toMatchObject({
      contextTokens: 120,
      calls: 1,
    });
  });

  it("老 sidecar 只有 elapsed/input/output：不伪造上下文与调用次数", () => {
    const patch = endMetaPatch({ elapsed_s: 3, input_tokens: 300, output_tokens: 10 });
    expect(patch).toEqual({ inputTokens: 300, outputTokens: 10 });
    expect("contextTokens" in patch).toBe(false);
  });

  it("undefined meta → 空补丁", () => {
    expect(endMetaPatch(undefined)).toEqual({});
  });

  it("completion 判定原样带进 turn_meta（done/failed/unknown）", () => {
    const completion = { status: "unknown" as const, summary: "证据不足，需用户确认", conflicts: ["测试未跑"] };
    expect(endMetaPatch({ elapsed_s: 1, completion })).toMatchObject({ completion });
  });
});

describe("turnMetaStats（显示换算）", () => {
  const reported: Meta = {
    kind: "turn_meta",
    elapsedS: 53.3,
    inputTokens: 1_070_598,
    outputTokens: 3_657,
    contextTokens: 215_951,
    calls: 5,
    cacheReadTokens: 985_600,
    reasoningTokens: 894,
  };

  it("用户报告的那个回合：上下文 21.6 万，缓存命中 92%，新增处理 8.5 万，推理占输出 24%", () => {
    expect(turnMetaStats(reported)).toEqual({
      context: 215_951,
      legacyOnly: false,
      totalInput: 1_070_598,
      calls: 5,
      cacheRead: 985_600,
      cachePct: 92.06,
      fresh: 1_070_598 - 985_600,
      output: 3_657,
      reasoningPct: 24,
    });
  });

  it("首次写入仍属于未命中，缺失或无效缓存不推算", () => {
    expect(turnMetaStats({ ...reported, cacheCreationTokens: 50 }).fresh).toBe(84_998);
    expect(turnMetaStats({ ...reported, cacheReadTokens: undefined }).fresh).toBeUndefined();
    expect(turnMetaStats({ ...reported, cacheReadTokens: 10_000_000 }).fresh).toBeUndefined();
  });

  it("跨小时、多调用和高命中率", () => {
    expect(turnDuration(4754)).toBe("1h19m14s");
    expect(turnDuration(60)).toBe("1m0s");
    expect(turnDuration(3.4)).toBe("3.4s");
    const stats = turnMetaStats(endMetaPatch({ input_tokens: 89846575, cache_read_tokens: 89583908,
      context_tokens: 568077, calls: 201, output_tokens: 100504, reasoning_tokens: 6117 }));
    expect(stats).toMatchObject({ fresh: 262667, cachePct: 99.71, context: 568077, calls: 201 });
  });

  it("无推理时不给推理占比；缓存明细只在有调用次数时给出", () => {
    expect(turnMetaStats({ ...reported, reasoningTokens: 0 } as Meta).reasoningPct).toBeUndefined();
    expect(turnMetaStats(bare("inputTokens", 10, 10)).cachePct).toBeUndefined();
  });

  it("老记录（只有累计输入）：标为 legacyOnly，主指标退回累计值且不编造明细", () => {
    const s = turnMetaStats(bare("elapsedS", 2, 300, 10));
    expect(s).toEqual({ context: 300, legacyOnly: true, totalInput: 300 });
  });

  it("没有任何 token 的小字（尚未出首帧）", () => {
    expect(turnMetaStats(bare("t0Ms", 1))).toEqual({ context: 0, legacyOnly: true, totalInput: 0 });
  });
});
