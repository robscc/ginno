"use client";

import { ChevronRight, ClipboardList, Network } from "lucide-react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import type { Plan, SessionMeta } from "@/lib/types";
import { subagentSessionBucket } from "./blocks/types";
import { CHAT_COL } from "./columnWidth";
import { isRemoteSession, remotePeerDisplayName } from "./remoteGuard";
import { newestPlansFirst, planIsTerminal, sessionSubagents, type SessionWorkTarget } from "./sessionWork";

const hasFailure = (plan: Plan) => plan.items.some((item) => item.status === "failed");

export function SessionProgress({ session, onOpen }: {
  session: SessionMeta;
  onOpen: (target: SessionWorkTarget, trigger: HTMLButtonElement) => void;
}) {
  const g = useGinno();
  const t = useTranslations("chat");
  const plans = g.plansBySession[session.id] ?? [];
  const openPlans = newestPlansFirst(plans.filter((plan) => !planIsTerminal(plan)));
  const children = sessionSubagents(g.sessions, session.id, plans);
  const awaitingPlan = openPlans.find((plan) => plan.status === "pending_confirm");
  const failedPlan = openPlans.find(hasFailure);
  const failures = openPlans.flatMap((plan) => plan.items).filter((item) => item.status === "failed").length
    + children.filter((child) => subagentSessionBucket(child) === "failed").length;
  const waiting = Boolean(awaitingPlan || children.some((child) => child.subagent?.status === "waiting"));
  const workingChildren = children.filter((child) => subagentSessionBucket(child) !== "done");
  const primary = awaitingPlan ?? failedPlan ?? (waiting || failures ? undefined : openPlans[0]);
  const done = primary?.items.filter((item) => item.status === "done").length ?? 0;
  const total = primary?.items.length ?? 0;

  if (plans.length === 0 && isRemoteSession(session)) {
    return (
      <div className={`${CHAT_COL} mb-1 shrink-0 px-3`}>
        <p data-testid="plan-board-remote-note" className="flex items-center gap-1.5 rounded-lg border border-line bg-card px-3 py-2 text-xs text-muted">
          <Network className="h-3.5 w-3.5 shrink-0" aria-hidden />
          {t("planBoard.remoteNote", { name: remotePeerDisplayName(session) })}
        </p>
      </div>
    );
  }
  if (!openPlans.length && !workingChildren.length) return null;

  return (
    <div className={`${CHAT_COL} mb-1 shrink-0 px-3`} data-testid="session-progress">
      <div className="flex min-w-0 items-center gap-2 rounded-lg border border-line bg-card px-2 text-xs">
        <ClipboardList className="h-3.5 w-3.5 shrink-0 text-violet" aria-hidden />
        <span className="min-w-0 truncate font-medium" title={primary?.title}>
          {primary?.title ?? t("planBoard.sessionWork")}
        </span>
        {total > 0 && <>
          <span className="shrink-0 tabular-nums text-muted">{t("planBoard.progress", { done, total })}</span>
          <progress className="hidden h-1.5 w-12 shrink-0 accent-violet sm:block" value={done} max={total} aria-label={t("planBoard.sessionWork")} />
        </>}
        {!waiting && failures === 0 && <span className="shrink-0 text-muted">{t("status.running")}</span>}
        {waiting && <span className="min-w-0 shrink truncate text-yellow" title={t("planBoard.statusPendingConfirm")}>{t("planBoard.attentionWaiting")}</span>}
        {failures > 0 && <span className="shrink-0 text-red">{t("planBoard.attentionFailed", { count: failures })}</span>}
        {workingChildren.length > 0 && <span className="hidden shrink-0 text-muted md:inline">{t("subagent.delegated", { count: workingChildren.length })}</span>}
        <button
          type="button"
          className="ml-auto inline-flex min-h-11 shrink-0 items-center gap-0.5 rounded text-xs font-medium text-violet hover:underline focus-visible:outline focus-visible:outline-violet"
          aria-controls="workspace-details"
          onClick={(event) => onOpen({ sessionId: session.id, planId: primary?.plan_id }, event.currentTarget)}
        >
          {t(waiting || failures ? "planBoard.viewAttention" : "planBoard.viewProgress")}
          <ChevronRight className="h-3.5 w-3.5" aria-hidden />
        </button>
      </div>
    </div>
  );
}
