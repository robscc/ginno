/**
 * PERF-10C 合成数据夹具：确定性 PRNG 生成会话/工作流运行/角色/目录，
 * 供等价性回归与 100/500/1000/5000 规模基准共用。纯合成数据，不读真实库。
 */
import type { AgentConfig, FolderEntry, SessionMeta, WorkflowRun } from "@/lib/types";
import type { SessionGrouping, SessionGroupingInput, GroupView } from "@/components/shell/useSessionGrouping";

/** mulberry32：小而确定的 32 位 PRNG。 */
export function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** 本地时间 2026-12-26 12:00:00（避开 UTC 午夜边界，测试在任意时区稳定）。 */
export const FIXTURE_NOW_MS = new Date(2026, 11, 26, 12, 0, 0).getTime();

export const FIXTURE_AGENTS: AgentConfig[] = [
  { id: "dev", name: "Dev", icon: "code", color: "blue" },
  { id: "research", name: "Research", icon: "search", color: "green" },
  { id: "writer", name: "Writer", icon: "pen", color: "amber" },
  { id: "ops", name: "Ops", icon: "wrench", color: "rose" },
].map((a) => ({
  ...a,
  system_prompt: "",
  provider: "p",
  model: "m",
  tools_allow: [],
  memory_scope: "project",
})) as unknown as AgentConfig[];

export const FIXTURE_FOLDERS: FolderEntry[] = [
  { id: "f1", path: "/p/alpha", name: "alpha", access: "rw", load_rules: false },
  { id: "f2", path: "/p/beta", name: "beta", access: "rw", load_rules: false },
  { id: "f3", path: "/p/gamma", name: "", access: "rw", load_rules: false },
  { id: "f4", path: "/p/delta", name: "delta", access: "rw", load_rules: false },
];

export interface Fixture {
  sessions: SessionMeta[];
  workflowRuns: WorkflowRun[];
  selected: Set<string>;
  agents: AgentConfig[];
  folders: FolderEntry[];
}

const TYPES: Array<NonNullable<SessionMeta["type"]> | undefined> = [
  undefined, undefined, undefined, undefined, undefined, undefined, undefined, undefined,
  "main", "main", "subagent", "subagent", "delegation", "scheduled", "team", "team-member",
];

/** 生成 n 条会话的合成数据集（含子会话/隐藏子树/置顶/归档/远端 peer/项目挂载）。 */
export function makeFixture(n: number, seed: number): Fixture {
  const rnd = mulberry32(seed);
  const pick = <T,>(arr: T[]): T => arr[Math.floor(rnd() * arr.length)];
  const sessions: SessionMeta[] = [];
  const ids: string[] = [];
  for (let i = 0; i < n; i++) {
    const id = `s${i}`;
    ids.push(id);
    const type = pick(TYPES);
    const ageSec = Math.floor(rnd() * 20 * 86400);
    const updated = Math.floor(FIXTURE_NOW_MS / 1000) - ageSec;
    const created = updated - Math.floor(rnd() * 86400);
    const archived = rnd() < 0.12;
    const archived_auto = archived && rnd() < 0.5;
    const agentId = rnd() < 0.08 ? null : pick(FIXTURE_AGENTS).id;
    const remote = rnd() < 0.04;
    const s: SessionMeta = {
      id,
      title: `session ${i}`,
      icon: "chat",
      agent_id: agentId,
      provider: "p",
      model: "m",
      created,
      updated,
      type,
      pinned: rnd() < 0.05,
      archived,
      archived_auto,
      primary_folder: rnd() < 0.15 ? null : pick(["f1", "f2", "f3", "f4", "missing"]),
      remote_peer: remote ? "vps" : null,
      remote_peer_name: remote ? pick(["vpsnode", "edge"]) : null,
    };
    if ((type === "subagent" || type === "delegation") && ids.length > 1) {
      // 大多数挂在已有会话下，少量是孤儿（parent 不存在）。
      s.parent_session_id = rnd() < 0.1 ? "gone-parent" : pick(ids.slice(0, -1));
    }
    sessions.push(s);
  }
  // 少量「archived_auto 但 7 天内活跃」的会话：应回到正常分组。
  for (let i = 0; i < Math.max(1, Math.floor(n * 0.02)); i++) {
    const s = sessions[Math.floor(rnd() * sessions.length)];
    if (s.type !== "subagent" && s.type !== "delegation") {
      s.archived = true;
      s.archived_auto = true;
      s.updated = Math.floor(FIXTURE_NOW_MS / 1000) - Math.floor(rnd() * 3 * 86400);
    }
  }
  const workflowRuns: WorkflowRun[] = [];
  const runCount = Math.floor(n * 0.2);
  for (let i = 0; i < runCount; i++) {
    const hasTarget = rnd() < 0.85;
    const target = hasTarget ? pick(ids) : null;
    const started = Math.floor(FIXTURE_NOW_MS / 1000) - Math.floor(rnd() * 10 * 86400);
    workflowRuns.push({
      id: `r${i}`,
      workflow_id: "wf",
      name: `run ${i}`,
      status: "done",
      steps: [],
      started,
      updated: started + 10,
      present_in_session_id: target,
    });
  }
  const selected = new Set<string>();
  for (let i = 0; i < Math.max(2, Math.floor(n * 0.05)); i++) {
    selected.add(pick(ids));
  }
  selected.add("nonexistent-id");
  return {
    sessions,
    workflowRuns,
    selected,
    agents: FIXTURE_AGENTS,
    folders: FIXTURE_FOLDERS,
  };
}

