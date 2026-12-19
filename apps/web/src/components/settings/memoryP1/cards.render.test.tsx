/**
 * 记忆 P1 面板各卡片渲染（node 环境，react-dom/server）：契约 §7 的选择器、data-* 属性、
 * 中英双语、阻断行不可选、提案按钮矩阵在 DOM 上的投影。交互（请求 / 焦点 / 竞态）由
 * packaged UI e2e（tests/e2e/test_packaged_ui_memory_p1_panel.py）覆盖。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { ChangeRecord, FactStatus, HistorySession, MemoryP1Config, Proposal, SourceRef } from "@/lib/api/memoryP1";
import { ChangesCard } from "./ChangesCard";
import { ConfigCard } from "./ConfigCard";
import { EntryP1Meta } from "./EntryP1Meta";
import { HistoryCard } from "./HistoryCard";
import { ProposalsCard } from "./ProposalsCard";
import { StatusCard } from "./StatusCard";

vi.mock("next-intl", () => ({ useLocale: () => "zh-CN" }));

const src = (i: number): SourceRef => ({ session_id: "s1", turn_id: `u${i}`, message_id: `m${i}`, role: i % 2 ? "assistant" : "user", excerpt: `原文${i}` });

const status: FactStatus = {
  ok: true, agent_id: "dev", revision: 7,
  counts: { effective: 3, by_kind: { fact: 1, preference: 1, constraint: 1, decision: 0, correction: 0 }, superseded: 1, conflict: 2, archived: 4, pending_proposals: 5, pool_entries: 6 },
  reasons: [{ reason: "budget", count: 2 }, { reason: "superseded", count: 1 }],
  last_distilled_at: 1_700_000_000, last_distill_trigger: "idle",
  idle: { enabled: true, minutes: 30, due: false, last_activity_at: 1_700_000_000, due_at: 1_700_001_800, blocked: "not_due" },
  hindsight: { auto_write: false, state: "connected", bank: "proj" },
  policy: { capture_mode: "review", blocker: "write_target_review", reason: "写入去向是先审", policy: { capture: "auto-save", write_target: "review", hindsight_write: false }, global_capture: true, auto_distill_pool: true, pool_threshold: 30 },
  contract: { version: 1, fact_kinds: [], fact_states: [], proposal_kinds: [], proposal_actions: [], triggers: [], ineffective_reasons: [], change_actions: [],
    limits: { max_sources_per_entry: 4, max_history_sessions_per_run: 20, max_history_turns_per_session: 50, min_auto_samples: 3 } },
};

const proposal = (id: string, kind: Proposal["kind"], over: Partial<Proposal> = {}): Proposal => ({
  id, agent_id: "dev", kind, fact_kind: "constraint", text: "偏好清单", status: "pending", trigger: "history", confidence: 0.87,
  sources: [src(1), src(2)], related_entry_ids: kind === "new" ? [] : ["e_old"], base_revision: 6, created_at: 0, resolved_at: null, run_id: "r1", ...over,
});

const render = (node: React.ReactElement) => renderToStaticMarkup(node);

describe("StatusCard", () => {
  const html = render(<StatusCard status={status} lang="zh" now={1_700_000_000} />);
  it("仅显式记住与自动采集先审分别显示", () => {
    const explicit: FactStatus = { ...status, policy: { ...status.policy, blocker: "",
      policy: { ...status.policy.policy, capture: "review" } } };
    expect(render(<StatusCard status={explicit} lang="zh" now={0} />)).toContain("仅显式记住");
    const en = render(<StatusCard status={explicit} lang="en" now={0} />);
    expect(en).toContain("Explicit requests only");
    expect(en).not.toContain(status.policy.reason);
  });
  it("实际采集模式 + 阻断原因（含 data-mode / data-blocker）与服务端解释", () => {
    expect(html).toContain('data-testid="mem-capture-mode" data-mode="review"');
    expect(html).toContain('data-testid="mem-capture-blocker" data-blocker="write_target_review"');
    expect(html).toContain("写入去向是「先审」");
    expect(html).toContain('data-testid="mem-capture-reason"');
  });
  it("计数 data-* 与文本；不生效原因每行 data-reason，0 的不列", () => {
    expect(html).toMatch(/data-testid="mem-fact-counts"[^>]*data-effective="3"[^>]*data-pending="5"[^>]*data-conflict="2"[^>]*data-archived="4"/);
    expect(html).toContain('data-reason="budget" data-count="2"');
    expect(html).toContain('data-reason="superseded" data-count="1"');
    expect(html).not.toContain('data-reason="conflict"');
  });
  it("上次提炼 data-trigger；空闲状态带 blocked 与剩余时间；Hindsight 不自动双写", () => {
    expect(html).toContain('data-testid="mem-last-distill" data-trigger="idle"');
    expect(html).toMatch(/data-testid="mem-p1-idle-state" data-blocked="not_due" data-due="false"/);
    expect(html).toContain("约 30 分钟后到点");
    expect(html).toContain("不会自动写入 Hindsight");
  });
  it("无阻断 → 不渲染 blocker 行；从未提炼 → 「尚未提炼」", () => {
    const h = render(<StatusCard status={{ ...status, policy: { ...status.policy, blocker: "", capture_mode: "auto-save" }, last_distilled_at: null, last_distill_trigger: null, reasons: [] }} lang="zh" now={0} />);
    expect(h).not.toContain("mem-capture-blocker");
    expect(h).toContain("尚未提炼");
    expect(h).toContain('data-mode="auto-save"');
    expect(h).toContain('data-testid="mem-ineffective-none"');
  });
  it("英文文案", () => {
    const h = render(<StatusCard status={status} lang="en" now={0} />);
    expect(h).toContain("Effective capture mode");
    expect(h).toContain("Review first");
    expect(h).toContain("Over this turn&#x27;s injection budget");
  });
});

describe("ProposalsCard", () => {
  const noop = () => {};
  it("每张提案卡 data-kind / data-proposal-id；按钮按矩阵投影；冲突没有 accept", () => {
    const html = render(<ProposalsCard lang="zh" busy={false} stale={null} onReview={noop}
      proposals={[proposal("p_new", "new"), proposal("p_c", "conflict"), proposal("p_k", "correction")]} />);
    expect(html).toContain('data-testid="mem-proposal" data-kind="conflict" data-proposal-id="p_c"');
    expect(html).toContain('data-testid="mem-proposal" data-kind="new" data-proposal-id="p_new"');
    expect(html).toContain('data-testid="mem-proposal-accept" data-proposal-id="p_new"');
    expect(html).not.toContain('data-testid="mem-proposal-accept" data-proposal-id="p_c"');
    expect(html).toContain('data-testid="mem-proposal-supersede" data-proposal-id="p_c"');
    expect(html).toContain('data-testid="mem-proposal-merge" data-proposal-id="p_k"');
    expect(html).toContain('data-testid="mem-proposal-target"');
    expect(html).toContain("e_old");
  });
  it("来源按钮带 session/message id；409 memory_changed 后出现强制勾选与版本差异提示", () => {
    const html = render(<ProposalsCard lang="zh" busy={false} stale={{ proposalId: "p_c", currentRevision: 9 }} onReview={noop} proposals={[proposal("p_c", "conflict")]} />);
    expect(html).toMatch(/data-testid="mem-source" data-session-id="s1" data-message-id="m1"[^>]*data-role="assistant"/);
    expect(html).toContain('data-testid="mem-proposal-force"');
    expect(html).toContain("提案基于旧版本 6，当前版本 9");
  });
  it("空列表 → 提示无待审提案", () => {
    const html = render(<ProposalsCard lang="zh" busy={false} stale={null} onReview={noop} proposals={[]} />);
    expect(html).toContain("没有待审的提案");
    expect(html).not.toContain('data-testid="mem-proposal"');
  });
  it("busy → 按钮禁用", () => {
    const html = render(<ProposalsCard lang="en" busy stale={null} onReview={noop} proposals={[proposal("p_new", "new")]} />);
    expect(html).toMatch(/<button[^>]*data-testid="mem-proposal-accept"[^>]* disabled=""/);
    expect(html).toContain("Accept as new entry");
  });
});

describe("ChangesCard", () => {
  const changes: ChangeRecord[] = [{ id: "c1", agent_id: "dev", at: 1_700_000_000, action: "capture", entry_id: null, proposal_id: "p1", session_id: "s1", detail: "记住了", request_id: "r1" }];
  it("行 data-action 与时间 datetime；hasMore → 加载更多", () => {
    const html = render(<ChangesCard changes={changes} hasMore lang="zh" busy={false} onLoadMore={() => {}} />);
    expect(html).toContain('data-action="capture"');
    expect(html).toMatch(/datetime="2023-11-14T22:13:20(\.000Z)?"/i);
    expect(html).toContain('data-testid="mem-changes-more"');
  });
  it("空 → 提示", () => {
    expect(render(<ChangesCard changes={[]} hasMore={false} lang="en" busy={false} onLoadMore={() => {}} />)).toContain("No changes yet");
  });
});

describe("HistoryCard", () => {
  const sessions: HistorySession[] = [
    { session_id: "s_ok", title: "可用会话", project_slug: "p", updated: 3, turns: 6, archived: false, memory_mode: "native", capture_blocker: "" },
    { session_id: "s_h", title: "Hindsight 会话", project_slug: "p", updated: 2, turns: 4, archived: false, memory_mode: "hindsight", capture_blocker: "mode_hindsight" },
    { session_id: "s_0", title: "空会话", project_slug: "p", updated: 1, turns: 0, archived: true, memory_mode: "native", capture_blocker: "" },
  ];
  const noop = () => {};
  it("行 data-session-id；阻断行 checkbox 禁用并给出原因；data-selected 只数可提炼的", () => {
    const html = render(<HistoryCard agentId="dev" sessions={sessions} selected={new Set(["s_ok", "s_h"])} cap={20} lang="zh" busy={false} onSelectionChange={noop} onDistilled={noop} />);
    expect(html).toContain('data-testid="mem-history-session" data-session-id="s_h" data-blocked="true"');
    expect(html).toContain('data-testid="mem-history-session" data-session-id="s_ok" data-blocked="false"');
    expect(html).toContain("不自动双写");
    expect(html).toContain('data-selected="1"');
    expect(html).toMatch(/data-testid="mem-history-check"[^>]* disabled=""/);
    expect(html).toContain('data-testid="mem-history-distill" data-count="1"');
  });
  it("未选 → 提炼按钮禁用；busy → 全选禁用；英文", () => {
    const html = render(<HistoryCard agentId="dev" sessions={sessions} selected={new Set()} cap={20} lang="en" busy onSelectionChange={noop} onDistilled={noop} />);
    expect(html).toMatch(/data-testid="mem-history-distill"[^>]* disabled=""/);
    expect(html).toMatch(/data-testid="mem-history-select-visible"[^>]* disabled=""/);
    expect(html).toContain("Distill selected sessions");
  });
  it("空列表 → 提示", () => {
    expect(render(<HistoryCard agentId="dev" sessions={[]} selected={new Set()} cap={20} lang="zh" busy={false} onSelectionChange={noop} onDistilled={noop} />)).toContain("没有可提炼的历史会话");
  });
});

describe("ConfigCard", () => {
  const config: MemoryP1Config = { version: 2, idle_distill: false, idle_minutes: 30, archive_after_days: 0, archive_distill: false, auto_kinds: ["preference", "decision"] };
  const noop = () => {};
  it("空闲开关 / 分钟 / 天数 / 类别勾选齐全；初始无脏数据 → 保存禁用；关闭时空闲分钟禁用", () => {
    const html = render(<ConfigCard config={config} lang="zh" busy={false} conflict onSave={noop} />);
    expect(html).toMatch(/data-testid="mem-p1-idle-enabled"/);
    expect(html).toMatch(/<input[^>]*data-testid="mem-p1-idle-minutes"[^>]*value="30"/);
    expect(html).toMatch(/<input[^>]*data-testid="mem-p1-idle-minutes"[^>]* disabled=""/);
    expect(html).toMatch(/data-testid="mem-p1-archive-days"[^>]*value="0"/);
    expect(html).toMatch(/data-testid="mem-p1-kind" data-kind="preference"[^>]*checked/);
    expect(html).not.toMatch(/data-kind="fact"[^>]*checked/);
    expect(html).toMatch(/data-testid="mem-p1-config-save"[^>]* disabled=""/);
    expect(html).toContain('data-testid="mem-p1-config-conflict"');
  });
  it("开启空闲 → 分钟可编辑；英文标签", () => {
    const html = render(<ConfigCard config={{ ...config, idle_distill: true }} lang="en" busy={false} conflict={false} onSave={noop} />);
    expect(html).not.toMatch(/data-testid="mem-p1-idle-minutes"[^>]* disabled=""/);
    expect(html).not.toContain("mem-p1-config-conflict");
    expect(html).toContain("Idle minutes (5..1440)");
  });
});

describe("EntryP1Meta", () => {
  const entry = { id: "e1", text: "x", revision: 2, created: 0, updated: 0, source_session: null, turn_id: null, actor: "user", pinned: false, summary: "" };
  it("缺省 = effective / fact：给「归档」；带 P1 字段：显示原因与「恢复」", () => {
    const a = render(<EntryP1Meta agentId="dev" entry={entry} lang="zh" busy={false} onChanged={() => {}} onError={() => {}} />);
    expect(a).toMatch(/data-testid="mem-fact-meta" data-fact-id="e1" data-state="effective" data-kind="fact"/);
    expect(a).toContain('data-testid="mem-entry-archive"');
    expect(a).not.toContain('data-testid="mem-entry-restore"');
    const b = render(<EntryP1Meta agentId="dev" entry={{ ...entry, kind: "preference", state: "archived", reason: "archived" }} lang="zh" busy={false} onChanged={() => {}} onError={() => {}} />);
    expect(b).toContain('data-testid="mem-entry-restore"');
    expect(b).toMatch(/data-testid="mem-fact-reason" data-reason="archived"/);
  });
  it("legacy 旧文件不给归档；superseded 禁用", () => {
    expect(render(<EntryP1Meta agentId="dev" entry={{ ...entry, legacy: true }} lang="zh" busy={false} onChanged={() => {}} onError={() => {}} />)).not.toContain("mem-entry-archive");
    expect(render(<EntryP1Meta agentId="dev" entry={{ ...entry, state: "superseded" }} lang="zh" busy={false} onChanged={() => {}} onError={() => {}} />)).toMatch(/data-testid="mem-entry-archive"[^>]* disabled=""/);
  });
});
