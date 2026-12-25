import type { AgentSkillItem, AgentSkillsView, SkillPolicy, SkillRef, StaleRef } from "@/lib/api/agentSkills";

const policyReasons = new Set(["agent_deny", "agent_none", "not_selected", "missing", "version", "ambiguous", "shadowed"]);
const key = (r: SkillRef) => JSON.stringify([r.scope, r.source_id || "", r.name]);

/** 对齐 skills/policy.py。先用完整目录解析来源，再由面板筛选，避免搜索改变同名胜出项。 */
export function previewSkills(view: AgentSkillsView, policy: SkillPolicy) {
  const catalog = new Map(view.items.map(item => [key(item), item]));
  // inherit 按目录顺序后者覆盖前者，selected 可以显式改选被覆盖的来源。
  const winners = new Map<string, AgentSkillItem>();
  const hidden = new Map<string, string>();
  const stale: StaleRef[] = [];
  const denied = new Set(policy.deny);
  if (policy.mode === "inherit") {
    for (const item of view.items) winners.set(item.name, item);
  } else if (policy.mode === "selected") {
    for (const ref of policy.refs) {
      const item = catalog.get(key(ref));
      if (!item || (ref.version && item.version && ref.version !== item.version)) {
        const saved = view.stale_refs.find(s => key(s) === key(ref) && s.version === ref.version);
        stale.push(saved ?? (item ? { ...ref, current: item.version } : ref));
        hidden.set(ref.name, item ? "version" : "missing");
      } else if (winners.has(ref.name)) {
        hidden.set(ref.name, "ambiguous");
      } else {
        winners.set(ref.name, item);
      }
    }
  }
  for (const item of view.items) {
    const { name } = item;
    if (item.status === "exempt") winners.set(name, item);
    if (denied.has(name)) hidden.set(name, "agent_deny");
    if (!winners.has(name) && !hidden.has(name)) {
      hidden.set(name, policy.mode === "none" ? "agent_none" : "not_selected");
    }
  }
  // 平台、会话等限制不能通过本地勾选解除。
  for (const [name, reason] of Object.entries(view.loaded.hidden)) {
    if (!policyReasons.has(reason)) hidden.set(name, reason);
  }
  for (const item of view.items) {
    if (item.reason && !policyReasons.has(item.reason)) hidden.set(item.name, item.reason);
  }
  for (const [name, item] of winners) {
    if (item.status === "exempt") hidden.delete(name);
    else if (hidden.has(name)) winners.delete(name);
  }
  const items = view.items.map((item): AgentSkillItem => {
    const reason = hidden.get(item.name);
    if (reason) return { ...item, status: "hidden", reason };
    if (winners.get(item.name) !== item) return { ...item, status: "shadowed", reason: "shadowed" };
    return { ...item, status: item.status === "exempt" ? "exempt" : "visible", reason: null };
  });
  return { items, stale, visibleCount: winners.size, hiddenCount: hidden.size };
}
