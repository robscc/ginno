/**
 * 智能体目录的纯逻辑（agent-product-review v1.3 P04 / P14）。
 *
 * 组件只负责渲染；排序、默认人回退、复制选项到请求体、子智能体草稿 ↔ 覆盖表、
 * 保存载荷的「未加载不清空」规则都在这里，便于 vitest 做确定性断言。
 */
import type { AgentConfig } from "../types";
import type { SubagentModelRow } from "../api/models";

export const AGENT_ID_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
/** 与 agents/registry.py 的保留字一致（子类型目录 / 墓碑目录 / 草稿目录）。 */
export const RESERVED_AGENT_IDS = new Set(["subagents", "tombstones", "drafts"]);

export function agentIdError(id: string): string | null {
  const v = id.trim();
  if (!v) return "empty";
  if (RESERVED_AGENT_IDS.has(v)) return "reserved";
  if (!AGENT_ID_RE.test(v)) return "invalid";
  return null;
}

/** 默认人：显式 is_default 优先；缺失（老 sidecar）回退列表首位。 */
export function pickDefaultAgent(agents: AgentConfig[]): AgentConfig | null {
  return agents.find((a) => a.is_default) ?? agents[0] ?? null;
}

/** 目录搜索：名称 / id / 职责，大小写不敏感；空串返回全部。 */
export function filterAgents(agents: AgentConfig[], query: string): AgentConfig[] {
  const q = query.trim().toLowerCase();
  if (!q) return agents;
  return agents.filter((a) =>
    [a.name, a.id, a.description ?? ""].some((s) => s.toLowerCase().includes(q)),
  );
}

/** 键盘排序：把 from 移到 to（目标索引）；越界 / 相同返回原序。 */
export function moveAgent(order: string[], from: number, to: number): string[] {
  if (from === to || from < 0 || to < 0 || from >= order.length || to >= order.length) return order;
  const next = [...order];
  const [id] = next.splice(from, 1);
  next.splice(to, 0, id);
  return next;
}

/** 拖拽落点：把 src 放到 dst 的位置（dst=null 取消）。 */
export function dropAgent(order: string[], src: string, dst: string | null): string[] {
  if (!dst || src === dst) return order;
  return moveAgent(order, order.indexOf(src), order.indexOf(dst));
}

export interface CloneRequest {
  new_id?: string;
  name?: string;
  copy_tools: boolean;
  copy_connectors: boolean;
  copy_subagent_models: boolean;
}
/** 复制请求体：默认全不勾选（P04-03 / P14-08）；空 id / 空名不传（服务端生成）。 */
export function cloneRequestBody(
  src: AgentConfig,
  opts: { tools: boolean; connectors: boolean; subagentModels: boolean },
  newId: string,
  name: string,
): CloneRequest {
  return {
    ...(newId.trim() ? { new_id: newId.trim() } : {}),
    ...(name.trim() ? { name: name.trim() } : { name: `${src.name} (copy)` }),
    copy_tools: opts.tools,
    copy_connectors: opts.connectors,
    copy_subagent_models: opts.subagentModels,
  };
}

/** 草稿值编码："",或 JSON [provider, model]（model "" = 供应商默认）。 */
export type SubDraft = Record<string, string>;

export function encodeSubBinding(b: { provider: string; model: string } | null | undefined): string {
  return b ? JSON.stringify([b.provider, b.model]) : "";
}
export function decodeSubBinding(v: string): { provider: string; model: string } | null {
  if (!v) return null;
  try {
    const [p, m] = JSON.parse(v) as [unknown, unknown];
    if (typeof p === "string" && typeof m === "string" && p) return { provider: p, model: m };
  } catch {
    /* 不可解码 → 继承 */
  }
  return null;
}
/** 草稿 → 覆盖表；缺省条目（未编辑）回落已保存值，"" = 移除（恢复继承）。 */
export function subDraftToMap(
  saved: Record<string, { provider: string; model: string }> | undefined,
  types: string[],
  draft: SubDraft,
): Record<string, { provider: string; model: string }> {
  const out: Record<string, { provider: string; model: string }> = {};
  for (const ty of types) {
    const v = draft[ty];
    const b = v === undefined ? saved?.[ty] : decodeSubBinding(v);
    if (b) out[ty] = b;
  }
  return out;
}
export function savedToSubDraft(
  saved: Record<string, { provider: string; model: string }> | undefined,
  types: string[],
): SubDraft {
  const d: SubDraft = {};
  for (const ty of types) d[ty] = encodeSubBinding(saved?.[ty]);
  return d;
}
/** 覆盖行数（概览「已覆盖 N 项」）。 */
export function countOverrides(a: AgentConfig | null | undefined): number {
  return Object.keys(a?.subagent_models ?? {}).length;
}

