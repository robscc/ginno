/** 团队空间 v1.3 话题 / 回执 / 模式判定的纯逻辑契约（P08–P09）。 */
import { describe, expect, it } from "vitest";
import type { Team, TeamMemberRow, TeamTopic, TopicDelivery } from "@/lib/types";
import {
  DEFAULT_TOPIC_ID,
  activeTopicOf,
  memberMentionLabel,
  moderatorMissing,
  moderatorOf,
  pausedReasonOf,
  plazaSessionId,
  receiptKind,
  topicAcceptsInput,
} from "./teamTopicHelpers";

const row = (over: Partial<TeamMemberRow>): TeamMemberRow => ({
  instance_id: "ai_1",
  agent_id: "dev",
  display_name: "开发",
  session_id: "s",
  role: "member",
  machine: "local",
  status: "idle",
  status_detail: "",
  last_active: 0,
  elapsed_s: 0,
  unread: false,
  ...over,
});

const topic = (over: Partial<TeamTopic> = {}): TeamTopic => ({
  topic_id: "tp_1",
  title: "话题",
  main_session_id: "s-tp",
  state: "active",
  generation: 1,
  budget: { max_responses: 6, max_hop: 3, used: 0 },
  ...over,
});

function team(over: Partial<Team> = {}): Team {
  return {
    id: "t1",
    name: "群",
    project_slug: "default",
    main_session_id: "s-main",
    members: [],
    ...over,
  } as Team;
}

describe("回执语义（P09-04）", () => {
  it("failed + agent_blocked 归为「等待审批（未投递）」，其余 failed 为未送达", () => {
    expect(receiptKind({ state: "failed", reason: "agent_blocked" } as TopicDelivery)).toBe("blocked");
    expect(receiptKind({ state: "failed", reason: "topic_stopped" } as TopicDelivery)).toBe("failed");
  });
  it("stalled = 待核实（永不自动重发）；queued / stopped / pending 各自独立", () => {
    expect(receiptKind({ state: "stalled" } as TopicDelivery)).toBe("unconfirmed");
    expect(receiptKind({ state: "queued" } as TopicDelivery)).toBe("queued");
    expect(receiptKind({ state: "stopped" } as TopicDelivery)).toBe("stopped");
    expect(receiptKind({ state: "pending" } as TopicDelivery)).toBe("pending");
    expect(receiptKind({ state: "delivered" } as TopicDelivery)).toBe("delivered");
  });
});

describe("激活话题与公共流（P08 话题 / 兼容旧群）", () => {
  const main = topic({ topic_id: DEFAULT_TOPIC_ID, main_session_id: "s-main", implicit: true });
  const tp = topic({ topic_id: "tp_9", main_session_id: "s-9" });

  it("优先持久化选择；被删的话题回落默认话题", () => {
    const t = team({ topics: [main, tp] });
    expect(activeTopicOf(t, "tp_9")?.topic_id).toBe("tp_9");
    expect(activeTopicOf(t, "tp_gone")?.topic_id).toBe(DEFAULT_TOPIC_ID);
    expect(plazaSessionId(t, "tp_9")).toBe("s-9");
    expect(plazaSessionId(t, null)).toBe("s-main");
  });
  it("旧 runtime 没有话题数据 → 团队主会话", () => {
    expect(plazaSessionId(team(), null)).toBe("s-main");
    expect(activeTopicOf(team(), null)).toBeUndefined();
  });
  it("停止 / 暂停禁发，active 放行；暂停原因区分预算与深度", () => {
    expect(topicAcceptsInput(undefined)).toBe(true);
    expect(topicAcceptsInput(topic())).toBe(true);
    expect(topicAcceptsInput(topic({ state: "stopped" }))).toBe(false);
    expect(topicAcceptsInput(topic({ state: "paused" }))).toBe(false);
    expect(pausedReasonOf(topic({ state: "paused", paused_reason: "hop_exhausted" }))).toBe("hop");
    expect(pausedReasonOf(topic({ state: "paused", paused_reason: "budget_exhausted" }))).toBe("budget");
    expect(pausedReasonOf(topic())).toBe("");
  });
});

describe("主持人（P09-02）", () => {
  it("显式主持人 > 负责人指针 > role=leader；主持模式下缺席要提示而不是静默换人", () => {
    const rows = [
      row({ instance_id: "a", role: "member", label: "甲 ·aaaa" }),
      row({ instance_id: "b", role: "leader", label: "乙 ·bbbb" }),
    ];
    expect(moderatorOf(team({ member_rows: rows }))?.instance_id).toBe("b");
    expect(moderatorOf(team({ member_rows: rows, leader_instance_id: "a" }))?.instance_id).toBe("a");
    expect(moderatorOf(team({ member_rows: rows, moderator_instance_id: "a", leader_instance_id: "b" }))?.instance_id).toBe("a");
    // 指向已移出的实例 → 忽略，回落负责人。
    expect(moderatorOf(team({ member_rows: rows, moderator_instance_id: "ai_gone" }))?.instance_id).toBe("b");
    expect(moderatorMissing(team({ mode: "moderator", member_rows: [row({ instance_id: "a", role: "member" })] }))).toBe(true);
    expect(moderatorMissing(team({ mode: "moderator", member_rows: rows }))).toBe(false);
    // 空团队走「先加成员」提示，不算主持人缺席。
    expect(moderatorMissing(team({ mode: "moderator", member_rows: [] }))).toBe(false);
    // 旧群 / 点名 / 自由不做主持人缺席判定。
    expect(moderatorMissing(team({ mode: "mention", member_rows: [row({ instance_id: "a" })] }))).toBe(false);
  });
});

describe("成员候选标签（P08-02）", () => {
  it("昵称唯一只显示昵称；同身份多实例追加短 ID", () => {
    const rows = [
      row({ instance_id: "ai_x1", agent_id: "research", display_name: "研究员", short_id: "x1" }),
      row({ instance_id: "ai_x2", agent_id: "research", display_name: "研究员", short_id: "x2" }),
      row({ instance_id: "ai_y", agent_id: "dev", display_name: "开发", short_id: "y" }),
    ];
    expect(memberMentionLabel(rows[2], rows)).toBe("开发");
    expect(memberMentionLabel(rows[0], rows)).toBe("研究员 ·x1");
    expect(memberMentionLabel(rows[1], rows)).toBe("研究员 ·x2");
  });
});
