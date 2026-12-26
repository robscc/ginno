/**
 * PERF-10C hook 冒烟（SSR，node 环境）：useSessionGrouping 在真实 React 渲染
 * 管线中可用，结构索引字段（与当前时刻无关的部分）与纯函数一致。
 * 时间边界定时刷新依赖 useEffect + 真实计时器，node 环境不驱动，由纯函数
 * 的跨日/阈值用例覆盖。
 */
import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import {
  computeSessionGrouping,
  useSessionGrouping,
  type SessionGroupingInput,
} from "@/components/shell/useSessionGrouping";
import { makeFixture, makeInput } from "@/components/shell/__testutils__/sessionGroupingFixtures";

function Probe({ input }: { input: SessionGroupingInput }) {
  const g = useSessionGrouping(input);
  return (
    <pre>
      {JSON.stringify({
        visible: g.visibleSessions.map((s) => s.id),
        children: [...g.childrenOf.keys()].sort(),
        sorted: g.sortedSessions.map((s) => s.id),
        pinned: g.pinnedSessions.map((s) => s.id),
        runs: [...g.runsOf.keys()].sort(),
        descendants: g.visibleSessions.map((s) => g.descendantCount(s.id)),
        agentGroupCount: g.agentGroups.length,
        projectGroupCount: g.projectGroups.length,
      })}
    </pre>
  );
}

describe("PERF-10C useSessionGrouping hook 冒烟", () => {
  it("SSR 渲染成功，结构字段与 computeSessionGrouping 一致（agent/project 视图）", () => {
    const fixture = makeFixture(300, 7);
    for (const groupView of ["agent", "project", "time"] as const) {
      const input = makeInput(fixture, { groupView });
      const html = renderToStaticMarkup(<Probe input={input} />);
      const decoded = JSON.parse(
        html.replace(/^<pre>/, "").replace(/<\/pre>$/, "").replace(/&quot;/g, '"').replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">"),
      );
      const pure = computeSessionGrouping(input, Date.now());
      expect(decoded.visible).toEqual(pure.visibleSessions.map((s) => s.id));
      expect(decoded.children).toEqual([...pure.childrenOf.keys()].sort());
      expect(decoded.sorted).toEqual(pure.sortedSessions.map((s) => s.id));
      expect(decoded.pinned).toEqual(pure.pinnedSessions.map((s) => s.id));
      expect(decoded.runs).toEqual([...pure.runsOf.keys()].sort());
      expect(decoded.descendants).toEqual(pure.visibleSessions.map((s) => pure.descendantCount(s.id)));
      // 组数量与时间无关（组键集合可能随归档状态变化，这里只钉结构数量）。
      if (groupView === "agent") expect(decoded.agentGroupCount).toBeGreaterThanOrEqual(input.agents.length);
      else expect(decoded.agentGroupCount).toBe(0);
      if (groupView !== "project") expect(decoded.projectGroupCount).toBe(0);
    }
  });
});
