import { describe, expect, it } from "vitest";
import { localTargetOf, resolveDraftAgentId } from "./draftTarget";
import { computeAgentGroups, agentGroupKeyOf, UNASSIGNED_GROUP } from "@/components/shell/useSessionGrouping";
import type { SessionMeta } from "@/lib/types";

const agents = [
  { id: "dev", name: "Dev", is_default: true },
  { id: "research", name: "Research" },
  { id: "writer", name: "Writer" },
];

describe("resolveDraftAgentId（P02-01 目标优先级）", () => {
  it("本次显式选择最高：不被入口/默认覆盖", () => {
    expect(resolveDraftAgentId({ target: "writer", draftAgentId: "research", agents })).toBe("writer");
  });
  it("入口指定 > 用户默认 > 首个", () => {
    expect(resolveDraftAgentId({ target: null, draftAgentId: "research", agents })).toBe("research");
    expect(resolveDraftAgentId({ target: null, draftAgentId: null, agents })).toBe("dev");
    expect(resolveDraftAgentId({ target: null, draftAgentId: null, agents: agents.slice(1) })).toBe("research");
    expect(resolveDraftAgentId({ target: null, draftAgentId: null, agents: [] })).toBeNull();
  });
  it("远端 peer 目标不是本地 agent；peer 前缀串绝不当作 id", () => {
    expect(localTargetOf("peer:vps")).toBeNull();
    expect(resolveDraftAgentId({ target: "peer:vps", draftAgentId: null, agents })).toBe("dev");
  });
});

function meta(p: Partial<SessionMeta> & { id: string }): SessionMeta {
  return { ...p } as unknown as SessionMeta;
}

describe("computeAgentGroups（P01-02 分组与隐藏）", () => {
  const rows = [
    meta({ id: "d1", agent_id: "dev", updated: 30 }),
    meta({ id: "r1", agent_id: "research", updated: 20 }),
    meta({ id: "d2", agent_id: "dev", updated: 10 }),
    meta({ id: "x", remote_peer: "vps", remote_peer_name: "vpsnode" }),
    meta({ id: "legacy" }),
  ];
  it("组序按用户排序；每组按活动倒序；空组保留作入口", () => {
    const groups = computeAgentGroups(rows, agents as never);
    expect(groups.map((g) => g.key)).toEqual(["dev", "research", "writer", "peer:vpsnode", UNASSIGNED_GROUP]);
    expect(groups[0].rows.map((r) => r.id)).toEqual(["d1", "d2"]);
    expect(groups[2].rows).toEqual([]);
    expect(groups[3].peerName).toBe("vpsnode");
  });
  it("远端优先于本地残留 agent_id；历史身份缺失进未分配", () => {
    expect(agentGroupKeyOf(meta({ id: "a", agent_id: "dev", remote_peer: "vps", remote_peer_name: "n" }))).toBe("peer:n");
    expect(agentGroupKeyOf(meta({ id: "b" }))).toBe(UNASSIGNED_GROUP);
  });
});
