/**
 * 任务中心纯逻辑层单测（P13 公共后台任务与智能体标签）。
 *
 * 节点环境、不渲染组件：钉住「去重 / 筛选交集 / 全局计数分离 / 标签文案」
 * 四条契约；浏览器层由 packaged UI e2e test_packaged_ui_task_origin_tags.py 覆盖。
 */
import { describe, expect, it } from "vitest";
import type { TaskOriginView, TaskRecord } from "./api/tasks";
import {
  buildTaskQuery,
  dedupeTasks,
  facetCountLabel,
  facetFilter,
  groupTasks,
  isFacetActive,
  originLabel,
  sourceSessionLabel,
  taskMatchesFilters,
  type TaskCenterFilters,
  type Tr,
} from "./taskCenter";

const tr: Tr = (key, values) => (values ? `${key}:${Object.values(values).join(",")}` : key);

function task(id: string, status: TaskRecord["status"], extra: Partial<TaskRecord> = {}): TaskRecord {
  return {
    id, status, command: "sleep 1", title: id, cwd: "/tmp", exit_code: null, pid: 1,
    origin_session: "s", notify: true, mode: "run", timeout_s: null, detached: false,
    created_at: 1, started_at: 1, ended_at: null, ...extra,
  };
}

function view(extra: Partial<TaskOriginView>): TaskOriginView {
  return {
    kind: "agent", agent_id: "a1", agent_name: "Dev", name_source: "live", agent_missing: false,
    agent_archived: false, short_id: "a1", name_duplicate: false, member_id: null, team_id: null,
    team_name: null, team_missing: false, ...extra,
  };
}

describe("P13-06 去重与分组", () => {
  it("按任务 ID 去重，先出现者保留，重放同一事件不产生重复行", () => {
    const rows = [task("t1", "running"), task("t2", "finished"), task("t1", "running")];
    expect(dedupeTasks(rows).map((t) => t.id)).toEqual(["t1", "t2"]);
  });

  it("分组沿用服务端顺序：running 置顶 + 新在前，筛选后不重排", () => {
    const rows = [task("t3", "running"), task("t2", "finished"), task("t1", "finished")];
    const g = groupTasks(dedupeTasks(rows));
    expect(g.running.map((t) => t.id)).toEqual(["t3"]);
    expect(g.recent.map((t) => t.id)).toEqual(["t2", "t1"]);
  });
});

describe("P13-02 标签筛选与状态条件取交集", () => {
  const rows = [
    task("d1", "running", { origin_agent_id: "dev", origin_kind: "agent" }),
    task("r1", "running", { origin_agent_id: "res", origin_kind: "agent" }),
    task("r2", "finished", { origin_agent_id: "res", origin_kind: "agent" }),
    task("s1", "running", { origin_kind: "system" }),
    task("u1", "finished"),
  ];
  const none: TaskCenterFilters = { origin: null, status: null };

  it("依次：全部 5 → 研究员 2 → 加运行中 1 → 清角色留状态 3 → 全清 5", () => {
    const res = facetFilter({ filter: "agent", filter_id: "res" });
    const f1 = { origin: res, status: null };
    const f2 = { origin: res, status: "running" as const };
    const f3 = { origin: null, status: "running" as const };
    const count = (f: TaskCenterFilters) => rows.filter((t) => taskMatchesFilters(t, f)).length;
    expect(count(none)).toBe(5);
    expect(count(f1)).toBe(2);
    expect(count(f2)).toBe(1);
    expect(count(f3)).toBe(3);
    expect(count(none)).toBe(5);
    expect(isFacetActive({ filter: "agent", filter_id: "res" }, f2)).toBe(true);
    expect(isFacetActive({ filter: "agent", filter_id: "dev" }, f2)).toBe(false);
  });

  it("系统/未知按类别筛，团队任务按 team_id 筛", () => {
    expect(facetFilter({ filter: "kind", filter_id: "system" })).toEqual({ kind: "category", id: "system" });
    expect(facetFilter({ filter: "team", filter_id: "t_abc" })).toEqual({ kind: "team", id: "t_abc" });
    expect(rows.filter((t) => taskMatchesFilters(t, { origin: { kind: "category", id: "unknown" }, status: null })).map((t) => t.id))
      .toEqual(["u1"]);
  });

  it("查询参数：服务端先筛选再分页；全局运行数不进查询（由响应 running_total 给出）", () => {
    expect(buildTaskQuery({ origin: { kind: "agent", id: "res" }, status: "running" }, 40, 20)).toEqual({
      agentId: "res", status: "running", offset: 40, limit: 20,
    });
    expect(buildTaskQuery({ origin: { kind: "team", id: "t_abc" }, status: null })).toMatchObject({
      teamId: "t_abc", offset: 0, limit: 50,
    });
    expect(buildTaskQuery(none)).toEqual({ offset: 0, limit: 50 });
  });
});

