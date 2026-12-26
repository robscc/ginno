import { delegatedEventStamp } from "./observeModel";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "../../../../messages/zh-CN/delegatedChat.json";
import type { DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { DelegatedProgressCards } from "./DelegatedProgressCard";
import { DelegatedFeedbackCards } from "./DelegatedFeedback";
import { DelegatedPanel } from "./DelegatedChat";
import { DelegatedSessionState } from "./sessionState";

const host = { project_slug: "work", session_id: "session-1" };
const base: DelegatedSnapshot = {
  ...host, id: "mandate-1", instance_id: "shim", binding_ref: "contact/ref", peer_label: "王宁", account_label: "工作账号",
  goal: "约评审", scope: "仅确认时间", mode: "auto", profile: null, phase: "waiting", revision: 3,
  draft: null, question: null, summary: null, events: [], started: true,
};
const client = new DelegatedSessionState(host, {
  createDelegatedChat: vi.fn(), getDelegatedChat: vi.fn(), listDelegatedChats: vi.fn(), updateDelegatedChat: vi.fn(),
} as never);

function render(current: DelegatedSnapshot, others: DelegatedSnapshot[] = []) {
  return renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
    <DelegatedProgressCards snapshots={[current, ...others]} client={client} pending={false} />
  </NextIntlClientProvider>);
}

it("renders contact, goal, three actions and no step region when the backend sends no progress", () => {
  const html = render(base);
  expect(html).toContain("王宁");
  expect(html).toContain("约评审");
  expect(html).not.toContain("data-delegated-card-steps");
  expect(html).not.toContain("data-delegated-card-latest");
  expect(html).not.toContain("role=\"alert\"");
  expect(html).not.toContain("aria-live");
  expect(html).not.toContain('data-delegated-card-alert=');
  for (const action of ["observe", "guide", "takeover"]) expect(html).toContain(`data-delegated-card-action="${action}"`);
  expect(html).toContain(">旁听<");
  expect(html).toContain(">补充要求<");
  expect(html).toContain(">接管<");
});

it("words the backend's semantic step keys by state and shows the latest reply only when supplied", () => {
  const html = render({ ...base, progress: { steps: [
    { key: "open", state: "done" },
    { key: "peer_reply", state: "todo" },
    { key: "decision", state: "blocked" },
    { key: "finish", state: "todo" },
    { key: "brand_new_key", state: "todo" },
  ], latest_reply: "周五 16:00 可以" } });
  expect(html).toContain("已发出第一条消息");
  expect(html).toContain("等待对方回复");
  expect(html).toContain("等你决定");
  expect(html).toContain("代聊进行中，结束后回报");
  expect(html).toContain("进行中");
  expect(html).not.toContain("brand_new_key");
  expect(html).toMatch(/data-delegated-card-step="done"[^>]*>[\s\S]*?已发出第一条消息/);
  expect(html).toContain("最近一句：");
  expect(html).toContain("周五 16:00 可以");
  expect(html).not.toContain("role=\"alert\"");
  expect(render({ ...base, progress: { steps: [{ key: "open", state: "blocked" }], latest_reply: null } })).toContain("第一条消息暂缓发出");
});

it("raises one prominent banner for each of the three reasons and nothing otherwise", () => {
  const banners = (html: string) => html.match(/data-delegated-card-alert-banner/g)?.length ?? 0;
  const quiet = render(base);
  expect(banners(quiet)).toBe(0);
  expect(banners(render({ ...base, phase: "review" }))).toBe(0);
  const decision = render({ ...base, pending_decision: { id: "delegate:2", source: "delegate", question: "改到周六？", refs: [], options: [], quotes: [] } });
  expect(banners(decision)).toBe(1);
  expect(decision).toContain('data-delegated-card-alert="decision"');
  expect(decision).toContain("需要你做决定");
  const error = render({ ...base, pending_delivery: { send_key: "k", text: "t" } });
  expect(error).toContain('data-delegated-card-alert="error"');
  expect(error).toContain("有一条消息是否送达需要你核实");
  const expired = render({ ...base, phase: "expired" });
  expect(expired).toContain('data-delegated-card-alert="error"');
  expect(expired).not.toContain('data-delegated-card-action="takeover"');
  const closed = render({ ...base, phase: "finished", summary: "约好了" });
  expect(closed).toContain('data-delegated-card-alert="closed"');
  expect(closed).toContain("已结案");
  expect(closed).not.toContain('data-delegated-card-action="takeover"');
});

it("hides the card before start", () => {
  expect(render({ ...base, started: false })).not.toContain("delegated-progress-card");
  expect(render({ ...base, phase: "finished" as const, summary: "约好了" }, [base]).match(/data-testid="delegated-progress-card"/g)).toHaveLength(2);
});

