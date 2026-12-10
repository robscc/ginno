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
    events: [
      { seq: 1, kind: "incoming", text: "可以周五确认吗？", external_id: "question-ref" },
      { seq: 2, kind: "decision", text: "是否可以承诺？", ref_ids: ["question-ref"], turn_id: "turn-2" },
      { seq: 3, kind: "receipt", text: "等待核对", status: "unknown", send_key: "send-1" },
      { seq: 4, kind: "private", text: "请只说时间" },
    ],
  });
  expect(html).toContain("投递状态待核实");
  expect(html).toMatch(/data-delegated-bubble="candidate"[^>]*>[\s\S]*?请确认评审时间[\s\S]*?处理过程[\s\S]*?投递结果待核实[\s\S]*?等待核对/);
  expect(html).toContain("本地执行记录（2）");
  expect(html).toMatch(/<blockquote[^>]*>可以周五确认吗？<\/blockquote>/);
  expect(html).not.toContain('data-delegated-bubble="assistant"');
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
