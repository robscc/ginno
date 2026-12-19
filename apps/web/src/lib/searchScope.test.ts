import { describe, expect, it } from "vitest";
import type { AgentConfig, SessionMeta, Team } from "@/lib/types";
import {
  isOrphan,
  partitionBySource,
  scopeHiddenIds,
  sessionSource,
  sessionSourceText,
  shortSessionId,
} from "./searchScope";

// P01-03「搜索与远端」：同名个人 / 远端 / 团队会话各 1 条 + 真正孤儿子会话。
function meta(partial: Partial<SessionMeta> & { id: string }): SessionMeta {
  return { title: "同名会话", ...partial } as unknown as SessionMeta;
}

const sessions = [
  meta({ id: "personal-01", type: "main", agent_id: "dev", remote_peer: null }),
  meta({ id: "remote-0001", type: "main", remote_peer: "vps", remote_peer_name: "VPS 节点" }),
  meta({ id: "team-main01", type: "team" }),
  meta({ id: "member-0001", type: "team-member", parent_session_id: "team-main01" }),
  meta({ id: "orphan-0001", type: "subagent", parent_session_id: "gone-parent" }),
  meta({ id: "sched-00001", type: "scheduled" }),
  meta({ id: "sched-child1", type: "subagent", parent_session_id: "sched-00001" }),
];

const agents = [{ id: "dev", name: "开发助手" }] as unknown as AgentConfig[];
const teams = [{
  id: "T1", name: "研发群", project_slug: "default", main_session_id: "team-main01",
  members: [{ instance_id: "i1", agent_id: "research", display_name: "研究员", session_id: "member-0001", role: "member", status: "idle", status_detail: "" }],
}] as unknown as Team[];

describe("scopeHiddenIds（P01-03 范围）", () => {
  it("默认个人范围：与侧栏同一可见性——团队、团队子树与定时影子树都不进搜索", () => {
    const hidden = scopeHiddenIds(sessions, "personal");
    expect([...hidden].sort()).toEqual(["member-0001", "sched-00001", "sched-child1", "team-main01"]);
    expect(hidden.has("orphan-0001")).toBe(false);
  });

  it("显式跨空间：团队主会话与成员会话进入结果，定时影子树仍隐藏", () => {
    const hidden = scopeHiddenIds(sessions, "all");
    expect([...hidden].sort()).toEqual(["sched-00001", "sched-child1"]);
  });
});

describe("来源分组", () => {
  it("同名结果按来源（个人 / 远端 / 团队）区分，逐条以 id 去重", () => {
    const hidden = scopeHiddenIds(sessions, "all"); // 与弹窗一致：先按范围过滤
    const dup = [...sessions, sessions[0], sessions[1]].filter((s) => !hidden.has(s.id));
    const g = partitionBySource(dup);
    expect(g.personal.map((s) => s.id)).toEqual(["personal-01", "orphan-0001"]);
    expect(g.remote.map((s) => s.id)).toEqual(["remote-0001"]);
    expect(g.team.map((s) => s.id)).toEqual(["team-main01", "member-0001"]);
    expect(sessionSource(sessions[1])).toBe("remote");
  });

  it("孤儿子会话可定位且只出现一次", () => {
    expect(isOrphan(sessions[4], sessions)).toBe(true);
    expect(isOrphan(sessions[3], sessions)).toBe(false);
    expect(partitionBySource([...sessions, sessions[4]].filter((s) => !scopeHiddenIds(sessions, "personal").has(s.id))).personal
      .filter((s) => s.id === "orphan-0001")).toHaveLength(1);
  });

  it("逐行说明：所属空间 + 角色名或远端节点；团队结果能反查到团队", () => {
    expect(sessionSourceText(sessions[0], agents, teams)).toEqual({ space: "personal", who: "开发助手", team: undefined });
    expect(sessionSourceText(sessions[1], agents, teams)).toEqual({ space: "remote", who: "VPS 节点", team: undefined });
    expect(sessionSourceText(sessions[3], agents, teams)).toMatchObject({ space: "team", who: "研发群" });
    expect(sessionSourceText(sessions[3], agents, teams).team?.id).toBe("T1");
    expect(shortSessionId("remote-0001-xxxx")).toBe("remote-0");
  });
});
