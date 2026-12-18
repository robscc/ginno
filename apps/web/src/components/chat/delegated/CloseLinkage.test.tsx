import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { expect, it } from "vitest";
import messages from "../../../../messages/zh-CN/delegatedChat.json";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { LinkageResult } from "./CloseLinkage";

function render(result: DelegatedSnapshot["close_linkage_result"]) {
  return renderToStaticMarkup(<NextIntlClientProvider messages={messages} locale="zh-CN" timeZone="Asia/Shanghai">
    <LinkageResult result={result} />
  </NextIntlClientProvider>);
}

it.each([null, { todo: null, schedule: null }])("does not claim success for an unconfirmed close (%j)", (result) => {
  const html = render(result);
  expect(html).toContain("未能确认");
  expect(html).not.toContain("已创建");
});

it.each([
  ["error", "本地定时任务创建失败"], ["due_in_past", "截止时间已过"],
  ["no_due_time", "未设截止时间"], ["unrecognized", "未能确认提醒结果"],
])("keeps the actual to-do when the reminder is skipped (%s)", (reason, text) => {
  const html = render({ todo: { id: "1", title: "核对报价", due: "" }, schedule: null, skipped_schedule: reason });
  expect(html).toContain("已创建本地待办 · 核对报价");
  expect(html).toContain(text);
  expect(html).not.toContain("已创建本地定时任务");
});