export interface IdentityDraft {
  name: string;
  description: string;
  icon: string;
  color: string;
  system_prompt: string;
  provider: string;
  model: string;
  thinking_effort: string;
}
export function identityDraftOf(a: AgentConfig): IdentityDraft {
  return {
    name: a.name,
    description: a.description ?? "",
    icon: a.icon,
    color: a.color,
    system_prompt: a.system_prompt,
    // Seeded custom follows the global provider until explicitly chosen.
    provider: a.provider === "custom" && !a.provider_explicit ? "" : a.provider,
    model: a.model,
    thinking_effort: a.thinking_effort ?? "",
  };
}

export interface SaveInput {
  agent: AgentConfig;
  identity: IdentityDraft;
  tools: string[];
  connectorsDeny: string[];
  /** 子类型表：null = 加载失败 / 未加载 → 省略字段，绝不用空表覆盖（P14-04）。 */
  subTypes: string[] | null;
  subDraft: SubDraft;
}
/**
 * 保存载荷：身份 + 工具 + 连接器 + 子智能体覆盖（整表替换），带 expected_revision。
 * subTypes 为 null 时省略 subagent_models，服务端保留原值。
 */
export function buildSavePayload(inp: SaveInput): Record<string, unknown> {
  const d = inp.identity;
  const base: Record<string, unknown> = {
    name: d.name.trim() || inp.agent.id,
    description: d.description,
    icon: d.icon,
    color: d.color,
    system_prompt: d.system_prompt,
    // Sending provider marks it explicit even when only editing the icon.
    ...(d.provider === identityDraftOf(inp.agent).provider ? {} : { provider: d.provider }),
    model: d.model,
    thinking_effort: d.thinking_effort,
    tools_allow: inp.tools,
    connectors_deny: inp.connectorsDeny,
    expected_revision: inp.agent.revision ?? 0,
  };
  if (inp.subTypes !== null) {
    base.subagent_models = subDraftToMap(inp.agent.subagent_models, inp.subTypes, inp.subDraft);
  }
  return base;
}

/** 表单是否有未保存改动（切人 / 离开前的「保存、放弃、取消」提示）。 */
export function identityDirty(a: AgentConfig, d: IdentityDraft): boolean {
  return (Object.keys(d) as (keyof IdentityDraft)[]).some((k) => d[k] !== identityDraftOf(a)[k]);
}

/** 版本冲突的差异（P04-06）：[{field, mine, theirs}]，只列不同字段。 */
export function revisionDiff(
  mine: Record<string, unknown>,
  theirs: AgentConfig,
): { field: string; mine: unknown; theirs: unknown }[] {
  const out: { field: string; mine: unknown; theirs: unknown }[] = [];
  for (const [k, v] of Object.entries(mine)) {
    if (k === "expected_revision") continue;
    const cur = (theirs as unknown as Record<string, unknown>)[k];
    if (JSON.stringify(v ?? "") !== JSON.stringify(cur ?? "")) out.push({ field: k, mine: v, theirs: cur });
  }
  return out;
}

/** 预览行的来源文案键：覆盖 / 类型默认 / 跟随父会话；绑定失效时附原因。 */
export function effectiveLabel(
  row: SubagentModelRow,
): { key: "override" | "type" | "parent"; model: string; provider: string; invalid: string } {
  return { key: row.effective.source, model: row.effective.model, provider: row.effective.provider, invalid: row.invalid_reason };
}

/** 归档阻塞项按类型分组（对话框分项显示）。 */
export function groupBlocks(blocks: { kind: string; id: string; name: string }[]): Record<string, { id: string; name: string }[]> {
  const out: Record<string, { id: string; name: string }[]> = {};
  for (const b of blocks) (out[b.kind] ??= []).push({ id: b.id, name: b.name });
  return out;
}

/** P04-04：描述生成的草稿 → 创建请求体的权限。授权只来自用户勾选：只读基线恒在，
 *  建议项（含写权限）未勾选一律不进 tools_allow；去重且保持顺序。 */
export function draftPermissions(
  draft: { tools_allow: string[]; suggested_tools: { tool: string; write: boolean }[] },
  granted: Record<string, boolean>,
): string[] {
  const out = [...(draft.tools_allow ?? [])];
  for (const s of draft.suggested_tools ?? []) if (granted[s.tool]) out.push(s.tool);
  return Array.from(new Set(out));
}
