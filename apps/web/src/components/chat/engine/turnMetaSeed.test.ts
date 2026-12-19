// engine/handle 的 turn.state 探针 → turn-meta 预置回归测试。
//
// 存在的理由（用户反馈 2026-12-19「这个又不准了，这个是 subagent」）：一个已做
// 37 步操作的子代理，右下角只显示「1m42s · ↑3.35k · ↓1.4k · ⚡3次」。live
// turn-meta 完全由前端从 turn.start / usage 帧累加，视图中途接入（强制刷新、
// 晚打开子代理会话）没收到本轮开头的帧，计时与计数都从接入时刻起算。修复让
// turn.state 探针携带服务端权威快照（ctx._mods_t0 / ctx._turn_usage），前端用
// 它替换本地基数，后续 usage 帧在此基础上累加。
//
// 范式同 handleUsage.test.ts：把真实帧喂进真实 handle() reducer 做断言。

import { describe, expect, it, vi } from "vitest";
import { handle } from "@/components/chat/engine/handle";
import { ensureLive } from "@/components/chat/engine/liveBubble";
import type { EngineCtx } from "@/components/chat/engine/ctx";

function makeCtx(overrides: Record<string, unknown> = {}): EngineCtx {
  const ref = <T,>(v: T) => ({ current: v });
  const base = {
    i18nRef: ref({ tr: (k: string) => k, evText: (_e: unknown, f: string) => f }),
    activeSidRef: ref<string | null>(null),
    storeRef: ref<Record<string, unknown[]>>({}),
    liveBySessionRef: ref<Record<string, string | null>>({}),
    socketsRef: ref<Record<string, unknown>>({}),
    busyBySessionRef: ref<Record<string, boolean>>({}),
    compactionRef: ref<Record<string, unknown>>({}),
    serverRunningRef: ref<Record<string, boolean>>({}),
    reconcileTimerRef: ref<Record<string, unknown>>({}),
    streamAgentRef: ref<Record<string, string | null>>({}),
    orphanStreamRef: ref<Record<string, boolean>>({}),
    adoptedTurnRef: ref<Record<string, boolean>>({}),
    retryNoticeRef: ref<Record<string, string | null>>({}),
    seenTurnStartRef: ref<Record<string, boolean>>({}),
    steerQ: { itemsFor: () => [] },
    session: { agent_id: "dev-agent" },
    g: { sessions: [] as Array<{ id: string; title: string }> },
    syncDisplay: () => {},
    onUsageChange: vi.fn(),
    onContextChange: vi.fn(),
  };
  return { ...base, ...overrides } as unknown as EngineCtx;
}

type MetaBlock = {
  kind: string;
  t0Ms?: number;
  elapsedS?: number;
  inputTokens?: number;
  outputTokens?: number;
  calls?: number;
};
type Row = { id: string; role: string; turnId?: string; history?: boolean; blocks: MetaBlock[] };

const SID = "sub-1";
const STARTED_AT = 1_797_650_000;

/** 历史重放出的半截气泡（子代理本轮已落盘的 37 步），尚无 turn_meta。 */
function seedHistoryRow(ctx: EngineCtx, turnId = "turn-sub") {
  (ctx.storeRef.current as Record<string, Row[]>)[SID] = [
    { id: "a1", role: "assistant", turnId, history: true, blocks: [{ kind: "text" }] },
  ];
}

function row(ctx: EngineCtx): Row | undefined {
  return ((ctx.storeRef.current as Record<string, Row[]>)[SID] ?? [])[0];
}

function turnMeta(ctx: EngineCtx): MetaBlock | undefined {
  return row(ctx)?.blocks.find((b) => b.kind === "turn_meta");
}

const META = {
  started_at: STARTED_AT,
  input_tokens: 3350,
  output_tokens: 1400,
  calls: 12,
  cache_read_tokens: 2000,
  reasoning_tokens: 300,
  context_tokens: 900,
};

