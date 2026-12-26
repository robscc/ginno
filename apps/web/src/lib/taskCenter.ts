/**
 * 任务中心（后台任务）的纯逻辑层——P13 公共后台任务与智能体标签
 * （docs/agent-product-review 技术方案 §8.2）。
 *
 * 组件 TaskCenter.tsx 只负责渲染与请求编排；下面这些规则全部在这里并可被
 * vitest 直接断言：
 *
 * - **去重**：列表按任务 ID 去重（轮询/重连重放同一事件不得出现重复行）；
 * - **分组与排序不变**：筛选只过滤，仍按 running 置顶 + 服务端顺序分
 *   「运行中 / 最近完成」两组；
 * - **标签文案**：成员 = 个人名 + 团队名；团队主会话 = 「团队 · 未指定」；
 *   纯系统 = 「系统」；历史来源缺失 = 「未知智能体」；同名附短 ID；角色/
 *   团队失效时回退名称快照并带文字标记（不只靠颜色）；
 * - **计数**：分面计数 0 隐藏、>99 显示 99+（完整值放 title）；全局运行数与
 *   列表结果数分开标注。
 */

import {
  TASK_TERMINAL,
  type SourceSessionView,
  type TaskListQuery,
  type TaskOriginFacet,
  type TaskOriginView,
  type TaskRecord,
} from "./api/tasks";

/** 非 hook 场景的宽松翻译函数（与 TaskCenter 的 Tr 同形）。 */
export type Tr = (key: string, values?: Record<string, string | number>) => string;

/** 发起身份筛选：按稳定身份（agent_id / team_id），类别筛选只在无身份时用。 */
export type OriginFilter =
  | { kind: "agent"; id: string }
  | { kind: "team"; id: string }
  | { kind: "category"; id: "system" | "unknown" | "member" | "agent" | "team" }
  | null;

export type StatusFilter = "running" | "done" | null;

export interface TaskCenterFilters {
  origin: OriginFilter;
  status: StatusFilter;
}

export const TASK_PAGE_SIZE = 50;
export const FACET_CAP = 99;

/** 分面 → 筛选条件（与后端 facet_key 的 filter/filter_id 一一对应）。 */
export function facetFilter(facet: Pick<TaskOriginFacet, "filter" | "filter_id">): OriginFilter {
  if (facet.filter === "agent" || facet.filter === "team") {
    return { kind: facet.filter, id: facet.filter_id };
  }
  const id = facet.filter_id;
  if (id === "system" || id === "unknown" || id === "team" || id === "member" || id === "agent") {
    return { kind: "category", id };
  }
  return null;
}

/** 任务行 → 稳定身份筛选：成员/个人按 agent_id，团队任务按 team_id，其余按类别。 */
export function taskOriginFilter(t: Pick<TaskRecord, "origin_kind" | "origin_agent_id" | "origin_team_id">): OriginFilter {
  if (t.origin_kind === "team" && t.origin_team_id) return { kind: "team", id: t.origin_team_id };
  if (t.origin_agent_id) return { kind: "agent", id: t.origin_agent_id };
  return { kind: "category", id: t.origin_kind ?? "unknown" };
}

/** 点击标签：已选中同一身份 → 取消该条件；否则切换到新身份。 */
export function toggleOriginFilter(current: OriginFilter, target: OriginFilter): OriginFilter {
  return sameOriginFilter(current, target) ? null : target;
}

/** 行内标签是否处于选中态（与筛选条分面同一判据）。 */
export function isTaskOriginActive(
  t: Pick<TaskRecord, "origin_kind" | "origin_agent_id" | "origin_team_id">, f: TaskCenterFilters,
): boolean {
  return sameOriginFilter(taskOriginFilter(t), f.origin);
}

export function sameOriginFilter(a: OriginFilter, b: OriginFilter): boolean {
  if (!a || !b) return a === b;
  return a.kind === b.kind && a.id === b.id;
}

export function hasAnyFilter(f: TaskCenterFilters): boolean {
  return f.origin !== null || f.status !== null;
}

/** 同一分面是否处于选中态（点它再点一次 = 取消该条件）。 */
export function isFacetActive(facet: Pick<TaskOriginFacet, "filter" | "filter_id">, f: TaskCenterFilters): boolean {
  return sameOriginFilter(facetFilter(facet), f.origin);
}

export function buildTaskQuery(f: TaskCenterFilters, offset = 0, limit = TASK_PAGE_SIZE): TaskListQuery {
  const q: TaskListQuery = { offset, limit };
  if (f.origin?.kind === "agent") q.agentId = f.origin.id;
  else if (f.origin?.kind === "team") q.teamId = f.origin.id;
  else if (f.origin?.kind === "category") q.kind = f.origin.id;
  if (f.status) q.status = f.status;
  return q;
}

/** 按任务 ID 去重，先出现者保留（服务端已 running 置顶）。 */
export function dedupeTasks(tasks: TaskRecord[]): TaskRecord[] {
  const seen = new Set<string>();
  const out: TaskRecord[] = [];
  for (const t of tasks) {
    if (!t?.id || seen.has(t.id)) continue;
    seen.add(t.id);
    out.push(t);
  }
  return out;
}

