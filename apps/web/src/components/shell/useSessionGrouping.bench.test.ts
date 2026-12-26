import { describe, expect, it } from "vitest";
import { performance } from "node:perf_hooks";
import { computeSessionGrouping } from "@/components/shell/useSessionGrouping";
import { referenceSessionGrouping } from "@/components/shell/__testutils__/sessionGroupingReference";
import {
  FIXTURE_NOW_MS,
  makeFixture,
  makeInput,
  normalizeGrouping,
} from "@/components/shell/__testutils__/sessionGroupingFixtures";

/**
 * PERF-10C 合成对照基准（默认跳过；GINNO_SIDEBAR_BENCH=1 时运行）：
 *   GINNO_SIDEBAR_BENCH=1 pnpm exec vitest run src/components/shell/useSessionGrouping.bench.test.ts
 * 同一份合成数据上对比重构前（reference，逐字 oracle）与重构后 computeSessionGrouping。
 */
const RUN_BENCH = process.env.GINNO_SIDEBAR_BENCH === "1";

function median(xs: number[]): number {
  const s = [...xs].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
}

function timeIt(fn: () => void, warmup: number, runs: number): number {
  for (let i = 0; i < warmup; i++) fn();
  const samples: number[] = [];
  for (let i = 0; i < runs; i++) {
    const t0 = performance.now();
    fn();
    samples.push(performance.now() - t0);
  }
  return median(samples);
}

describe.skipIf(!RUN_BENCH)("PERF-10C 侧栏分组合成基准（旧实现 vs 新实现）", () => {
  it("100/500/1000/5000 会话：中位耗时与等价校验", () => {
    const rows: Array<{ n: number; oldMs: number; newMs: number; speedup: number }> = [];
    for (const [n, seed] of [[100, 1], [500, 2], [1000, 3], [5000, 4]] as const) {
      const fixture = makeFixture(n, seed);
      // 时间视图 + 全量筛选：覆盖子会话挂载 / 工作流运行 / 天分组 / 归档全路径。
      const input = makeInput(fixture, { groupView: "time", agentFilter: null });
      // 先做一次等价校验，确保基准测的是同一结果。
      expect(normalizeGrouping(computeSessionGrouping(input, FIXTURE_NOW_MS), input.sessions)).toEqual(
        normalizeGrouping(referenceSessionGrouping(input, FIXTURE_NOW_MS), input.sessions),
      );
      const runs = n >= 1000 ? 9 : 15;
      const oldMs = timeIt(() => referenceSessionGrouping(input, FIXTURE_NOW_MS), 3, runs);
      const newMs = timeIt(() => computeSessionGrouping(input, FIXTURE_NOW_MS), 3, runs);
      rows.push({ n, oldMs, newMs, speedup: oldMs / newMs });
      console.log(
        `[PERF-10C bench] n=${String(n).padStart(4)}  old=${oldMs.toFixed(2)}ms  new=${newMs.toFixed(2)}ms  speedup=${(oldMs / newMs).toFixed(2)}x  (sessions=${fixture.sessions.length}, runs=${fixture.workflowRuns.length})`,
      );
    }
    // 基准只做记录，不设性能阈值（CI 机器抖动）；至少保证新实现不慢于旧实现 1.5x。
    for (const r of rows) expect(r.newMs).toBeLessThan(r.oldMs * 1.5 + 1);
  });
});
