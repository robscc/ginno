"use client";

import { useEffect, useId, useRef, useState } from "react";
import { Check, ChevronRight, Copy, Ellipsis, Globe, Loader2, Monitor } from "lucide-react";
import { useTranslations } from "next-intl";
import styles from "./SessionActions.module.css";
import type { SessionUsage } from "@/lib/types";
import { ComputerAccessLink } from "./stream/ComputerAccess";
import { BrowserAccessLink } from "./stream/BrowserAccess";
import { DistillMenu, type DistillKind } from "./DistillMenu";
import { TopBarFuncButton } from "../shell/TopBarFuncButton";

function CopyId({ sessionId }: { sessionId: string }) {
  const tr = useTranslations("shell.topbar");
  const [status, setStatus] = useState<"idle" | "copied" | "failed">("idle");
  useEffect(() => {
    if (status !== "copied") return;
    const timer = window.setTimeout(() => setStatus("idle"), 1600);
    return () => window.clearTimeout(timer);
  }, [status]);
  const copied = status === "copied";
  const Icon = copied ? Check : Copy;
  return <>
    <button type="button" title={tr("idChipTitle", { id: sessionId })} className={styles.copy}
      aria-label={`${tr("copyId")} #${sessionId.slice(0, 8)}`} onClick={async () => {
        try { await navigator.clipboard.writeText(sessionId); setStatus("copied"); }
        catch { setStatus("failed"); }
      }}>
      <Icon size={16} aria-hidden className={copied ? "text-green" : "text-muted"} />
      <span aria-live="polite">{copied ? tr("copied") : tr("copyId")}</span>
      <code className="ml-auto text-meta text-muted">#{sessionId.slice(0, 8)}</code>
    </button>
    {status === "failed" && <div className="px-3 py-1 text-meta text-muted" role="alert">
      {tr("copyFailed")}<code className="block select-all break-all text-txt">{sessionId}</code>
    </div>}
  </>;
}

function UsageDetails({ usage }: { usage: SessionUsage }) {
  const tr = useTranslations("shell.topbar");
  const cache = usage.cache_read_tokens ?? 0;
  const rate = usage.input_tokens > 0 ? Math.round(cache / usage.input_tokens * 100) : null;
  return <section className={styles.usage}>
    <h3 className="text-body font-medium">{tr("usageHeading")}</h3>
    <dl>
      <dt>{tr("usageIn")}</dt><dd>{usage.input_tokens.toLocaleString()}</dd>
      <dt>{tr("usageCache")}</dt><dd>{cache.toLocaleString()}
        {rate !== null && <span className={styles.rate} title={tr("cacheRate")}>{rate}%</span>}
      </dd>
      <dt>{tr("usageOut")}</dt><dd>{usage.output_tokens.toLocaleString()}</dd>
      <dt>{tr("usageCalls")}</dt><dd>{usage.calls.toLocaleString()}</dd>
    </dl>
  </section>;
}

export function SessionActions({ sessionId, usage, busy, access, onDistill }: {
  sessionId: string;
  usage?: SessionUsage | null;
  busy: boolean;
  access: boolean;
  onDistill?: (kind: DistillKind) => void;
}) {
  const tr = useTranslations("shell");
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => { setOpen(false); }, [sessionId]);
  const close = () => {
    setOpen(false);
    root.current?.querySelector("button")?.focus({ preventScroll: true });
  };
  useEffect(() => {
    if (!open) return;
    const outside = (e: Event) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, [open]);
  return (
    <div ref={root} className="relative" onKeyDown={e => {
      if (open && e.key === "Escape" && !e.nativeEvent.isComposing) {
        e.preventDefault();
        e.stopPropagation();
        close();
      }
    }}>
      <TopBarFuncButton controls={id} title={tr("topbar.actions")} open={open} onClick={() => setOpen(!open)}>
        {busy ? <Loader2 size={16} className="animate-spin" /> : <Ellipsis size={16} />}
      </TopBarFuncButton>
      {open && <div id={id} role="group" aria-label={tr("topbar.actions")}
        className={styles.panel}>
        {access && <>
          <div className={styles.access}><Monitor size={16} aria-hidden />
            <ComputerAccessLink sid={sessionId} beforeOpen={close} /><ChevronRight size={14} aria-hidden /></div>
          <div className={styles.access}><Globe size={16} aria-hidden />
            <BrowserAccessLink sid={sessionId} beforeOpen={close} /><ChevronRight size={14} aria-hidden /></div>
        </>}
        {onDistill && <div className={styles.distill}>
          <DistillMenu inline busy={busy} onPick={kind => { close(); onDistill(kind); }} />
        </div>}
        <CopyId key={sessionId} sessionId={sessionId} />
        {usage && usage.calls > 0 && <UsageDetails usage={usage} />}
      </div>}
    </div>
  );
}
