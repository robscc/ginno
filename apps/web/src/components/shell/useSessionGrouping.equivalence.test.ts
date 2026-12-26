import { describe, expect, it } from "vitest";
import {
  ARCHIVE_ALL_AFTER,
  SIDEBAR_ACTIVE_WINDOW,
  computeSessionGrouping,
  type SessionGroupingInput,
} from "@/components/shell/useSessionGrouping";
import { referenceSessionGrouping } from "@/components/shell/__testutils__/sessionGroupingReference";
import {
  FIXTURE_NOW_MS,
  makeFixture,
  makeInput,
  normalizeGrouping,
} from "@/components/shell/__testutils__/sessionGroupingFixtures";
import type { SessionMeta } from "@/lib/types";

function meta(p: Partial<SessionMeta> & { id: string }): SessionMeta {
  return { title: p.id, icon: "chat", agent_id: null, provider: "p", model: "m", created: 0, updated: 0, ...p } as SessionMeta;
}

const NOW = new Date(2026, 11, 26, 12, 0, 0).getTime();
const NOW_SEC = Math.floor(NOW / 1000);
const DAY = 86400;

function baseInput(over: Partial<SessionGroupingInput> = {}): SessionGroupingInput {
  return {
    sessions: [],
    workflowRuns: [],
    agentFilter: null,
    folders: [],
    groupView: "time",
    agents: [],
    selected: new Set<string>(),
    ungroupedLabel: "未分组",
    ...over,
  };
}

/** 新实现与旧实现（逐字 oracle）在给定 now 下必须逐字段一致。 */
function expectSameAsReference(input: SessionGroupingInput, nowMs = NOW) {
  const actual = computeSessionGrouping(input, nowMs);
  const expected = referenceSessionGrouping(input, nowMs);
  expect(normalizeGrouping(actual, input.sessions)).toEqual(normalizeGrouping(expected, input.sessions));
  return actual;
}

