"use client";

import { useTranslations } from "next-intl";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import styles from "./delegated.module.css";

export type DelegatedStatusTone = "idle" | "busy" | "attention" | "paused" | "ended";

/** Status text + tone for a mandate. The label is the one source of truth for the
 *  list rows, the observe-window top bar and the document title. */
export function delegatedStatus(snapshot: DelegatedSnapshot, t: (key: string) => string) {
  const reason = snapshot.wait_reason;
  const wait = (snapshot.phase === "review" || snapshot.phase === "settling") &&
    (reason === "typing" || reason === "silence" || reason === "receipt") ? reason : null;
  const label = wait ? t(`wait.${wait}`) : t(`phase.${snapshot.phase}`);
  const tone: DelegatedStatusTone = snapshot.phase === "taken" ? "paused"
    : snapshot.phase === "finished" || snapshot.phase === "expired" ? "ended"
    : ["ready", "review", "decision", "unknown", "error"].includes(snapshot.phase) ? "attention"
    : snapshot.phase === "preparing" || snapshot.phase === "running" || !!wait ? "busy" : "idle";
  return { label, tone };
}

export function Status({ snapshot, dot = false, className = "" }: { snapshot: DelegatedSnapshot; dot?: boolean; className?: string }) {
  const t = useTranslations("delegatedChat");
  const { label, tone } = delegatedStatus(snapshot, t as (key: string) => string);
  return <span className={`inline-flex items-center gap-1.5 rounded bg-card2 px-1.5 py-0.5 text-xs text-muted ${className}`}
    role="status" data-delegated-status={tone}>
    {dot && <span aria-hidden className={styles.statusDot} data-tone={tone} />}
    {label}
  </span>;
}
