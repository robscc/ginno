"use client";

import { useEffect, useId, useRef, useState } from "react";
import { Ellipsis, Loader2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { fmtTokens } from "@/lib/format";
import type { SessionUsage } from "@/lib/types";
import { ComputerAccessLink } from "./stream/ComputerAccess";
import { BrowserAccessLink } from "./stream/BrowserAccess";
import { DistillMenu, type DistillKind } from "./DistillMenu";
import { TopBarFuncButton } from "../shell/TopBarFuncButton";

/** Click-to-copy session uuid chip — same shape as the per-turn trace chip on
 * chat bubbles. The full id is what you grep the sidecar logs for
 * (`session=...`); we show a short prefix to keep the bar tidy. */
function SessionIdChip({ sessionId }: { sessionId?: string }) {
  const tr = useTranslations("shell");
  const [copied, setCopied] = useState(false);
  if (!sessionId) return null;
  const short = sessionId.slice(0, 8);
  return (
    <button
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(sessionId);
          setCopied(true);
          setTimeout(() => setCopied(false), 1200);
        } catch {
          /* clipboard unavailable */
        }
      }}
      title={tr("topbar.idChipTitle", { id: sessionId })}
      className="min-h-ui-action shrink-0 [@media(pointer:coarse)]:min-w-ui-touch whitespace-nowrap rounded border border-line2 px-1 py-px font-mono text-label text-muted transition-colors hover:border-violet/50 hover:text-txt [@media(pointer:coarse)]:min-h-ui-touch"
    >
      {copied ? tr("topbar.copied") : `#${short}`}
    </button>
  );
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
        className="absolute right-0 top-full z-50 mt-1 max-h-[60vh] w-64 max-w-[calc(100vw-2rem)] overflow-y-auto rounded-lg border border-line bg-card p-2 text-body text-txt shadow-xl">
        {access && <div className="flex flex-col items-stretch [&>button]:min-h-ui-control [&>button]:text-left [&>button]:hover:bg-card2 [@media(pointer:coarse)]:[&>button]:min-h-ui-touch">
          <ComputerAccessLink sid={sessionId} beforeOpen={close} />
          <BrowserAccessLink sid={sessionId} beforeOpen={close} />
        </div>}
        {onDistill && <DistillMenu inline busy={busy} onPick={kind => { close(); onDistill(kind); }} />}
        <div className="flex flex-wrap items-center justify-between gap-1 border-t border-line pt-1 text-meta text-muted">
          {tr("topbar.copyId")} <SessionIdChip sessionId={sessionId} />
        </div>
        {usage && usage.calls > 0 && <div className="mt-2 border-t border-line pt-2 font-mono text-meta" title={tr("topbar.usageTitle", {
          input: fmtTokens(usage.input_tokens), cache: fmtTokens(usage.cache_read_tokens),
          output: fmtTokens(usage.output_tokens), calls: usage.calls,
        })}>
          {(() => {
            const hit = usage.input_tokens > 0
              ? Math.round((usage.cache_read_tokens / usage.input_tokens) * 100)
              : 0;
            const row = "flex items-center justify-between py-0.5";
            return (
              <>
                <div className="mb-1 text-label uppercase tracking-wide text-muted">
                  {tr("topbar.usageHeading")}
                </div>
                <div className={row}>
                  <span className="text-muted">{tr("topbar.usageIn")}</span>
                  <span>{usage.input_tokens.toLocaleString()}</span>
                </div>
                <div className={row}>
                  <span className="text-muted">{tr("topbar.usageCache")}</span>
                  <span>
                    {usage.cache_read_tokens.toLocaleString()} · {hit}%
                  </span>
                </div>
                <div className={row}>
                  <span className="text-muted">{tr("topbar.usageOut")}</span>
                  <span>{usage.output_tokens.toLocaleString()}</span>
                </div>
                <div className={`${row} border-t border-line2/50 mt-1 pt-1`}>
                  <span className="text-muted">{tr("topbar.usageCalls")}</span>
                  <span>{usage.calls.toLocaleString()}</span>
                </div>
              </>
            );
          })()}
        </div>}
      </div>}
    </div>
  );
}