describe("PERF-10C 语义等价性（确定性场景，新实现 vs 旧实现 oracle）", () => {
  it("时间分组：置顶独立、组内 updated 倒序、归档/自动归档不出现", () => {
    const sessions = [
      meta({ id: "todayA", updated: NOW_SEC - 60 }),
      meta({ id: "todayB", updated: NOW_SEC - 30 }),
      meta({ id: "pinOld", pinned: true, updated: NOW_SEC - 40 * DAY }),
      meta({ id: "yest", updated: NOW_SEC - DAY }),
      meta({ id: "last7", updated: NOW_SEC - 3 * DAY }),
      meta({ id: "earlier", updated: NOW_SEC - 9 * DAY }),
      meta({ id: "manualArch", archived: true, updated: NOW_SEC - 100 }),
      meta({ id: "autoArchOld", archived: true, archived_auto: true, updated: NOW_SEC - 8 * DAY }),
      meta({ id: "autoArchFresh", archived: true, archived_auto: true, updated: NOW_SEC - 2 * DAY }),
      meta({ id: "pinArch", pinned: true, archived: true, updated: NOW_SEC - 2 * DAY }),
    ];
    const g = expectSameAsReference(baseInput({ sessions }));
    expect(g.pinnedSessions.map((s) => s.id)).toEqual(["pinArch", "pinOld"]);
    expect(g.sessionGroups.map(([k, rows]) => [k, rows.map((s) => s.id)])).toEqual([
      ["Today", ["todayB", "todayA"]],
      ["Yesterday", ["yest"]],
      ["Last7", ["autoArchFresh", "last7"]],
      ["Earlier", ["earlier"]],
    ]);
    expect(g.archivedSessions.map((s) => s.id)).toEqual(["manualArch", "autoArchOld"]);
  });

  it("隐藏子树：scheduled/team/team-member 与其嵌套子会话整条隐藏", () => {
    const sessions = [
      meta({ id: "main1", updated: NOW_SEC - 10 }),
      meta({ id: "sched", type: "scheduled", updated: NOW_SEC - 20 }),
      meta({ id: "subOfSched", type: "subagent", parent_session_id: "sched", created: 2, updated: NOW_SEC - 1 }),
      meta({ id: "subSubOfSched", type: "subagent", parent_session_id: "subOfSched", created: 1, updated: NOW_SEC - 1 }),
      meta({ id: "team", type: "team", updated: NOW_SEC - 30 }),
      meta({ id: "member", type: "team-member", parent_session_id: "team", updated: NOW_SEC - 30 }),
      meta({ id: "orphan", type: "subagent", parent_session_id: "ghost", updated: NOW_SEC - 50 }),
    ];
    const g = expectSameAsReference(baseInput({ sessions }));
    expect([...g.hiddenIds].sort()).toEqual(["member", "sched", "subOfSched", "subSubOfSched", "team"]);
    expect(g.visibleSessions.map((s) => s.id)).toEqual(["main1", "orphan"]);
    expect(g.sortedSessions.map((s) => s.id)).toEqual(["main1", "orphan"]);
  });

  it("子会话按 created 倒序挂父行、不进天分组；孤儿子会话回顶层", () => {
    const sessions = [
      meta({ id: "p", updated: NOW_SEC - 10 }),
      meta({ id: "cOld", type: "subagent", parent_session_id: "p", created: 100, updated: NOW_SEC - 1 }),
      meta({ id: "cNew", type: "subagent", parent_session_id: "p", created: 300, updated: NOW_SEC - 2 }),
      meta({ id: "dMid", type: "delegation", parent_session_id: "p", created: 200, updated: NOW_SEC - 3 }),
      meta({ id: "cOfC", type: "subagent", parent_session_id: "cOld", created: 50, updated: NOW_SEC - 4 }),
      meta({ id: "orphan", type: "subagent", parent_session_id: "missing", created: 10, updated: NOW_SEC - 5 }),
    ];
    const g = expectSameAsReference(baseInput({ sessions }));
    expect([...(g.childrenOf.get("p") ?? [])].map((s) => s.id)).toEqual(["cNew", "dMid", "cOld"]);
    expect([...(g.childrenOf.get("cOld") ?? [])].map((s) => s.id)).toEqual(["cOfC"]);
    expect(g.sessionGroups[0][1].map((s) => s.id)).toEqual(["orphan", "p"]);
    expect(g.descendantCount("p")).toBe(4);
    expect(g.descendantCount("cOld")).toBe(1);
    expect(g.descendantCount("cOfC")).toBe(0);
    expect(g.descendantCount("orphan")).toBe(0);
  });

  it("workflow 运行只挂可见父会话，按 started 正序；被筛选掉的父不挂", () => {
    const sessions = [
      meta({ id: "p1", agent_id: "dev", updated: NOW_SEC - 10 }),
      meta({ id: "p2", agent_id: "research", updated: NOW_SEC - 20 }),
    ];
    const workflowRuns = [
      { id: "r2", workflow_id: "w", name: "r2", status: "done", steps: [], started: 200, updated: 200, present_in_session_id: "p1" },
      { id: "r1", workflow_id: "w", name: "r1", status: "done", steps: [], started: 100, updated: 100, present_in_session_id: "p1" },
      { id: "rOrphan", workflow_id: "w", name: "rOrphan", status: "done", steps: [], started: 50, updated: 50, present_in_session_id: "ghost" },
      { id: "rNoTarget", workflow_id: "w", name: "rNoTarget", status: "done", steps: [], started: 10, updated: 10 },
    ];
    const all = expectSameAsReference(baseInput({ sessions, workflowRuns }));
    expect(all.runsOf.get("p1")?.map((r) => r.id)).toEqual(["r1", "r2"]);
    expect(all.runsOf.has("p2")).toBe(false);
    const filtered = expectSameAsReference(baseInput({ sessions, workflowRuns, agentFilter: "dev" }));
    expect([...filtered.runsOf.keys()]).toEqual(["p1"]);
  });

  it("agent 筛选：本地 agent_id 与 peer:<name> 两种键，且隐藏仍优先", () => {
    const sessions = [
      meta({ id: "a1", agent_id: "dev", updated: NOW_SEC - 10 }),
      meta({ id: "a2", agent_id: "research", updated: NOW_SEC - 20 }),
      meta({ id: "peer1", agent_id: "dev", remote_peer: "vps", remote_peer_name: "vpsnode", updated: NOW_SEC - 30 }),
      meta({ id: "peer2", remote_peer: "vps", remote_peer_name: "edge", updated: NOW_SEC - 40 }),
      meta({ id: "hidden", agent_id: "dev", type: "scheduled", updated: NOW_SEC - 50 }),
    ];
    const local = expectSameAsReference(baseInput({ sessions, agentFilter: "dev" }));
    expect(local.visibleSessions.map((s) => s.id)).toEqual(["a1", "peer1"]);
    const peer = expectSameAsReference(baseInput({ sessions, agentFilter: "peer:vpsnode" }));
    expect(peer.visibleSessions.map((s) => s.id)).toEqual(["peer1"]);
  });

  it("归档区：YYYY-MM 倒序分月、多选仅归档子集且保序、一键归档候选 14 天", () => {
    const sessions = [
      meta({ id: "archNov", archived: true, updated: new Date(2026, 10, 15, 10).getTime() / 1000 }),
      meta({ id: "archDec", archived: true, updated: new Date(2026, 11, 20, 10).getTime() / 1000 }),
      meta({ id: "cand", updated: NOW_SEC - (ARCHIVE_ALL_AFTER + 10) }),
      meta({ id: "notCand", updated: NOW_SEC - (ARCHIVE_ALL_AFTER - 10) }),
      meta({ id: "archCand", archived: true, updated: NOW_SEC - (ARCHIVE_ALL_AFTER + 100) }),
      meta({ id: "pinCand", pinned: true, updated: NOW_SEC - (ARCHIVE_ALL_AFTER + 100) }),
    ];
    const selected = new Set(["notCand", "archDec", "ghost", "archNov", "cand"]);
    const g = expectSameAsReference(baseInput({ sessions, selected }));
    expect(g.archivedMonthGroups.map(([k, rows]) => [k, rows.map((s) => s.id)])).toEqual([
      ["2026-12", ["archDec", "archCand"]],
      ["2026-11", ["archNov"]],
    ]);
    expect(g.selectedArchivedIds).toEqual(["archDec", "archNov"]);
    expect(g.archiveCandidates.map((s) => s.id)).toEqual(["cand"]);
  });

  it("项目视图：文件夹名分组、缺失/空名归未分组且垫底、组序按最近活动", () => {
    const folders = [
      { id: "f1", path: "/p/a", name: "alpha", access: "rw" as const, load_rules: false },
      { id: "f2", path: "/p/b", name: "beta", access: "rw" as const, load_rules: false },
      { id: "f3", path: "/p/c", name: "", access: "rw" as const, load_rules: false },
    ];
    const sessions = [
      meta({ id: "sBeta", primary_folder: "f2", updated: NOW_SEC - 10 }),
      meta({ id: "sUngrouped", primary_folder: null, updated: NOW_SEC - 20 }),
      meta({ id: "sAlpha", primary_folder: "f1", updated: NOW_SEC - 30 }),
      meta({ id: "sMissing", primary_folder: "gone", updated: NOW_SEC - 40 }),
      meta({ id: "sPathName", primary_folder: "f3", updated: NOW_SEC - 50 }),
      meta({ id: "sPinned", primary_folder: "f1", pinned: true, updated: NOW_SEC - 5 }),
    ];
    const g = expectSameAsReference(baseInput({ sessions, folders, groupView: "project" }));
    expect(g.projectGroups.map(([k, rows]) => [k, rows.map((s) => s.id)])).toEqual([
      ["beta", ["sBeta"]],
      ["alpha", ["sAlpha"]],
      ["/p/c", ["sPathName"]],
      ["未分组", ["sUngrouped", "sMissing"]],
    ]);
    // 非 project 视图下不产出项目分组（与旧实现一致）。
    expect(expectSameAsReference(baseInput({ sessions, folders, groupView: "time" })).projectGroups).toEqual([]);
  });

  it("智能体视图：组序=用户排序→peer 名排序→未分配；置顶不进组；空组保留", () => {
    const agents = [
      { id: "dev", name: "Dev", icon: "code", color: "blue", system_prompt: "", provider: "p", model: "m", tools_allow: [], memory_scope: "project" },
      { id: "writer", name: "Writer", icon: "pen", color: "amber", system_prompt: "", provider: "p", model: "m", tools_allow: [], memory_scope: "project" },
    ] as never;
    const sessions = [
      meta({ id: "d1", agent_id: "dev", updated: NOW_SEC - 10 }),
      meta({ id: "dPin", agent_id: "dev", pinned: true, updated: NOW_SEC - 5 }),
      meta({ id: "d2", agent_id: "dev", updated: NOW_SEC - 30 }),
      meta({ id: "pEdge", remote_peer: "vps", remote_peer_name: "edge", updated: NOW_SEC - 20 }),
      meta({ id: "pVps", remote_peer: "vps", remote_peer_name: "vpsnode", updated: NOW_SEC - 25 }),
      meta({ id: "legacy", updated: NOW_SEC - 40 }),
      meta({ id: "other", agent_id: "research", updated: NOW_SEC - 15 }),
    ];
    const g = expectSameAsReference(baseInput({ sessions, agents, groupView: "agent" }));
    // 不在 agents 清单里的本地 agent_id 不会成组（与旧实现一致，由调用方保证清单完整）。
    expect(g.agentGroups.map((a) => a.key)).toEqual(["dev", "writer", "peer:edge", "peer:vpsnode", "__unassigned__"]);
    expect(g.agentGroups[0].rows.map((s) => s.id)).toEqual(["d1", "d2"]);
    expect(g.agentGroups[1].rows).toEqual([]);
    expect(g.agentGroups[2].rows.map((s) => s.id)).toEqual(["pEdge"]);
  });

  it("跨日刷新：本地午夜后 Today 迁移为 Yesterday（新实现与旧实现同刻一致）", () => {
    const before = new Date(2026, 11, 26, 23, 59, 30).getTime();
    const after = new Date(2026, 11, 27, 0, 0, 30).getTime();
    const sessions = [
      meta({ id: "dec26", updated: Math.floor(new Date(2026, 11, 26, 10, 0, 0).getTime() / 1000) }),
      meta({ id: "dec25", updated: Math.floor(new Date(2026, 11, 25, 10, 0, 0).getTime() / 1000) }),
    ];
    const input = baseInput({ sessions });
    const b = expectSameAsReference(input, before);
    const a = expectSameAsReference(input, after);
    expect(b.sessionGroups.map(([k, rows]) => [k, rows.map((s) => s.id)])).toEqual([
      ["Today", ["dec26"]],
      ["Yesterday", ["dec25"]],
      ["Last7", []],
      ["Earlier", []],
    ]);
    expect(a.sessionGroups.map(([k, rows]) => [k, rows.map((s) => s.id)])).toEqual([
      ["Today", []],
      ["Yesterday", ["dec26"]],
      ["Last7", ["dec25"]],
      ["Earlier", []],
    ]);
  });

  it("自动归档 7 天阈值与一键归档 14 天阈值按秒精确翻转", () => {
    const updated = NOW_SEC - 100 * DAY;
    const auto = meta({ id: "auto", archived: true, archived_auto: true, updated });
    const candidate = meta({ id: "cand", updated });
    // auto：nowSec - updated === WINDOW 仍活跃；=== WINDOW + 1 变归档。
    const edgeActiveMs = (updated + SIDEBAR_ACTIVE_WINDOW) * 1000;
    const edgeArchivedMs = (updated + SIDEBAR_ACTIVE_WINDOW + 1) * 1000;
    const input = baseInput({ sessions: [auto, candidate] });
    const active = expectSameAsReference(input, edgeActiveMs);
    expect(active.isArchived(auto)).toBe(false);
    expect(active.archivedSessions).toEqual([]);
    const archived = expectSameAsReference(input, edgeArchivedMs);
    expect(archived.isArchived(auto)).toBe(true);
    expect(archived.archivedSessions.map((s) => s.id)).toEqual(["auto"]);
    // 候选：=== ARCHIVE_ALL_AFTER 不算；+1 秒进入候选。
    const fresh = meta({ id: "fresh", updated: Math.floor(NOW / 1000) });
    const candInput = baseInput({ sessions: [fresh] });
    const t0 = (fresh.updated + ARCHIVE_ALL_AFTER) * 1000;
    expect(expectSameAsReference(candInput, t0).archiveCandidates).toEqual([]);
    expect(expectSameAsReference(candInput, t0 + 1000).archiveCandidates.map((s) => s.id)).toEqual(["fresh"]);
  });

  it("空列表与全隐藏边界不炸、输出一致", () => {
    expect(expectSameAsReference(baseInput())).toMatchObject({
      visibleSessions: [], pinnedSessions: [], archivedSessions: [],
    });
    const sessions = [meta({ id: "t", type: "team", updated: NOW_SEC })];
    expect(expectSameAsReference(baseInput({ sessions, groupView: "agent" })).visibleSessions).toEqual([]);
  });
});

describe("PERF-10C 随机合成对照：100/500/1000/5000 会话逐字段等价", () => {
  const cases: Array<{ n: number; seeds: number[] }> = [
    { n: 100, seeds: [1, 2, 3, 4, 5] },
    { n: 500, seeds: [11, 12, 13] },
    { n: 1000, seeds: [21, 22] },
    { n: 5000, seeds: [31] },
  ];
  for (const { n, seeds } of cases) {
    for (const seed of seeds) {
      it(`n=${n} seed=${seed}：三种视图 × 筛选 × 多时间点`, () => {
        const fixture = makeFixture(n, seed);
        const filters: Array<string | null> = [null, "dev", "peer:vpsnode", "missing-agent"];
        const views = ["time", "project", "agent"] as const;
        for (const groupView of views) {
          for (const agentFilter of filters) {
            const input = makeInput(fixture, { groupView, agentFilter });
            for (const offsetMs of [0, DAY * 1000, 8 * DAY * 1000, 15 * DAY * 1000]) {
              expectSameAsReference(input, FIXTURE_NOW_MS + offsetMs);
            }
          }
        }
      });
    }
  }
});
