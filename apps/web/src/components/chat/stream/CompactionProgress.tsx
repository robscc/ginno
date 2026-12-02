"use client";

import { useEffect, useId, useState, type CSSProperties } from "react";
import { Check, ChevronDown, FileText } from "lucide-react";
import { useTranslations } from "next-intl";
import { compactionPercent, COMPACTION_WRITING_PERCENT, type CompactionActivity } from "../compactionState";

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
  const percent = connected ? compactionPercent(activity, now) : null;
  const estimateLabel = percent === null ? null : t("compaction.estimatedPercent", { percent });
  const stepLabel = t("compaction.step", { step: current + 1, label: labels[current] });
  const trackLayout = percent === null ? undefined : {
    gridTemplateColumns: `minmax(0, ${COMPACTION_WRITING_PERCENT}fr) minmax(0, ${100 - COMPACTION_WRITING_PERCENT}fr)`,
  };
  const minimal = compact || collapsed;
  const toggleLabel = t(collapsed ? "compaction.expand" : "compaction.collapse");
  const progress = connected && (
    <div role="progressbar" aria-label={t("compaction.progress")}
      aria-valuenow={percent ?? undefined}
      aria-valuetext={estimateLabel ? `${stepLabel} · ${estimateLabel}` : stepLabel}
      className={`min-w-0 ${collapsed ? "w-12 shrink-0 sm:w-20" : "mt-2"}`}>
      <div aria-hidden className={`grid grid-cols-2 ${collapsed || percent !== null ? "gap-1" : "gap-2"}`} style={trackLayout}>
        {labels.map((label, index) => {
          const state = index < current ? "complete" : index === current ? "active" : "waiting";
          const fill = percent !== null && index === 0 && !writing ? percent / COMPACTION_WRITING_PERCENT : null;
          return <span key={label} data-compaction-track={state} data-estimated={fill !== null || undefined}
            style={fill !== null ? { "--compaction-fill": fill } as CSSProperties : undefined}
            className={`compaction-progress-track ${minimal ? "h-[3px]" : "h-1"}`} />;
        })}
      </div>
      {!minimal && (
        <div aria-hidden className={`mt-1 gap-2 ${percent === null ? "grid grid-cols-2" : "flex justify-between"}`}>
          {labels.map((label, index) => (
            <span key={label} className={`flex items-center gap-1 break-words text-xs ${index === current ? "font-medium text-txt" : "text-muted"}`}>
              {index < current ? <Check className="size-3 shrink-0" />
                : <span className={`size-1.5 shrink-0 rounded-full border border-current ${index === current ? "bg-current" : ""}`} />}
              {label}
            </span>
          ))}
        </div>
      )}
    </div>
  );
  const padding = collapsed ? "px-2 py-0.5" : compact ? "px-2.5 py-1.5" : "px-3 py-2";

  return (
    <section aria-label={t("compaction.progress")} data-compaction-progress data-stage={connected ? activity.stage : "reconnecting"}
      className={`mb-2 min-w-0 rounded-lg border border-line bg-card ${padding}`}>
      <div className={`flex min-w-0 items-center gap-x-2 ${collapsed ? "" : "flex-wrap"}`}>
        <FileText aria-hidden className="size-3.5 shrink-0 text-muted" />
        <div role="status" aria-atomic="true"
          className={`min-w-0 flex-1 text-xs font-medium text-txt ${collapsed ? "truncate" : "break-words"}`}>
          {title}
        </div>
        {collapsed && progress}
        {estimateLabel && <span className="whitespace-nowrap text-xs font-medium tabular-nums text-txt">{estimateLabel}</span>}
        {connected && activity.startedAtMs !== null && (collapsed || elapsed >= 8) && (
          <span className="whitespace-nowrap text-xs tabular-nums text-muted">{t("compaction.elapsed", { time })}</span>
        )}
        {!compact && (
          <button type="button" aria-controls={detailsId} aria-expanded={!collapsed} aria-label={toggleLabel} title={toggleLabel}
            className={`inline-flex shrink-0 items-center justify-center whitespace-nowrap rounded text-xs text-muted hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet ${collapsed ? "size-6" : "min-h-7 gap-1 px-1.5"}`}
            onClick={() => setCollapsed((previous) => !previous)}>
            {!collapsed && toggleLabel}
            <ChevronDown aria-hidden className={`size-3 ${collapsed ? "" : "rotate-180"}`} />
          </button>
        )}
      </div>
      <div id={detailsId} hidden={collapsed}>
        {(!compact || (connected && elapsed >= 30 && !writing)) && (
          <div className="mt-0.5 break-words text-xs leading-relaxed text-muted">{hint}</div>
        )}
        {!collapsed && progress}
      </div>
    </section>
  );
}
