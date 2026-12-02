"use client";

import { useEffect, useId, useState } from "react";
import { Check, ChevronDown, FileText } from "lucide-react";
import { useTranslations } from "next-intl";
import type { CompactionActivity } from "../compactionState";

export function CompactionProgress({ activity, connected, compact = false }: {
  activity: CompactionActivity;
  connected: boolean;
  compact?: boolean;
}) {
  const t = useTranslations("chat");
  const detailsId = useId();
  const [collapsed, setCollapsed] = useState(false);
  const [observedAt] = useState(Date.now);
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!connected) return;
    const tick = () => { if (!document.hidden) setNow(Date.now()); };
    tick();
    const id = window.setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearInterval(id);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [connected, activity.startedAtMs]);

  const writing = activity.stage === "writing";
  const elapsed = Math.max(0, Math.floor((now - (activity.startedAtMs ?? observedAt)) / 1000));
  const time = `${Math.floor(elapsed / 60)}:${String(elapsed % 60).padStart(2, "0")}`;
  const title = !connected ? t("compaction.reconnecting") : t(writing ? "stream.compactWriting" : "stream.compacting");
  const hint = !connected ? t("compaction.reconnectHint")
    : writing ? t("compaction.writingHint")
    : elapsed >= 30 ? t(compact ? "compaction.draftHint" : "compaction.longWaitHint")
    : t("compaction.summarizingHint");
  const labels = [t("compaction.summarizing"), t("compaction.writing")];
  const current = writing ? 1 : 0;
  const minimal = compact || collapsed;

  return (
    <section aria-label={t("compaction.progress")} data-compaction-progress data-stage={connected ? activity.stage : "reconnecting"}
      className={`mb-2 min-w-0 rounded-lg border border-line bg-card ${minimal ? "px-2.5 py-1.5" : "px-3 py-2"}`}>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2">
        <FileText aria-hidden className="size-3.5 shrink-0 text-muted" />
        <div role="status" aria-atomic="true" className="min-w-0 flex-1 break-words text-xs font-medium text-txt">
          {title}
        </div>
        {connected && activity.startedAtMs !== null && elapsed >= 8 && (
          <span className="whitespace-nowrap text-xs tabular-nums text-muted">{t("compaction.elapsed", { time })}</span>
        )}
        {!compact && (
          <button type="button" aria-controls={detailsId} aria-expanded={!collapsed}
            className="inline-flex min-h-7 shrink-0 items-center gap-1 whitespace-nowrap rounded px-1.5 text-xs text-muted hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
            onClick={() => setCollapsed((previous) => !previous)}>
            {t(collapsed ? "compaction.expand" : "compaction.collapse")}
            <ChevronDown aria-hidden className={`size-3 ${collapsed ? "" : "rotate-180"}`} />
          </button>
        )}
      </div>
      <div id={detailsId} hidden={minimal} className="mt-0.5 break-words text-xs leading-relaxed text-muted">{hint}</div>
      {(compact || collapsed) && connected && elapsed >= 30 && !writing && (
        <p className="mt-0.5 break-words text-xs leading-relaxed text-muted">{hint}</p>
      )}
      {connected && (
        <div role="progressbar" aria-label={t("compaction.progress")}
          aria-valuetext={t("compaction.step", { step: current + 1, label: labels[current] })}
          className="mt-2 grid min-w-0 grid-cols-2 gap-2">
          {labels.map((label, index) => {
            const state = index < current ? "complete" : index === current ? "active" : "waiting";
            return (
              <div key={label} aria-hidden="true" className="min-w-0">
                <span data-compaction-track={state} className={`compaction-progress-track ${minimal ? "h-[3px]" : "h-1"}`} />
                {!minimal && (
                  <span className={`mt-1 flex items-center gap-1 break-words text-xs ${state === "active" ? "font-medium text-txt" : "text-muted"}`}>
                    {state === "complete"
                      ? <Check className="size-3 shrink-0" />
                      : <span className={`size-1.5 shrink-0 rounded-full border border-current ${state === "active" ? "bg-current" : ""}`} />}
                    {label}
                  </span>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
