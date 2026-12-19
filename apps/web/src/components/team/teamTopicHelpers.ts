/**
 * 团队空间 v1.3 话题 / 回执 / 模式的纯逻辑（docs/agent-product-review P08–P09）。
 *
 * 零 React、零 DOM——TopicBar / TeamModeSelect / TeamShell 只做渲染，判定全部
 * 在这里，vitest 直接断言（照 commandMenu.ts「纯逻辑单测 + packaged UI e2e」
 * 的两层分工）。
 */

import type { Team, TeamMemberRow, TeamTopic, TopicDelivery } from "@/lib/types";

export const DEFAULT_TOPIC_ID = "main";

/** 回执的展示语义。blocked / unconfirmed 是 failed / stalled 的**带原因**子类。 */
export type ReceiptKind =
  | "delivered"
  | "blocked"
  | "unconfirmed"
  | "queued"
  | "stopped"
  | "failed"
  | "pending";

export function receiptKind(d: Pick<TopicDelivery, "state" | "reason">): ReceiptKind {
  switch (d.state) {
    case "delivered":
      return "delivered";
    case "queued":
      return "queued";
    case "stopped":
      return "stopped";
    case "pending":
      return "pending";
    case "failed":
      return d.reason === "agent_blocked" ? "blocked" : "failed";
    default:
      return "unconfirmed";
  }
}

/** 当前激活话题：优先持久化选择；该话题已被删 → 回落默认话题（旧群只有它）。 */
export function activeTopicOf(team: Team | null | undefined, activeTopicId: string | null): TeamTopic | undefined {
  if (!team) return undefined;
  const topics = team.topics ?? [];
  return (
    topics.find((tp) => tp.topic_id === activeTopicId) ??
    topics.find((tp) => tp.topic_id === DEFAULT_TOPIC_ID) ??
    topics[0]
  );
}

/** 公共流会话：激活话题的主会话；没有话题数据（旧 runtime）→ 团队主会话。 */
export function plazaSessionId(team: Team | null | undefined, activeTopicId: string | null): string {
  return activeTopicOf(team, activeTopicId)?.main_session_id || team?.main_session_id || "";
}

/** 讨论是否禁止新投递（停止 = 禁发 + 续开；暂停 = 预算触顶 + 续开）。 */
export function topicAcceptsInput(topic: TeamTopic | undefined): boolean {
  return !topic || topic.state === "active";
}

/** 主持人：moderator_instance_id → 负责人 → role=leader；都没有 = 没有主持人。 */
export function moderatorOf(team: Team | null | undefined): TeamMemberRow | undefined {
  const rows = team?.member_rows ?? [];
  const byId = (id?: string) => rows.find((r) => r.instance_id === id);
  const leader = rows.find((r) => r.role === "leader");
  const explicit = byId(team?.moderator_instance_id);
  if (explicit) return explicit;
  const asLeader = byId(team?.leader_instance_id);
  return asLeader ?? leader;
}

/** 主持模式下主持人缺席（被移除 / 未选且无负责人）。 */
export function moderatorMissing(team: Team | null | undefined): boolean {
  return team?.mode === "moderator" && (team.member_rows?.length ?? 0) > 0 && !moderatorOf(team);
}

export type PausedReason = "budget" | "hop" | "";

export function pausedReasonOf(topic: TeamTopic | undefined): PausedReason {
  if (topic?.state !== "paused") return "";
  if (topic.paused_reason === "hop_exhausted") return "hop";
  return "budget";
}

/** 成员候选标签：昵称唯一只显示昵称；同昵称 / 同身份多实例追加短 ID。 */
export function memberMentionLabel(
  m: Pick<TeamMemberRow, "instance_id" | "display_name" | "agent_id" | "short_id">,
  all: Array<Pick<TeamMemberRow, "instance_id" | "display_name" | "agent_id">>,
): string {
  const name = m.display_name || m.agent_id;
  const dup = all.filter((x) => x.display_name === m.display_name || x.agent_id === m.agent_id);
  if (dup.length <= 1) return name;
  return `${name} ·${m.short_id ?? m.instance_id.slice(-4)}`;
}

// ---- 话题目录授权（P08-03）----
// 非默认话题的成员目录只认 topic.mounts 里**明确写给该实例**的条目：没写就没有。
// 授予 / 撤销都是对 mounts 做全量替换后 PATCH——runtime 侧同步收紧该话题已登记
// 的成员会话（内存 + meta），这里不做任何本地乐观缓存，渲染只读最新团队数据。

export type TopicMount = NonNullable<TeamTopic["mounts"]>[number];

/** 某成员在本话题被授予的目录 id（按 mounts 顺序）。 */
export function grantedFolderIds(topic: TeamTopic | undefined, instanceId: string): string[] {
  return (topic?.mounts ?? [])
    .filter((m) => m.instance_ids.includes(instanceId))
    .map((m) => m.folder);
}

/** 默认话题沿用团队共享目录，不能按话题挂载——面板置灰并说明。 */
export function topicMountsEditable(topic: TeamTopic | undefined): boolean {
  return !!topic && topic.topic_id !== DEFAULT_TOPIC_ID;
}

/** 切换「目录 → 成员」授权，返回新的 mounts 数组（不改入参；空成员条目删除）。 */
export function toggleTopicMount(
  mounts: TopicMount[] | undefined,
  folder: string,
  instanceId: string,
): TopicMount[] {
  const cur = (mounts ?? []).map((m) => ({ folder: m.folder, instance_ids: [...m.instance_ids] }));
  const entry = cur.find((m) => m.folder === folder);
  if (!entry) return [...cur, { folder, instance_ids: [instanceId] }];
  if (entry.instance_ids.includes(instanceId)) {
    const rest = entry.instance_ids.filter((x) => x !== instanceId);
    return rest.length ? cur.map((m) => (m.folder === folder ? { ...m, instance_ids: rest } : m)) : cur.filter((m) => m.folder !== folder);
  }
  entry.instance_ids.push(instanceId);
  return cur;
}
