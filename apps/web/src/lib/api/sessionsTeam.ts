/**
 * AgentTeam API（团队 / 成员 / 话题 / 记忆分层 / 成员多会话）。
 * 自 ./sessions.ts 按域拆出，原文件 `export *` 再导出，调用方零改动。
 */
import { BASE, H, json, jsonStrict } from "./core";

// ---- AgentTeam (agent-team-design.md §5.1 / §6 P1) ----
// 状态一律由 runtime 的 teams.status 计算（§5.9 唯一权威来源），前端不自己判态。

export async function listTeams(project_slug?: string, client = "main") {
  const q = new URLSearchParams({ client });
  if (project_slug) q.set("project_slug", project_slug);
  return json<{ ok: boolean; teams: import("../types").Team[] }>(
    `${BASE}/teams?${q.toString()}`,
  );
}

export async function getTeam(teamId: string, client = "main") {
  return json<{ ok: boolean; team?: import("../types").Team; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}?client=${encodeURIComponent(client)}`,
  );
}

/** 团队成本聚合（backlog P2-5）。独立端点、低频拉取——不塞进状态刷新热路径。 */
export async function getTeamUsage(teamId: string, days = 30) {
  return json<{
    ok: boolean;
    days?: number;
    members?: Array<{
      instance_id: string;
      display_name: string;
      agent_id: string;
      input_tokens: number;
      output_tokens: number;
      total_tokens: number;
      calls: number;
    }>;
    total?: {
      input_tokens: number;
      output_tokens: number;
      total_tokens: number;
      calls: number;
    };
    error?: string;
  }>(`${BASE}/teams/${encodeURIComponent(teamId)}/usage?days=${days}`);
}

export async function createTeam(req: {
  name: string;
  project_slug?: string;
  agent_id?: string;
  workspace?: string;
  context_folders?: string[];
  primary_folder?: string | null;
}) {
  return json<{ ok: boolean; team?: import("../types").Team; error?: string }>(
    `${BASE}/teams`,
    { method: "POST", headers: H, body: JSON.stringify(req) },
  );
}

export async function patchTeam(teamId: string, patch: Record<string, unknown>) {
  return json<{ ok: boolean; team?: import("../types").Team; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function deleteTeam(teamId: string, force = false) {
  // 防呆：runtime 拒绝删除有活 turn 的团队（点名成员）；force 才放行。
  return json<{ ok: boolean; error?: string; live?: string[] }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}${force ? "?force=1" : ""}`,
    { method: "DELETE" },
  );
}

export async function addTeamMember(
  teamId: string,
  req: { agent_id: string; display_name?: string; role?: "leader" | "member" },
) {
  return json<{
    ok: boolean;
    member?: { instance_id: string; session_id: string };
    team?: import("../types").Team;
    error?: string;
  }>(`${BASE}/teams/${encodeURIComponent(teamId)}/members`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(req),
  });
}

export async function patchTeamMember(
  teamId: string,
  instanceId: string,
  patch: { display_name?: string; role?: "leader" | "member" },
) {
  return json<{ ok: boolean; member?: unknown; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function removeTeamMember(teamId: string, instanceId: string) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}`,
    { method: "DELETE" },
  );
}

/** 用户打开了成员工作台 → done 转 idle（§3.3 seen 语义，每客户端独立记）。 */
export async function markTeamMemberSeen(
  teamId: string,
  instanceId: string,
  client = "main",
) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/seen?client=${encodeURIComponent(client)}`,
    { method: "POST" },
  );
}

