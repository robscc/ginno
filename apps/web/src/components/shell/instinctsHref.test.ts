import { describe, expect, it } from "vitest";
import { instinctsHref } from "./instinctsHref";

describe("instinctsHref (P12-04)", () => {
  it("个人空间带当前智能体", () => {
    expect(instinctsHref({ agentId: "dev", onTeam: false })).toBe("/instincts?agent_id=dev");
  });
  it("团队空间不带 id：先选成员", () => {
    expect(instinctsHref({ agentId: "dev", onTeam: true })).toBe("/instincts");
  });
  it("没有当前人时不虚构归属；id 做 URL 编码", () => {
    expect(instinctsHref({ agentId: null, onTeam: false })).toBe("/instincts");
    expect(instinctsHref({ agentId: "a b", onTeam: false })).toBe("/instincts?agent_id=a%20b");
  });
});
