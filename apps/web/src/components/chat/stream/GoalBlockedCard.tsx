"use client";

import { useId, useState } from "react";
import { CircleAlert } from "lucide-react";
import { useTranslations } from "next-intl";
import type { Goal } from "@/lib/types";

export function GoalBlockedCard({ goal, onAddDetails, onResume }: {
  goal: Goal;
  onAddDetails?: () => void;
  onResume: () => Promise<{ ok: boolean; error?: string }>;
}) {
  const t = useTranslations("goal.blockedCard");
  const headingId = useId();
  const [resuming, setResuming] = useState(false);
  const [error, setError] = useState("");

  async function resume() {
    if (resuming) return;
    setResuming(true);
    setError("");
    try {
      const result = await onResume();
      if (!result.ok) setError(result.error || t("resumeFailed"));
    } catch {
      setError(t("resumeFailed"));
    } finally {
      setResuming(false);
    }
  }

  return (
    <section
      aria-labelledby={headingId}
      data-testid="goal-blocked-card"
      data-operation-state="waiting"
      className="mb-2 rounded-md border-2 border-yellow/40 bg-yellow/[0.05] px-3 py-2.5 text-xs"
    >
      <div role="alert">
        <div className="flex items-center gap-1.5">
          <CircleAlert className="h-3.5 w-3.5 shrink-0 text-yellow" aria-hidden="true" />
          <h2 id={headingId} className="shrink-0 font-medium text-yellow">{t("title")}</h2>
          <span className="min-w-0 truncate text-muted" title={goal.objective}>{goal.objective}</span>
        </div>
        <p className="selectable mt-1.5 max-h-24 overflow-y-auto whitespace-pre-line break-words leading-relaxed text-txt">
          {goal.blocked_reason || t("fallback")}
        </p>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        {onAddDetails && (
          <button
            type="button"
            onClick={onAddDetails}
            className="btn-press min-h-8 rounded-md border border-line2 px-3 text-muted hover:bg-hover hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
          >
            {t("addDetails")}
          </button>
        )}
        <button
          type="button"
          onClick={() => void resume()}
          disabled={resuming}
          className="btn-press min-h-8 rounded-md border border-violet/60 bg-violet/10 px-3 font-medium text-txt hover:bg-violet/20 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet disabled:opacity-40"
        >
          {resuming ? t("resuming") : t("resume")}
        </button>
      </div>
      {error && <p role="alert" className="mt-2 break-words text-red">{error}</p>}
    </section>
  );
}
