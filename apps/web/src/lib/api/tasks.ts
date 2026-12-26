/**
 * Background tasks (docs/background-tasks-design.md §6.2/§7 REST).
 *
 * 任务中心页与聊天内 TaskCard 都以轮询消费（1–2s while running）；WS 是
 * per-session 的，任务天然跨 session，轮询是既定契约。
 */

import { BASE, H, json } from "./core";

export interface TaskRecord {
  id: string;
  command: string;
  title: string;
  cwd: string;
  source?: "mcp";
  cancel_requested?: boolean;
  progress?: string;
  status: "running" | "finished" | "stopped" | "timeout" | "failed_to_start" | "interrupted";
  exit_code: number | null;
  pid: number | null;
  origin_session: string | null;
  notify: boolean;
  mode: string;
  healthy_pattern?: string;
  timeout_s: number | null;
  detached: boolean;
  created_at: number;
  started_at: number | null;
  ended_at: number | null;
  log_bytes?: number;
  truncated?: boolean;
  watch_muted?: boolean;
  dur?: string;
  interrupted_note?: string;
  exit_note?: string;
  /** 发起身份（P13 §8.2）：创建点从可信 origin_session 固化的原始字段。
   * `origin_kind` 缺席 = 旧记录尚未补全（服务端 list 时会批量补）。 */
  origin_kind?: "agent" | "member" | "team" | "system" | "unknown";
  origin_agent_id?: string | null;
  origin_agent_name_snapshot?: string | null;
  origin_team_id?: string | null;
  origin_team_name_snapshot?: string | null;
  origin_member_id?: string | null;
  /** 服务端按 ID 解析后的标签视图（仅筛选/分页形状与单任务详情携带）。 */
  origin?: TaskOriginView;
  /** 来源会话展示视图（仅筛选/分页形状与单任务详情携带；裸数组/历史形状不带）。
   * 任务中心展示「这条任务是哪个会话发起的」并点击跳转；会话已删 → available=false。 */
  source_session?: SourceSessionView | null;
}

/** 来源会话最小视图：id + 标题 + 可用/归档标记（不含路径/日志）。 */
export interface SourceSessionView {
  id: string;
  title: string;
  available: boolean;
  archived: boolean;
}

/** 标签视图：只含角色/团队名称与状态标记，不含路径、日志或源会话标题。 */
export interface TaskOriginView {
  kind: "agent" | "member" | "team" | "system" | "unknown";
  agent_id: string | null;
  /** 最新可见名称；失效时为发起时的名称快照。 */
  agent_name: string | null;
  name_source: "live" | "snapshot" | "id" | "none";
  agent_missing: boolean;
  agent_archived: boolean;
  short_id: string | null;
  /** 角色目录里有同名 → 显示时附短 ID。 */
  name_duplicate: boolean;
  member_id: string | null;
  team_id: string | null;
  team_name: string | null;
  team_missing: boolean;
}

/** 筛选条用的发起身份分组计数（恒为全局口径，不受筛选影响）。 */
export interface TaskOriginFacet extends TaskOriginView {
  filter: "agent" | "team" | "kind";
  filter_id: string;
  running: number;
  total: number;
}

export interface TaskListQuery {
  agentId?: string | null;
  teamId?: string | null;
  status?: "running" | "done" | null;
  /** 按来源类别筛（系统/未知等无稳定身份的任务）。 */
  kind?: TaskOriginView["kind"] | null;
  offset?: number;
  limit?: number;
}

export interface TaskPage {
  ok: true;
  tasks: TaskRecord[];
  /** 筛选后的总数（分页前）。 */
  total: number;
  /** 不受筛选影响的总任务数（与 running_total 同为全局口径）。 */
  all_total: number;
  offset: number;
  limit: number;
  /** 全局运行数——与侧栏徽标同口径，不随筛选变化。 */
  running_total: number;
  origins: TaskOriginFacet[];
}

export const TASK_TERMINAL: ReadonlySet<string> = new Set([
  "finished",
  "stopped",
  "timeout",
  "failed_to_start",
  "interrupted",
]);

export function listTasks() {
  return json<TaskRecord[]>(`${BASE}/tasks`);
}

/** 任务中心的分页/筛选列表：服务端先筛选再分页。无筛选、首页时与
 * `listTasks()` 返回同一批任务（多出 `origin` 标签视图与全局计数）。 */
export function listTasksPage(q: TaskListQuery = {}) {
  const params = new URLSearchParams();
  if (q.agentId) params.set("agent_id", q.agentId);
  if (q.teamId) params.set("team_id", q.teamId);
  if (q.status) params.set("status", q.status);
  if (q.kind) params.set("kind", q.kind);
  if (q.offset !== undefined) params.set("offset", String(q.offset));
  if (q.limit !== undefined) params.set("limit", String(q.limit));
  const qs = params.toString();
  return json<TaskPage>(`${BASE}/tasks${qs ? `?${qs}` : ""}`);
}

export function getTask(taskId: string) {
  return json<TaskRecord>(`${BASE}/tasks/${taskId}`);
}

export function taskLogs(taskId: string, opts: { tail?: number; offset?: number } = {}) {
  const q = new URLSearchParams();
  if (opts.tail !== undefined) q.set("tail", String(opts.tail));
  if (opts.offset !== undefined) q.set("offset", String(opts.offset));
  return json<{ status: string; lines: string[]; total: number }>(
    `${BASE}/tasks/${taskId}/logs?${q.toString()}`,
  );
}

export function stopTask(taskId: string) {
  return json<{ ok: boolean; task: TaskRecord }>(`${BASE}/tasks/${taskId}/stop`, {
    method: "POST",
    headers: H,
  });
}

export function removeTask(taskId: string) {
  return json<{ ok: boolean }>(`${BASE}/tasks/${taskId}`, { method: "DELETE", headers: H });
}


function shellHandoffUrl(sessionId: string, callId: string) {
  return `${BASE}/tasks/shell-handoff/${encodeURIComponent(sessionId)}/${encodeURIComponent(callId)}`;
}

export type ShellHandoffState = {
  available: boolean;
  turn_id: string | null;
  task_id?: string | null;
  /** Set while a supervised build/test command runs but is not registered yet. */
  command?: string | null;
  cwd?: string | null;
};

export function getShellHandoff(sessionId: string, callId: string) {
  return json<ShellHandoffState>(shellHandoffUrl(sessionId, callId));
}

export function transferShellHandoff(sessionId: string, callId: string, turnId: string) {
  return json<{ ok?: boolean; task_id?: string }>(`${shellHandoffUrl(sessionId, callId)}?turn_id=${encodeURIComponent(turnId)}`, {
    method: "POST", headers: H,
  });
}

/** Registers `command` for the running call's directory after the user confirmed it. */
export function authorizeShellHandoff(sessionId: string, callId: string, turnId: string, command: string) {
  return json<{ ok: boolean }>(`${shellHandoffUrl(sessionId, callId)}/authorize?turn_id=${encodeURIComponent(turnId)}`, {
    method: "POST", headers: H, body: JSON.stringify({ command }),
  });
}