/** 任务是否处于选中条件下（乐观/重连合并时用于本地兜底过滤）。 */
export function taskMatchesFilters(t: TaskRecord, f: TaskCenterFilters): boolean {
  if (f.origin?.kind === "agent" && t.origin_agent_id !== f.origin.id) return false;
  if (f.origin?.kind === "team" && t.origin_team_id !== f.origin.id) return false;
  if (f.origin?.kind === "category" && (t.origin_kind ?? "unknown") !== f.origin.id) return false;
  if (f.status === "running" && TASK_TERMINAL.has(t.status)) return false;
  if (f.status === "done" && !TASK_TERMINAL.has(t.status)) return false;
  return true;
}

/** 状态分组：顺序沿用服务端（running 置顶、新在前），不重排。 */
export function groupTasks(tasks: TaskRecord[]): { running: TaskRecord[]; recent: TaskRecord[] } {
  return {
    running: tasks.filter((t) => !TASK_TERMINAL.has(t.status)),
    recent: tasks.filter((t) => TASK_TERMINAL.has(t.status)),
  };
}

/** 徽标计数：0 → 空串（调用方隐藏）；>99 → 99+（完整值由调用方放 title）。 */
export function facetCountLabel(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "";
  return n > FACET_CAP ? `${FACET_CAP}+` : String(n);
}

export interface OriginLabel {
  /** 主标签文字（同名时已附短 ID）。 */
  name: string;
  /** 团队名（成员/团队任务才有）。 */
  team?: string;
  /** 失效/快照的文字说明（不只靠颜色表达状态）。 */
  note?: string;
  /** 完整可访问名称 + tooltip（长名称可查全文）。 */
  full: string;
}

function idOf(v: string | null | undefined): string {
  return (v ?? "").trim();
}

/** 标签视图 → 文案。`v` 可能缺失（旧 sidecar）：按未知智能体处理。 */
export function originLabel(v: Partial<TaskOriginView> | null | undefined, tr: Tr): OriginLabel {
  const kind = v?.kind ?? "unknown";
  const teamName = idOf(v?.team_name);
  const teamMissing = Boolean(v?.team_missing);
  const team = teamName || (teamMissing ? tr("originTeamMissing") : undefined);
  if (kind === "system") {
    const name = tr("originSystem");
    return { name, full: tr("originFilterBy", { name }) };
  }
  if (kind === "unknown") {
    const name = tr("originUnknown");
    return { name, full: tr("originFilterBy", { name }) };
  }
  if (kind === "team") {
    const name = tr("originTeamUnassigned");
    const full = [name, team].filter(Boolean).join(" · ");
    return { name, team, full: tr("originFilterBy", { name: full }) };
  }
  const base = idOf(v?.agent_name) || idOf(v?.agent_id);
  const name = v?.name_duplicate && v?.short_id ? `${base} · ${v.short_id}` : base;
  const notes: string[] = [];
  if (v?.agent_missing) notes.push(tr("originAgentMissing"));
  else if (v?.agent_archived) notes.push(tr("originArchived"));
  if (v?.name_source === "snapshot" && !v?.agent_missing) notes.push(tr("originSnapshot"));
  const note = notes.join(" · ") || undefined;
  const full = [name, team, note].filter(Boolean).join(" · ");
  return { name, team, note, full: tr("originFilterBy", { name: full || name }) };
}

export function shortIdOf(agentId: string | null | undefined): string {
  return idOf(agentId).slice(0, 6);
}


/** 来源会话 chip 的展示视图 → 文案（任务中心「哪个 session 发起的 · 点击跳转」）。
 *
 * - 会话缺失（找不到 meta）→ `sessionMissing`，不可点（灰显）；
 * - 会话标题为空 → `sessionUnnamed`；
 * - 已归档 → `note = sessionArchived`（仍可点，chip 上带归档图标）；
 * - `full` 是完整可访问名称/tooltip：标题 + 归档说明 + 短 id；
 * - 无来源会话（`v == null`）→ `noSession`，不可点。
 */
export interface SourceSessionLabel {
  title: string;
  note?: string;
  full: string;
  clickable: boolean;
}

export function sourceSessionLabel(v: SourceSessionView | null | undefined, tr: Tr): SourceSessionLabel {
  if (!v) {
    const title = tr("noSession");
    return { title, full: title, clickable: false };
  }
  const shortId = idOf(v.id).slice(0, 6);
  if (!v.available) {
    const title = tr("sessionMissing");
    const full = [title, shortId].filter(Boolean).join(" · ");
    return { title, full, clickable: false };
  }
  const title = idOf(v.title) || tr("sessionUnnamed");
  const note = v.archived ? tr("sessionArchived") : undefined;
  const full = [title, note, shortId].filter(Boolean).join(" · ");
  return { title, note, full, clickable: true };
}
