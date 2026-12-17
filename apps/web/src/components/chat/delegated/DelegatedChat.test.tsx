import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "../../../../messages/zh-CN/delegatedChat.json";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { DelegatedLauncher, DelegatedPanel } from "./DelegatedChat";
import { DelegatedFeedbackCards } from "./DelegatedFeedback";
import type { DelegatedTarget } from "./useDelegatedChat";
import { DelegatedSessionState } from "./sessionState";

const host = { project_slug: "work", session_id: "session-1" };
const snapshot: DelegatedSnapshot = {
  ...host, id: "mandate-1", instance_id: "shim", binding_ref: "contact/ref", peer_label: "王宁", account_label: "工作账号",
  goal: "约评审", scope: "仅确认时间", mode: "review", profile: null, phase: "ready", revision: 1,
  draft: { id: "first", revision: 1, text: " 王宁你好。\n周五方便吗？ ", reason: "reply", evidence: [], approved: false },
  question: null, summary: null, events: [],
};

function render(current: DelegatedSnapshot, target: DelegatedTarget | null = { id: current.id }, others: DelegatedSnapshot[] = []) {
  const surface = {
    client: new DelegatedSessionState(host),
    target,
    state: { loaded: true, mandates: [current, ...others], pending: false, error: null, invalidated: new Set<string>() },
    open: vi.fn(), close: vi.fn(),
  };
  return renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
    <DelegatedLauncher surface={surface} />
    <DelegatedPanel surface={surface} ownerTitle="联调会话" onQuote={vi.fn()} />
  </NextIntlClientProvider>);
}

it("shows the exact first message and both recipient labels before a separate start action", () => {
  const html = render(snapshot);
  expect(html).toContain("收件人 王宁 · 发送账号 工作账号");
  expect(html).toContain(" 王宁你好。\n周五方便吗？ ");
  expect(html).toContain("用这条正文启动");
  expect(html).not.toContain("批准这版正文");
});

it("shows a referenced private question and specific waits without presenting an unknown receipt as sent", () => {
  const html = render({
    ...snapshot, phase: "unknown", wait_reason: "receipt", question: "是否可以承诺？", draft: null,
    pending_delivery: { send_key: "send-1", text: "请确认评审时间" },
    pending_decision: { id: "delegate:2", source: "delegate", question: "是否可以承诺？", refs: ["question-ref"], plan: null,
      proposal: null, recommendation: null, options: [], quotes: [{ event_id: "question-ref", text: "可以周五确认吗？" }] },
    events: [
      { seq: 1, kind: "incoming", text: "可以周五确认吗？", external_id: "question-ref" },
      { seq: 2, kind: "decision", text: "是否可以承诺？", ref_ids: ["question-ref"], turn_id: "turn-2" },
      { seq: 3, kind: "receipt", text: "等待核对", status: "unknown", send_key: "send-1" },
      { seq: 4, kind: "private", text: "请只说时间" },
    ],
  });
  expect(html).toContain("投递状态待核实");
  expect(html).toMatch(/data-delegated-bubble="candidate"[^>]*>[\s\S]*?请确认评审时间/);
  // Processing records are never rendered until "详情" is opened.
  expect(html).not.toContain("data-delegated-process");
  expect(html).not.toContain("等待核对");
  expect(html).toMatch(/<details[^>]*data-delegated-local="true">/);
  expect(html).not.toMatch(/<details[^>]*data-delegated-local="true"[^>]* open/);
  // The private note is part of the chat flow, not a local execution record.
  expect(html).toMatch(/data-delegated-bubble="private"[^>]*>[\s\S]*?你私下告诉 Ginno[\s\S]*?请只说时间/);
  expect(html).toContain("本地执行记录（1）");
  // The question is a decision card quoting the contact's words.
  expect(html).toMatch(/data-delegated-decision="delegate:2"[\s\S]*?需要你决定[\s\S]*?是否可以承诺？[\s\S]*?<blockquote[^>]*>可以周五确认吗？<\/blockquote>/);
  expect(html).not.toContain('data-delegated-bubble="assistant"');
});

