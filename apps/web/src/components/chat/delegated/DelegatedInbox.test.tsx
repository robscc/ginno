import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "../../../../messages/zh-CN/delegatedChat.json";
import type { DelegatedInboxItem } from "@/lib/api/delegatedChat";
import { InboxRow } from "./DelegatedInbox";

const base: DelegatedInboxItem = {
  id: "mandate-1", session_id: "session-1", instance_id: "shim", account_label: "工作账号", peer_label: "王宁",
  goal: "约周五评审", phase: "waiting", bucket: "active", needs_action: [], has_pending_decision: false,
  pending_delivery: null, last_message: { author: "delegate", text: "您好，想约周五评审。", at: null },
  summary: null, created_at: null, degraded: false,
};

function render(item: DelegatedInboxItem) {
  return renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
    <ul><InboxRow item={item} pending={false} decision={undefined} onOpenSession={vi.fn()} onObserve={vi.fn()}
      onToggleDecision={vi.fn()} onAct={vi.fn()} onDecide={vi.fn()} /></ul>
  </NextIntlClientProvider>);
}

it("shows a server follow-up reminder as one highlighted row in the needs-me bucket", () => {
  const html = render({ ...base, bucket: "action", needs_action: ["followup"] });
  expect(html).toContain("对方未回复，该跟进了");
  expect(html).toContain('data-delegated-inbox-reason="followup"');
  expect(html).toContain('data-delegated-inbox-followup="true"');
  expect(html).toContain("bg-yellow/5");
  expect(html).toContain('data-delegated-bucket="action"');
});

it("leaves rows without a reminder unhighlighted", () => {
  const html = render(base);
  expect(html).not.toContain("该跟进了");
  expect(html).not.toContain("data-delegated-inbox-followup");
  expect(html).not.toContain("bg-yellow/5");
});