export function makeInput(
  fixture: Fixture,
  opts: Partial<Pick<SessionGroupingInput, "agentFilter" | "groupView" | "ungroupedLabel" | "folders">> = {},
): SessionGroupingInput {
  return {
    sessions: fixture.sessions,
    workflowRuns: fixture.workflowRuns,
    agentFilter: opts.agentFilter ?? null,
    folders: opts.folders === undefined ? fixture.folders : opts.folders,
    groupView: (opts.groupView ?? "time") as GroupView,
    agents: fixture.agents,
    selected: fixture.selected,
    ungroupedLabel: opts.ungroupedLabel ?? "fixture-ungrouped",
  };
}

/** 把 SessionGrouping 归一化成可逐字段深比较的纯数据。 */
export function normalizeGrouping(g: SessionGrouping, sessions: SessionMeta[]) {
  const ids = (rows: SessionMeta[]) => rows.map((s) => s.id);
  return {
    hiddenIds: [...g.hiddenIds].sort(),
    visibleSessions: ids(g.visibleSessions),
    childrenOf: [...g.childrenOf.entries()]
      .map(([k, v]) => [k, ids(v)] as [string, string[]])
      .sort((a, b) => (a[0] < b[0] ? -1 : 1)),
    runsOf: [...g.runsOf.entries()]
      .map(([k, v]) => [k, v.map((r) => r.id)] as [string, string[]])
      .sort((a, b) => (a[0] < b[0] ? -1 : 1)),
    descendantCount: sessions.map((s) => [s.id, g.descendantCount(s.id)] as [string, number]),
    sortedSessions: ids(g.sortedSessions),
    pinnedSessions: ids(g.pinnedSessions),
    unpinnedSessions: ids(g.unpinnedSessions),
    isArchived: sessions.map((s) => [s.id, g.isArchived(s)] as [string, boolean]),
    activeUnpinned: ids(g.activeUnpinned),
    archivedSessions: ids(g.archivedSessions),
    selectedArchivedIds: g.selectedArchivedIds,
    archivedMonthGroups: g.archivedMonthGroups.map(([k, v]) => [k, ids(v)] as [string, string[]]),
    sessionGroups: g.sessionGroups.map(([k, v]) => [k, ids(v)] as [string, string[]]),
    projectGroups: g.projectGroups.map(([k, v]) => [k, ids(v)] as [string, string[]]),
    agentGroups: g.agentGroups.map((a) => ({
      key: a.key,
      agentId: a.agentId,
      peerName: a.peerName,
      name: a.name,
      color: a.color,
      icon: a.icon,
      rows: ids(a.rows),
    })),
    archiveCandidates: ids(g.archiveCandidates),
  };
}