it("keeps each Ginno reply's process collapsed and states who sent it and how delivery went", () => {
  const html = render({ ...snapshot, phase: "waiting", draft: null, events: [
    { seq: 1, kind: "turn", text: "开始拟稿", turn_id: "t" },
    { seq: 2, kind: "outgoing", text: "周五 16:00 可以吗？", status: "accepted", turn_id: "t" },
    { seq: 3, kind: "outgoing", text: "失败了", status: "failed_before_accept", turn_id: "t" },
  ] });
  const replies = [...html.matchAll(/data-delegated-bubble="assistant"[^>]*data-delegated-send="([a-z]+)"[\s\S]*?<\/li>/g)];
  expect(replies.map((match) => match[1])).toEqual(["sent", "failed"]);
  expect(html).toContain("Ginno 代你发送");
  expect(html).toContain("已发送");
  expect(html).toContain("发送失败");
  expect(html).not.toContain("开始拟稿");
  expect(html).not.toContain("data-delegated-process");

  // A turn in progress shows only its state line; its steps sit behind "详情".
  const running = render({ ...snapshot, phase: "running", draft: null, active_turn_id: "t", events: [
    { seq: 1, kind: "turn", text: "开始拟稿", turn_id: "t" },
    { seq: 2, kind: "tool", text: '{"tool":"read_file","path":"agenda.txt"}', turn_id: "t" },
  ] });
  expect(running).toMatch(/data-delegated-bubble="candidate"[^>]*>[\s\S]*?本地执行中/);
  expect(running).toMatch(/aria-expanded="false"[^>]*>详情<\/button>/);
  expect(running).not.toContain("开始拟稿");
  expect(running).not.toContain("read_file");
  const waiting = render({ ...snapshot, phase: "waiting", draft: null });
  expect(waiting).toContain("正在等待对方回复…");
});

it("separates the private-note composer from the direct-send composer by text, icon and class", () => {
  const guiding = render({ ...snapshot, phase: "running" });
  expect(guiding).toMatch(/data-delegated-composer="guide"/);
  expect(guiding).toContain("🔒 私下告诉 Ginno");
  expect(guiding).toContain("只对 Ginno 可见，不会发给对方");
  expect(guiding).toContain("lucide-lock");
  expect(guiding).not.toContain("lucide-send");
  expect(guiding).not.toContain("已暂停 Ginno 自动回复");
  expect(guiding).toMatch(/data-delegated-takeover="take"[^>]*>[\s\S]*?我来接管/);

  const direct = render({ ...snapshot, phase: "taken", draft: null });
  expect(direct).toMatch(/data-delegated-composer="direct"/);
  expect(direct).toContain("直接发给 王宁");
  expect(direct).toContain("这句话会以你的身份真实发送给 王宁");
  expect(direct).toContain("lucide-send");
  expect(direct).toContain("lucide-pause");
  expect(direct).toContain("已暂停 Ginno 自动回复");
  expect(direct).not.toContain("🔒 私下告诉 Ginno");
  expect(direct).toMatch(/data-delegated-takeover="resume"/);
  expect(direct).toMatch(/<form class="[^"]*_direct_/);
  expect(guiding).toMatch(/<form class="[^"]*_guide_/);
  const ended = render({ ...snapshot, phase: "finished", draft: null });
  expect(ended).not.toContain("data-delegated-composer");
});

it("shows goal progress only when the snapshot carries step data", () => {
  expect(render(snapshot)).not.toContain("data-delegated-progress");
  const html = render({ ...snapshot, phase: "running", feedback: {
    policy: { report: "all", calendar_read: false, adjust_plan: false },
    facts: [{ key: "time", text: "周五 16:00", status: "confirmed", refs: [] }, { key: "room", text: "竹厅", status: "proposed", refs: [] },
      { key: "link", text: "会议链接", status: "withdrawn", refs: [] }],
    latest: null, question: null, final: null, outcome: null, highlights: [], receipts: [], operations: [], pending: false, failed: false,
  } });
  expect(html).toMatch(/data-delegated-progress[\s\S]*?目标进度 · 已完成 1\/2/);
  expect(html).toMatch(/data-delegated-step="done"[^>]*>[\s\S]*?周五 16:00/);
  expect(html).toMatch(/data-delegated-step="todo"[^>]*>[\s\S]*?竹厅/);
  expect(html).toMatch(/data-delegated-step="skipped"[^>]*>[\s\S]*?会议链接/);
});

