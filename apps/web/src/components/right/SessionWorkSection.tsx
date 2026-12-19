"use client";

import { useLayoutEffect, useRef } from "react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import { PlanBoard } from "@/components/chat/PlanBoard";
import { SubagentBoard } from "@/components/chat/SubagentBoard";
import { PANEL_HEAD_MIN, PANEL_PAD_X, UI_FONT } from "./PanelHeader";
import { sessionSubagents, type SessionWorkTarget } from "@/components/chat/sessionWork";

export function SessionWorkSection({ sessionId, reveal, onReveal }: {
  sessionId: string;
  reveal: SessionWorkTarget | null;
  onReveal: (target: SessionWorkTarget) => void;
}) {
  const g = useGinno();
  const t = useTranslations("chat.planBoard");
  const section = useRef<HTMLElement>(null);
  const plans = g.plansBySession[sessionId] ?? [];
  const subagents = sessionSubagents(g.sessions, sessionId, plans);

  useLayoutEffect(() => {
    const root = section.current;
    const scroller = root?.parentElement;
    if (!reveal || !root || !scroller) return;
    const target = reveal.planId
      ? Array.from(root.querySelectorAll<HTMLElement>("[data-plan-id]")).find((card) => card.dataset.planId === reveal.planId)
      : root.querySelector<HTMLElement>("[data-session-subagents]");
    // Move only the existing running-tab scroller. Live snapshots never issue a reveal.
    const top = (target ?? root).getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    scroller.scrollTop += top - 8;
    onReveal(reveal);
  }, [reveal, onReveal]);

  if (!plans.length && !subagents.length) return null;
  return (
    <section ref={section} aria-label={t("sessionWork")} data-session-work={sessionId} className={`space-y-2 border-b border-line pb-3 ${PANEL_PAD_X}`}>
      <h2 className="pt-1 font-semibold text-txt" style={{ minHeight: PANEL_HEAD_MIN, fontSize: UI_FONT }}>{t("sessionWork")}</h2>
      <PlanBoard sessionId={sessionId} reveal={reveal} />
      {subagents.length > 0 && <SubagentBoard sessionId={sessionId} reveal={reveal?.planId ? null : reveal} />}
    </section>
  );
}