/** @投递（§5.2）。返回三态回执；stalled 时不要自动重发（§5.3.3）。 */
export async function deliverToMember(
  teamId: string,
  req: {
    instance_id?: string; agent_id?: string; text: string; wait?: boolean;
    /** v1.3：话题（缺省 main）与幂等键（同键同载荷返回原回执）。 */
    topic_id?: string; action_key?: string;
  },
  client = "main",
) {
  return json<import("../types").DeliverReceipt>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/deliver?client=${encodeURIComponent(client)}`,
    { method: "POST", headers: H, body: JSON.stringify(req) },
  );
}

// ---- AgentTeam 团队空间 v1.3（P08–P09：话题 / 模式 / 停止 / 回执台账）----

export async function patchTeamMemberLimits(
  teamId: string, instanceId: string,
  patch: { duty?: string; restrict_tools?: string[]; deny_tools?: string[] },
) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function listTeamTopics(teamId: string) {
  return json<{ ok: boolean; topics?: import("../types").TeamTopic[]; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics`,
  );
}

export async function createTeamTopic(teamId: string, title: string) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; code?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics`,
    { method: "POST", headers: H, body: JSON.stringify({ title }) },
  );
}

/** PATCH 话题：改标题 / 全量替换挂载（``mounts``，每条必须明确写给本团队在编实例）。 */
export async function patchTeamTopic(
  teamId: string,
  topicId: string,
  patch: { title?: string; mounts?: Array<{ folder: string; instance_ids: string[] }> },
) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function deleteTeamTopic(teamId: string, topicId: string) {
  return json<{ ok: boolean; code?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}`,
    { method: "DELETE" },
  );
}

/** 停止讨论：待派发撤销、在途请求取消、迟到结果只落记录。幂等。 */
export async function stopTeamTopic(teamId: string, topicId: string) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}/stop`,
    { method: "POST" },
  );
}

/** 续开：新一代 + 重置预算；不重放旧动作。 */
export async function resumeTeamTopic(teamId: string, topicId: string) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}/resume`,
    { method: "POST" },
  );
}

/** 用户显式重试一条 failed 投递：新动作键 + retry_of 关联旧记录；非 failed 拒绝。 */
export async function retryTeamDelivery(teamId: string, deliveryId: string, requestId: string) {
  return json<{
    ok: boolean; receipt?: string; reason?: string; replay?: boolean;
    delivery_id?: string; retry_of?: string; error?: string;
  }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/deliveries/${encodeURIComponent(deliveryId)}/retry`,
    { method: "POST", headers: H, body: JSON.stringify({ request_id: requestId }) },
  );
}

export async function fetchTopicDeliveries(teamId: string, topicId: string) {
  return json<{ ok: boolean; deliveries?: import("../types").TopicDelivery[]; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}/deliveries`,
  );
}

// ---- AgentTeam 记忆分层（agent-team-design §5.4）----

/** 团队共享记忆 TEAM.md（注入团队全部成员 + 主会话的 turn）。 */
export async function getTeamMd(teamId: string) {
  return json<{ ok: boolean; text?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/team-md`,
  );
}

export async function putTeamMd(teamId: string, text: string) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/team-md`,
    { method: "PUT", headers: H, body: JSON.stringify({ text }) },
  );
}

/** 实例记忆 notes.md（仅注入该成员实例的 turn）。 */
export async function getMemberNotes(teamId: string, instanceId: string) {
  return json<{ ok: boolean; text?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/notes`,
  );
}

export async function putMemberNotes(teamId: string, instanceId: string, text: string) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/notes`,
    { method: "PUT", headers: H, body: JSON.stringify({ text }) },
  );
}

// ---- AgentTeam P2（2026-10-13 产品重构）：成员多会话 ----
/** 给成员开新会话（新上下文），建完即设为活跃。 */
export async function addTeamMemberSession(teamId: string, instanceId: string) {
  return json<{ ok: boolean; error?: string; session_id?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/sessions`,
    { method: "POST" },
  );
}

/** 删成员的一条会话；最后一条被删时成员一并移除（runtime 语义）。 */
export async function deleteTeamMemberSession(
  teamId: string,
  instanceId: string,
  sessionId: string,
) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/sessions/${encodeURIComponent(sessionId)}`,
    { method: "DELETE" },
  );
}
