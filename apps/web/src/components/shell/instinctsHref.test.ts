import { describe, expect, it } from "vitest";
import { instinctsHref, teamMemberCandidates } from "./instinctsHref";

describe("instinctsHref (P12-04)", () => {
  it("个人空间带当前智能体", () => {
    expect(instinctsHref({ agentId: "dev", onTeam: false })).toBe("/instincts?agent_id=dev");
  });
  it("团队空间不带个人 id：先选团队成员（team=1）", () => {
    expect(instinctsHref({ agentId: "dev", onTeam: true })).toBe("/instincts?team=1");
    expect(instinctsHref({ agentId: null, onTeam: true })).toBe("/instincts?team=1");
  });
  it("没有当前人时不虚构归属；id 做 URL 编码", () => {
    expect(instinctsHref({ agentId: null, onTeam: false })).toBe("/instincts");
    expect(instinctsHref({ agentId: "a b", onTeam: false })).toBe("/instincts?agent_id=a%20b");
  });
});

describe("teamMemberCandidates (P12-04 团队入口先选成员)", () => {
  const teams = [
    {
      id: "t1", name: "群一", members: [
        { agent_id: "dev", display_name: "开发" },
        { agent_id: "research", display_name: "研究员" },
        { agent_id: "dev", display_name: "开发二号" },
      ],
    },
    { id: "t2", name: "旧群", archived: true, members: [{ agent_id: "writer", display_name: "写手" }] },
    { id: "t3", name: "空群", members: [] },
    { id: "t4", name: "坏数据", members: null },
    { id: "t5", name: "缺 id", members: [{ display_name: "无身份" }] },
  ];

  it("只列未归档团队的成员，按 agent_id 去重，空团队不出现", () => {
    expect(teamMemberCandidates(teams)).toEqual([
      { team_id: "t1", team_name: "群一", members: [
        { agent_id: "dev", display_name: "开发" },
        { agent_id: "research", display_name: "研究员" },
      ] },
    ]);
  });
  it("没有任何团队 / 成员 → 空数组（页面提示先添加成员，不回退到全部角色）", () => {
    expect(teamMemberCandidates([])).toEqual([]);
    expect(teamMemberCandidates([teams[2], teams[3]])).toEqual([]);
  });
  it("成员缺显示名时回退为 agent_id", () => {
    expect(teamMemberCandidates([{ id: "t", name: "n", members: [{ agent_id: "dev" }] }])[0].members)
      .toEqual([{ agent_id: "dev", display_name: "dev" }]);
  });
});
