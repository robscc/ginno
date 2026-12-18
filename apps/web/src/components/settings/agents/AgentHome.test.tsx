import { describe, expect, it } from "vitest";
import { recentSessionsOf } from "./AgentHome";

// P02-04：首页只显示本人近期工作；团队 / 定时 / 子会话 / 已归档不出现。
const s = (id: string, agent_id: string | null, updated: number, extra: object = {}) =>
  ({ id, agent_id, updated, ...extra }) as never;

describe("recentSessionsOf", () => {
  it("只列绑定该智能体的个人主会话，按活动倒序，受上限约束", () => {
    const list = [
      s("a1", "research", 10),
      s("b1", "writer", 50),
      s("a2", "research", 30, { archived: true }),
      s("a3", "research", 40, { parent_session_id: "a1" }),
      s("a4", "research", 20, { type: "scheduled" }),
      s("a5", "research", 60, { type: "quick" }),
      s("a6", null, 70),
    ];
    expect(recentSessionsOf(list as never, "research").map((x) => x.id)).toEqual(["a5", "a1"]);
    expect(recentSessionsOf(list as never, "nope")).toEqual([]);
    // 回归（集成时发现）：服务端普通会话 type 恒为 "main"，不能被当成特殊子树过滤掉。
    expect(recentSessionsOf([s("m1", "research", 5, { type: "main" })] as never, "research").map((x) => x.id)).toEqual(["m1"]);
  });
});