it("shows the bubble time in both the detached window and the embedded panel (both render DelegatedPanel → MandateView → the shared timeline)", () => {
  // Stamps are local times in the browser zone (the provider's timeZone is ignored on purpose),
  // so the expectation is computed with the same formatter instead of a hard-coded clock.
  const now = Date.now();
  const events: DelegatedEvent[] = [
    { seq: 1, kind: "incoming", text: "今天几点？", at: new Date(now - 60_000).toISOString() },
    { seq: 2, kind: "outgoing", text: "16:00", at: new Date(now - 10 * 86_400_000).toISOString() },
    { seq: 3, kind: "incoming", text: "旧的没有时间" },
  ];
  const snapshot = { ...base, events };
  const surface = {
    client, target: { id: snapshot.id },
    state: { loaded: true, mandates: [snapshot], pending: false, error: null, invalidated: new Set<string>() },
    open: vi.fn(), close: vi.fn(),
  };
  for (const detached of [true, false]) {
    const html = renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
      <DelegatedPanel surface={surface} ownerTitle="联调会话" onQuote={vi.fn()} detached={detached} />
    </NextIntlClientProvider>);
    expect(html).toContain('data-delegated-stamp="time"');
    expect(html).toContain(`>${delegatedEventStamp(events[0], now, "zh-CN")}<`);
    expect(html).toContain('data-delegated-stamp="date"');
    expect(html).toContain(`>${delegatedEventStamp(events[1], now, "zh-CN")}<`);
    expect(html).toContain('data-delegated-stamp="seq"');
    expect(html).toContain(">#3<");
  }
});

const report = { policy: { report: "decisions" as const, calendar_read: false, adjust_plan: false }, facts: [], latest: null,
  question: null, final: null, outcome: null, highlights: [], receipts: [], operations: [], pending: false, failed: false };

function approvalHtml(snapshot: DelegatedSnapshot) {
  return renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
    <DelegatedFeedbackCards snapshots={[snapshot]} client={client} pending={false} />
  </NextIntlClientProvider>);
}

const draft = { id: "draft", revision: 3, text: "周五方便吗？", approved: false, evidence: [], reason: "reply" };

it("只在原会话展示当前待确认的回复，回执未明或草稿过期时不提供发送按钮", () => {
  const review = { ...base, draft, phase: "review" as const, requires_confirmation: true };
  const html = approvalHtml(review);
  for (const value of ["delegated-review-card", "王宁", "工作账号", draft.text]) expect(html).toContain(value);
  expect(approvalHtml({ ...review, wait_reason: "receipt" })).not.toContain("delegated-review-card");
  expect(approvalHtml({ ...review, revision: 4 })).not.toContain("delegated-review-card");
  expect(approvalHtml({ ...review, phase: "settling" })).not.toContain("delegated-review-card");
});

it("全自动授权受渠道和截止时间限制，普通委托不展示无法切换的全自动选项", () => {
  const ready = { ...base, draft, started: false, feedback: report, phase: "ready" as const,
    mode: "full_auto" as const, expires_at: "2099-01-01T00:00:00Z", can_authorize_automatic: true };
  expect(approvalHtml(ready)).toContain("授权并启动");
  for (const patch of [{ can_authorize_automatic: false }, { expires_at: null }, { expires_at: "2001-01-01T00:00:00Z" }]) {
    expect(approvalHtml({ ...ready, ...patch })).toMatch(/data-testid="prepare-start"[^>]*disabled/);
  }
  const limited = approvalHtml({ ...ready, mode: "review", requires_confirmation: true });
  expect(limited).not.toContain('value="full_auto"');
  expect(limited).not.toContain('value="auto"');
});

it("keeps the report card after a question is settled: handled mark, the choice and the surface", () => {
  const html = renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
    <DelegatedFeedbackCards snapshots={[{ ...base, feedback: report, events: [
      { seq: 5, kind: "private", text: "拒绝折扣" },
      { seq: 6, kind: "owner_decision", text: "拒绝折扣，只确认评审时间", author: "owner", decision_id: "delegate:2", option_id: "decline", surface: "panel" },
    ] }]} client={client} pending={false} />
    <DelegatedFeedbackCards snapshots={[{ ...base, id: "mandate-2", feedback: report, events: [
      { seq: 7, kind: "owner_decision", text: "", author: "owner", decision_id: "delegate:3", option_id: "ok", surface: "session" },
    ] }]} client={client} pending={false} />
    <DelegatedFeedbackCards snapshots={[{ ...base, id: "mandate-3", feedback: report }]} client={client} pending={false} />
  </NextIntlClientProvider>);
  expect(html).toContain('data-delegated-decision-handled');
  expect(html).toContain('data-delegated-handled-surface="panel"');
  expect(html).toContain("已处理");
  expect(html).toContain("在旁听窗处理");
  expect(html).toContain("拒绝折扣，只确认评审时间");
  expect(html).toContain('data-delegated-handled-surface="session"');
  expect(html).toContain("在原会话处理");
  expect(html).toContain("已选择一个选项（ok）");
  expect(html.match(/id="delegated-feedback-/g)).toHaveLength(2);
  expect(html).not.toContain("delegated-feedback-mandate-3");
  expect(html).not.toContain("data-delegated-card-guide");
});
