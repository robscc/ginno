"use client";

import { ArrowUpRight, MessagesSquare } from "lucide-react";
import { useTranslations } from "next-intl";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { openDelegatedLink, parseDelegatedHref, sameDelegatedHost, splitDelegatedQuotes } from "@/lib/delegatedReferences";
import type { ChatMsg } from "../streamCore";
import { blocksToPlainText } from "../stream/CopyBubbleButton";
import type { SessionGuidance } from "./DelegatedGuideDialog";
import { canGuideFromSession } from "./sessionState";

const style = "inline-flex items-center gap-1 rounded px-1 py-0.5 text-muted hover:bg-hover hover:text-violet";

function sourceMessageId(message: ChatMsg, text: string) {
  if (!message.turnId) return message.id;
  // Live DOM IDs differ from replay IDs. Use the preserved turn and the
  // selected bubble's displayed text, including turns with several bubbles.
  let hash = 2166136261;
  for (let i = 0; i < text.length; i++) hash = Math.imul(hash ^ text.charCodeAt(i), 16777619);
  return `${message.role}:${message.turnId}:${(hash >>> 0).toString(16)}`;
}

export function DelegatedMessageActions({ message, mandates, guide, align }: {
  message: ChatMsg; mandates: DelegatedSnapshot[]; guide: (selection: SessionGuidance) => void; align?: "right";
}) {
  const t = useTranslations("delegatedChat");
  if (!mandates.length || message.status === "sending" || message.status === "failed" || message.failed) return null;
  const { text, references } = splitDelegatedQuotes(blocksToPlainText(message.blocks));
  const sourceId = sourceMessageId(message, text);
  const links = mandates.filter((row) => row.events.some((event) => event.kind === "private" && event.source_message_id === sourceId));
  const canGuide = !!text.trim() && mandates.some(canGuideFromSession);
  if (!links.length && !canGuide) return null;
  return <div className={`flex flex-wrap items-center gap-1 text-[11px] ${align === "right" ? "justify-end" : "mt-1"}`}>
    {links.map(({ project_slug, session_id, id, peer_label }) => <button key={id} type="button" className={style}
      onClick={() => openDelegatedLink({ project_slug, session_id, mandate_id: id })}>
      <ArrowUpRight aria-hidden className="size-3" />{t("seeMandate", { peer: peer_label })}
    </button>)}
    {canGuide && <button type="button" className={`${style} opacity-0 group-hover/delegated-message:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100`}
      onClick={() => {
        const linked = [...references, ...Array.from(text.matchAll(/\((\/delegated-view\?[^\s()]{1,1200})\)/g),
          (match) => parseDelegatedHref(match[1])).filter((ref) => ref !== undefined)];
        const matches = mandates.filter((row) => canGuideFromSession(row) && linked.some((ref) => sameDelegatedHost(ref, row) && ref.mandate_id === row.id));
        guide({ messageId: sourceId, text, suggested: matches.length === 1 ? matches[0].id : undefined });
      }}><MessagesSquare aria-hidden className="size-3" />{t("useInDelegation")}</button>}
  </div>;
}