function probe(ctx: EngineCtx, extra: Record<string, unknown> = {}) {
  handle(ctx, SID, { event: "turn.state", running: true, turn_id: "turn-sub", turn_meta: META, ...extra });
}

describe("turn.state 探针：用服务端权威计量预置进行中 turn 的 turn-meta", () => {
  it("回归（2026-12-19）：中途接入的历史气泡拿到真实起点与累计用量", () => {
    const ctx = makeCtx();
    seedHistoryRow(ctx);
    probe(ctx);
    const tm = turnMeta(ctx);
    expect(tm?.t0Ms).toBe(STARTED_AT * 1000);
    expect(tm?.inputTokens).toBe(3350);
    expect(tm?.outputTokens).toBe(1400);
    expect(tm?.calls).toBe(12);
    expect(row(ctx)?.history).toBe(true); // 认领既有气泡，不新建第二条
    expect((ctx.storeRef.current as Record<string, Row[]>)[SID]).toHaveLength(1);
  });

  it("之后的 usage 帧在权威基数上继续累加，而不是从 0 重新数", () => {
    const ctx = makeCtx();
    seedHistoryRow(ctx);
    probe(ctx);
    // 下一帧到达时 ensureLive 认领同一 turnId 的气泡（与真实流一致）
    expect(ensureLive(ctx, SID, "turn-sub")).toBe("a1");
    handle(ctx, SID, {
      event: "usage",
      turn: { input_tokens: 1000, output_tokens: 50 },
    });
    const tm = turnMeta(ctx);
    expect(tm?.calls).toBe(13);
    expect(tm?.inputTokens).toBe(4350);
    expect(tm?.outputTokens).toBe(1450);
    expect(tm?.t0Ms).toBe(STARTED_AT * 1000);
  });

  it("接入后本地已数的部分被服务端基数替换（替换而非相加，防重复计数）", () => {
    const ctx = makeCtx();
    seedHistoryRow(ctx);
    // 接入后先到一帧 usage：本地从 0 起算（1 次调用、计时从现在开始）
    ensureLive(ctx, SID, "turn-sub");
    handle(ctx, SID, { event: "usage", turn: { input_tokens: 1000, output_tokens: 50 } });
    expect(turnMeta(ctx)?.calls).toBe(1);
    expect(turnMeta(ctx)?.t0Ms).toBeGreaterThan(0);
    // 探针快照晚于该帧（同序），已把它计入 12 次——整体替换
    probe(ctx);
    expect(turnMeta(ctx)?.t0Ms).toBe(STARTED_AT * 1000);
    expect(turnMeta(ctx)?.calls).toBe(12);
    expect(turnMeta(ctx)?.inputTokens).toBe(3350);
  });

  it("认领不到同 turnId 的气泡时不凭空建空壳", () => {
    const ctx = makeCtx();
    seedHistoryRow(ctx, "turn-other");
    probe(ctx);
    expect(row(ctx)?.blocks.some((b) => b.kind === "turn_meta")).toBe(false);
    expect((ctx.storeRef.current as Record<string, Row[]>)[SID]).toHaveLength(1);
  });

  it("探针不带 turn_meta（老 sidecar / 非 engine 入口）时无副作用", () => {
    const ctx = makeCtx();
    seedHistoryRow(ctx);
    handle(ctx, SID, { event: "turn.state", running: true, turn_id: "turn-sub" });
    expect(turnMeta(ctx)).toBeUndefined();
  });

  it("已定格（无 t0Ms）的 meta 不被覆盖", () => {
    const ctx = makeCtx();
    (ctx.storeRef.current as Record<string, Row[]>)[SID] = [
      { id: "a1", role: "assistant", turnId: "turn-sub", blocks: [{ kind: "turn_meta", elapsedS: 7 }] },
    ];
    probe(ctx);
    expect(turnMeta(ctx)).toEqual({ kind: "turn_meta", elapsedS: 7 });
  });
});