it.each([
  ["typing", "等待对方输入结束"],
  ["silence", "等待静默"],
  ["receipt", "等待投递回执"],
] as const)("shows the explicit %s wait supplied by runtime", (wait_reason, label) => {
  expect(render({ ...snapshot, phase: "settling", wait_reason })).toContain(label);
});


it("keeps the draft out of the closed workspace and counts items needing action", () => {
  const html = render(snapshot, null);
  expect(html).toContain("1 项待处理");
  expect(html).not.toContain(snapshot.draft!.text);
  expect(html).not.toContain("联调会话");
});

it("groups finished history separately from a finished mandate whose delivery is still unknown", () => {
  const unknown = { ...snapshot, id: "unknown", phase: "finished" as const, pending_delivery: { send_key: "check", text: "one" } };
  const ended = { ...snapshot, id: "archived", phase: "expired" as const, draft: null };
  const html = render(snapshot, "list", [unknown, ended]);
  expect(html).toContain("2 项待处理");
  expect(html).toMatch(/<details[^>]*><summary[^>]*>已结束（1）<\/summary>/);
  expect(html).not.toContain(snapshot.draft!.text);
});


it("shows a saved result in the owning session without turning on assessment", () => {
  const result = { ...snapshot, phase: "finished" as const, summary: "周五的评审已确认", draft: null, feedback: null };
  const pending = { ...result, id: "pending", phase: "closing" as const, summary: "候选结论" };
  const html = renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
    <DelegatedFeedbackCards snapshots={[result, pending]} client={new DelegatedSessionState(host)} pending={false} />
  </NextIntlClientProvider>);
  expect(html).toContain("周五的评审已确认");
  expect(html).toContain("依据 1");
  expect(html).not.toContain("候选结论");
  expect(render(result)).toContain("回原会话查看回报");
  expect(render(pending)).toContain("结案前等待补充");
});

it.each([undefined, -1, 2, 1.5])("blocks drafts and labels unverified senders for invalid contact %s", (contact) => {
  const html = render({
    ...snapshot,
    contacts: [snapshot, { binding_ref: "other", peer_label: "李佳", account_label: "演示账号" }],
    draft: { ...snapshot.draft!, contact, recipient_ref: "other" },
    events: [{ seq: 1, kind: "incoming", text: "归属不明", contact }],
  });
  expect(html).toContain("收件人 联系人待核实");
  expect(html).toMatch(/data-delegated-bubble="peer"[^>]*>[\s\S]*?联系人待核实[\s\S]*?归属不明/);
  expect(html).not.toContain("用这条正文启动");
});

it("uses the bound recipient and account on both confirmation surfaces", () => {
  const current = {
    ...snapshot,
    contacts: [snapshot, { binding_ref: "other", peer_label: "李佳", account_label: "演示账号" }],
    draft: { ...snapshot.draft!, contact: 0, recipient_ref: snapshot.binding_ref },
  };
  const prepare = (row: DelegatedSnapshot) => renderToStaticMarkup(
    <NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
      <DelegatedFeedbackCards snapshots={[row]} client={new DelegatedSessionState(host)} pending={false} />
    </NextIntlClientProvider>);
  for (const html of [prepare(current), render(current)]) {
    expect(html).toContain("王宁（共 1 人）");
    expect(html).toContain("工作账号");
    expect(html).toContain(current.draft.text);
    expect(html).not.toContain("李佳");
  }
  const stale = { ...current, draft: { ...current.draft, recipient_ref: "other" } };
  expect(prepare(stale)).toMatch(/data-testid="prepare-start"[^>]*disabled/);
  expect(render(stale)).not.toContain("用这条正文启动");
});


it("disambiguates identical names on the same account using the actual recipient binding", () => {
  const contacts = [snapshot, { ...snapshot, binding_ref: "same-name-second" }];
  for (const [contact, peer] of contacts.entries()) {
    const html = render({ ...snapshot, contacts, active_recipient_ref: peer.binding_ref,
      draft: { ...snapshot.draft!, contact, recipient_ref: peer.binding_ref },
      events: [{ seq: 1, kind: "incoming", text: "你好", contact }],
    });
    expect(html).toContain(`王宁 · ${peer.binding_ref}（共 1 人）`);
    expect(html).toContain(`王宁 · ${peer.binding_ref}`);
    expect(html).not.toContain(`王宁 · ${contacts[1 - contact].binding_ref}`);
  }
});
