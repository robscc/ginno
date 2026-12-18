"use client";

import Link from "next/link";
import { MessagesSquare } from "lucide-react";
import { useTranslations } from "next-intl";
import { useDelegatedInbox } from "./delegatedInboxStore";

/** 侧栏「代聊」入口（feat/delegated-inbox）：角标 = 收件箱里「需要我处理」的条数，0 不显示。
 *  数据与收件箱页共用同一个 store（首挂载 / delegated_chat.updated / 窗口聚焦时刷新，无轮询）。 */
export const DELEGATED_INBOX_ROUTE = "/delegated-inbox";

export function DelegatedInboxNav({ active, project }: { active: boolean; project: string }) {
  const t = useTranslations("shell");
  const { badge, items } = useDelegatedInbox(project);
  return <Link href={DELEGATED_INBOX_ROUTE} className={`nav-item ${active ? "nav-item-active" : ""}`} data-delegated-inbox-nav
    aria-current={active ? "page" : undefined}>
    <MessagesSquare className="h-4 w-4 shrink-0" />
    <span className="truncate">{t("nav.delegatedInbox")}</span>
    {badge > 0 && <span className="ml-auto shrink-0 rounded-full border border-violet/40 bg-violet/10 px-1.5 text-[10px] leading-4 tabular-nums text-violet"
      title={t("navDots.delegatedInboxNeeds", { n: badge })} data-delegated-inbox-badge>{badge > 99 ? "99+" : badge}</span>}
    {items === null && <span className="ml-auto h-2 w-2 shrink-0 rounded-full bg-faint" aria-hidden />}
  </Link>;
}
