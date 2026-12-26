"use client";

// BtwDock — 运行中侧问卡片（docs/design/side-question-design.md §6）。挂在输入框
// 上方、transcript 之外：卡片只活在 btwStore 的内存里，不是消息、不进 history。

import { useLayoutEffect, useRef } from "react";
import { Square, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { maskPartialSources, parseSources, SourcesBlock, stripSources } from "../blocks/sources";
import { useEventI18nText } from "../blocks/i18n";
import type { SessionMeta } from "@/lib/types";
import { useMarkdownFileLinks } from "./useMarkdownFileLinks";
import { Markdown } from "@/components/chat/Markdown";
import { btwDismiss, useBtwCards, type BtwCard } from "@/components/chat/btwStore";

export function BtwDock({
  session,
  onCancel,
}: {
  session: SessionMeta;
  /** 只取消侧问自身（独立 `btw.cancel` 帧，不触碰主回合的 stop）。 */
  onCancel: (sid: string, btwId: string) => void;
}) {
  const sessionId = session.id;
  const onFileLink = useMarkdownFileLinks(session);
  const cards = useBtwCards(sessionId);
  const viewport = useRef<HTMLDivElement>(null);
  const latest = cards[0]?.btwId;
  useLayoutEffect(() => {
    // Only reset for a new question, never for streaming chunks.
    if (viewport.current) viewport.current.scrollTop = 0;
  }, [sessionId, latest]);
  if (cards.length === 0) return null;
  return (
    <div ref={viewport} data-testid="btw-dock" tabIndex={0}
      className="mb-2 flex max-h-[min(36vh,420px)] min-w-0 flex-col gap-2 overflow-y-auto overscroll-contain">
      {cards.map((card) => (
        <BtwCardView
          key={card.btwId}
          sessionId={sessionId}
          onFileLink={onFileLink}
          card={card}
          onCancel={() => onCancel(sessionId, card.btwId)}
          onDismiss={() => btwDismiss(sessionId, card.btwId)}
        />
      ))}
    </div>
  );
}

function BtwCardView({
  sessionId,
  onFileLink,
  card,
  onCancel,
  onDismiss,
}: {
  sessionId: string;
  onFileLink: ReturnType<typeof useMarkdownFileLinks>;
  card: BtwCard;
  onCancel: () => void;
  onDismiss: () => void;
}) {
  const t = useTranslations("chat.btw");
  const running = card.status === "running";
  const eventText = useEventI18nText();
  const body = stripSources(card.answer);
  const answer = card.status !== "completed" ? maskPartialSources(body) : body;
  const sources = running ? [] : parseSources(card.answer);
  const note = card.status === "error" || card.status === "stopped"
    ? eventText({ i18n_key: card.note?.i18nKey, params: card.note?.params },
        card.note?.message || t(card.status === "error" ? "failed" : "stopped"))
    : "";
  return (
    <section
      data-testid="btw-card"
      data-btw-id={card.btwId}
      data-btw-status={card.status}
      aria-label={t("cardTitle")}
      className="min-w-0 shrink-0 rounded-xl border border-violet/30 bg-card/80 px-3 py-2 text-sm"
    >
      <header className="sticky top-0 z-10 mb-1 flex items-center gap-1.5 bg-card py-1">
        <span className="shrink-0 text-xs font-medium text-violet">{t("cardTitle")}</span>
        <span className="min-w-0 flex-1 truncate text-[11px] text-faint">{t("cardHint")}</span>
        {running ? (
          <button
            type="button"
            onClick={onCancel}
            aria-label={t("cancel")}
            title={t("cancel")}
            data-testid="btw-cancel"
            className="shrink-0 rounded p-1 text-muted hover:bg-card2 hover:text-txt"
          >
            <Square className="h-3 w-3" fill="currentColor" />
          </button>
        ) : (
          <button
            type="button"
            onClick={onDismiss}
            aria-label={t("dismiss")}
            title={t("dismiss")}
            data-testid="btw-dismiss"
            className="shrink-0 rounded p-1 text-muted hover:bg-card2 hover:text-txt"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        )}
      </header>
      <p data-testid="btw-question" className="whitespace-pre-wrap break-words text-xs text-muted">
        {card.question}
      </p>
      {card.tools.length > 0 && (
        <ul className="mt-1 flex flex-col gap-0.5" data-testid="btw-tools">
          {card.tools.map((tool) => (
            <li
              key={tool.id}
              data-btw-tool={tool.name}
              data-btw-tool-status={tool.status}
              className="text-[11px] text-faint"
            >
              <span className={tool.status === "blocked" ? "text-yellow" : undefined}>
                {tool.name}
              </span>
              {" · "}
              {tool.status === "running" && !running ? t("toolStopped")
                : t(({ running: "toolRunning", blocked: "toolBlocked", done: "toolDone", error: "toolError" } as const)[tool.status])}
            </li>
          ))}
        </ul>
      )}
      {(answer || sources.length > 0) && (
        <div data-testid="btw-answer" className="mt-1.5">
          {answer && <Markdown text={answer} streaming={running} onFileLink={onFileLink} />}
          {sources.length > 0 && <SourcesBlock items={sources} sessionId={sessionId} />}
        </div>
      )}
      {running && !answer && (
        <p className="mt-1 text-[11px] text-faint" aria-live="polite">
          {t("thinking")}
        </p>
      )}
      {note && (
        <p role="status" data-testid="btw-note" className={`mt-1 break-words text-xs ${card.status === "error" ? "text-red" : "text-muted"}`}>
          {note}
        </p>
      )}
    </section>
  );
}
