/**
 * Agent skills API client —— agent-product-review v1.3 §5（P05 独立技能）。
 *
 * 设置页「智能体 → 技能」面板的唯一数据源：视图里的可用集合与运行时入口
 * （索引、use_skill、斜杠、sticky）读的是服务端同一份 resolve_effective_policy。
 * Split out of lib/runtime.ts, which re-exports every name unchanged.
 */
import { BASE, H, json, jsonStrict } from "./core";

export type SkillPolicyMode = "inherit" | "selected" | "none";

export interface SkillRef {
  scope: "builtin" | "global" | "project" | "session" | "agent";
  source_id: string;
  name: string;
  version?: string;
}

export interface SkillPolicy {
  mode: SkillPolicyMode;
  refs: SkillRef[];
  deny: string[];
}

/** 失效绑定：来源缺失（elsewhere 列出其它来源的同名项）或版本不符（current）。 */
export interface StaleRef extends SkillRef {
  elsewhere?: string;
  current?: string;
}

export type SkillItemStatus = "visible" | "exempt" | "hidden" | "shadowed";

export interface AgentSkillItem {
  name: string;
  description: string;
  trigger: string;
  tools: string[];
  sticky: boolean;
  scope: SkillRef["scope"];
  source_id: string;
  version: string;
  digest: string;
  builtin: boolean;
  status: SkillItemStatus;
  /** 灰色原因码（仅 status=hidden/shadowed 时有值）。 */
  reason: string | null;
  selected: boolean;
  user_invocable: boolean;
  model_invocable: boolean;
  /** 依赖缺口：技能声明、但角色工具白名单落不到的 tools: 模式。 */
  gaps: string[];
}

export interface ExclusiveSkillRow {
  integrity?: import("../types").SkillIntegrity;
  name: string;
  description: string;
  version: string;
  digest: string;
  path: string;
  body: string;
  raw: string;
  file_revision: string;
}

export interface AgentSkillsView {
  agent: { id: string; name: string; tools_allow: string[]; revision: number };
  policy: SkillPolicy;
  items: AgentSkillItem[];
  stale_refs: StaleRef[];
  exclusive: ExclusiveSkillRow[];
  exclusive_dir: string;
  loaded: {
    visible: string[];
    optional: string[];
    exempt: string[];
    hidden: Record<string, string>;
  };
}

export interface PublishPreview {
  source: SkillRef & { description: string; digest: string; origin: "exclusive" };
  target: SkillRef & { path: string; copy: string };
  tree: { files: string[]; file_count: number; bytes: number; digest: string };
  sensitive: { file: string; line: number; kind: string }[];
  conflict: { tree_digest?: string; name: string; description: string; digest: string; path: string } | null;
  affected_agents: { id: string; name: string }[];
}

export type ApiResult = { ok: true } | { ok: false; error: string; code?: string };

export async function getAgentSkills(agentId: string, projectSlug?: string) {
  const url = new URL(`${BASE}/agents/${encodeURIComponent(agentId)}/skills`);
  if (projectSlug) url.searchParams.set("project_slug", projectSlug);
  return jsonStrict<AgentSkillsView>(url);
}

/** 保存策略（整字段替换 skill_policy，角色其余字段不动）。失败走 {ok:false,error}。 */
export async function putAgentSkillsPolicy(
  agentId: string,
  policy: SkillPolicy,
  expectedRevision?: number,
): Promise<(ApiResult & { policy?: SkillPolicy; view?: AgentSkillsView })> {
  return json(`${BASE}/agents/${encodeURIComponent(agentId)}/skills`, {
    method: "PUT",
    headers: H,
    body: JSON.stringify({ policy, expected_revision: expectedRevision }),
  });
}

export async function createAgentSkill(
  agentId: string,
  data: { name: string; body: string; expected_revision?: string },
): Promise<ApiResult & { skill?: ExclusiveSkillRow & { body: string } }> {
  return json(`${BASE}/agents/${encodeURIComponent(agentId)}/skills/exclusive`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(data),
  });
}

export async function deleteAgentSkill(agentId: string, name: string, expectedRevision?: string): Promise<ApiResult> {
  const query = expectedRevision === undefined ? "" : `?expected_revision=${encodeURIComponent(expectedRevision)}`;
  return json(`${BASE}/agents/${encodeURIComponent(agentId)}/skills/exclusive/${encodeURIComponent(name)}${query}`, {
    method: "DELETE",
  });
}

export async function previewAgentSkillPublish(
  agentId: string,
  name: string,
): Promise<ApiResult & { preview?: PublishPreview }> {
  return json(
    `${BASE}/agents/${encodeURIComponent(agentId)}/skills/exclusive/${encodeURIComponent(name)}/publish/preview`,
    { method: "POST", headers: H },
  );
}

export async function publishAgentSkill(
  agentId: string,
  name: string,
  data: { confirm: boolean; overwrite: boolean; expected_revision?: string; expected_tree?: string; expected_target?: string },
): Promise<(ApiResult & { path?: string; backup?: string | null }) | { ok: false; error: "conflict"; conflict: unknown }> {
  return json(
    `${BASE}/agents/${encodeURIComponent(agentId)}/skills/exclusive/${encodeURIComponent(name)}/publish`,
    { method: "POST", headers: H, body: JSON.stringify(data) },
  );
}


/**
 * 「仅选中」模式下某来源条目是否在**本地草稿**里被绑定。面板勾选态必须用它，
 * 不能用服务端视图里的 `item.selected`（按已保存策略算的，保存前不会变）。
 * 绑定按 {scope, source_id, name} 精确比对；同名其它来源不算。
 */
export function refBound(policy: SkillPolicy, item: { name: string; scope: SkillRef["scope"]; source_id: string }): boolean {
  return policy.refs.some(
    (r) => r.name === item.name && r.scope === item.scope && (r.source_id || "") === (item.source_id || ""),
  );
}