describe("计数徽标", () => {
  it("0 隐藏、1/99 原值、100 → 99+", () => {
    expect(facetCountLabel(0)).toBe("");
    expect(facetCountLabel(1)).toBe("1");
    expect(facetCountLabel(99)).toBe("99");
    expect(facetCountLabel(100)).toBe("99+");
  });
});

describe("P13-03/04 标签文案", () => {
  it("成员 = 个人名 + 团队名；团队主会话 = 团队 · 未指定", () => {
    const m = originLabel(view({ kind: "member", agent_name: "研究員一号", team_name: "研发群" }), tr);
    expect(m).toMatchObject({ name: "研究員一号", team: "研发群" });
    const t = originLabel(view({ kind: "team", agent_id: null, agent_name: null, team_id: "t1", team_name: "研发群" }), tr);
    expect(t).toMatchObject({ name: "originTeamUnassigned", team: "研发群" });
  });

  it("系统 / 未知智能体有独立文案，缺视图按未知处理", () => {
    expect(originLabel(view({ kind: "system", agent_id: null, agent_name: null }), tr).name).toBe("originSystem");
    expect(originLabel(view({ kind: "unknown", agent_id: null, agent_name: null }), tr).name).toBe("originUnknown");
    expect(originLabel(undefined, tr).name).toBe("originUnknown");
  });

  it("同名附短 ID；长名可查全文；改名后显示最新名", () => {
    const dup = originLabel(view({ name_duplicate: true, short_id: "z1" }), tr);
    expect(dup.name).toBe("Dev · z1");
    expect(dup.full).toContain("Dev · z1");
    const renamed = originLabel(view({ agent_name: "开发助手二号" }), tr);
    expect(renamed.name).toBe("开发助手二号");
  });

  it("失效回退快照并带文字标记：角色移除 / 归档 / 团队解散", () => {
    const gone = originLabel(view({ agent_missing: true, name_source: "snapshot", agent_name: "旧名" }), tr);
    expect(gone).toMatchObject({ name: "旧名", note: "originAgentMissing" });
    expect(gone.full).toContain("originAgentMissing");
    const arch = originLabel(view({ agent_archived: true }), tr);
    expect(arch.note).toBe("originArchived");
    const teamGone = originLabel(view({ kind: "member", team_id: "t9", team_missing: true }), tr);
    expect(teamGone.team).toBe("originTeamMissing");
  });
});

describe("sourceSessionLabel（来源会话 chip 文案）", () => {
  const tr = (key: string, values?: Record<string, string | number>) =>
    values ? `${key}:${JSON.stringify(values)}` : key;

  it("正常会话：展示标题 + 短 ID，可点", () => {
    const label = sourceSessionLabel(
      { id: "7978b025211f4f60b0478b778ad85a26", title: "开发助手 · 托盘指标", available: true, archived: false },
      tr,
    );
    expect(label).toEqual({
      title: "开发助手 · 托盘指标",
      note: undefined,
      full: "开发助手 · 托盘指标 · 7978b0",
      clickable: true,
    });
  });

  it("空标题回退「未命名会话」", () => {
    const label = sourceSessionLabel({ id: "abc123def", title: "", available: true, archived: false }, tr);
    expect(label.title).toBe("sessionUnnamed");
    expect(label.clickable).toBe(true);
  });

  it("已删除会话：不可点，文案「会话已删除」", () => {
    const label = sourceSessionLabel({ id: "deadbeef00", title: "", available: false, archived: false }, tr);
    expect(label.title).toBe("sessionMissing");
    expect(label.clickable).toBe(false);
    expect(label.full).toContain("deadbe");
  });

  it("已归档会话：仍可点，带归档说明", () => {
    const label = sourceSessionLabel({ id: "arch01", title: "旧会话", available: true, archived: true }, tr);
    expect(label.clickable).toBe(true);
    expect(label.note).toBe("sessionArchived");
    expect(label.full).toContain("sessionArchived");
  });

  it("无来源会话：不可点，文案「无来源会话」", () => {
    expect(sourceSessionLabel(null, tr)).toEqual({ title: "noSession", full: "noSession", clickable: false });
  });
});
