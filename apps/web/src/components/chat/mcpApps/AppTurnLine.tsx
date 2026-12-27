"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronUp, CircleAlert, CircleCheck, CircleStop, Terminal } from "lucide-react";
import { useTranslations } from "next-intl";
import { toolLabel } from "@/lib/toolLabels";
import { Markdown } from "../Markdown";
import { CopyBubbleButton } from "../stream/CopyBubbleButton";
import { withoutPageReference } from "./pageReference";
import { appTurn, type AppTurnProps } from "./appTurn";
import styles from "./AppTurnLine.module.css";

export function AppTurnLine({ rows, turnId, replyId, liveId, parked, offline }: AppTurnProps) {
  const t = useTranslations("chat.mcpApp.activity");
  const line = useMemo(() => appTurn({ rows, turnId, replyId, liveId, parked, offline }),
    [rows, turnId, replyId, liveId, parked, offline]);
  const [expanded, setExpanded] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const question = useMemo(() => {
    if (!expanded) return "";
    const user = rows.find(row => row.role === "user" && row.turnId === turnId);
    return user?.blocks.flatMap(b => b.kind === "text" ? [withoutPageReference(b.text)] : []).join("\n");
  }, [expanded, rows, turnId]);
  useEffect(() => {
    if (!expanded) return;
    const outside = (e: Event) => {
      if (e.target instanceof Node && !root.current?.contains(e.target)) setExpanded(false);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, [expanded]);
  const phase = line?.phase;
  useEffect(() => setExpanded(false), [phase]);
  if (!line || !phase) return null;
  const busy = ["sending", "working", "streaming", "tool"].includes(phase);
  const warn = ["failed", "offline", "waiting"].includes(phase);
  const Icon = busy ? Terminal : warn ? CircleAlert : phase === "stopped" ? CircleStop : CircleCheck;
  const content = phase === "tool" ? toolLabel(line.text!) : line.text;
  const canExpand = !busy && !!content;
  const summary = content?.split(/\n+/).filter(Boolean);
  const snippet = phase === "streaming" ? summary?.at(-1)?.slice(-90) : summary?.[0];
  const text = snippet?.replace(/^(?:#{1,6}|[-*])\s+/, "").replace(/\*\*|`/g, "");
  const row = <>
    <Icon size={14} aria-hidden className={`shrink-0 ${warn ? "text-amber-500" : "text-violet"}`} />
    <span className="relative h-5 min-w-0 flex-1 overflow-hidden text-left leading-5">
      <span className={styles.roll} key={`${phase}:${line.step ?? ""}`}>
        <span className="shrink-0 text-muted">{t(phase)}</span>
        {text && <span dir="auto" className="truncate text-txt">{text}</span>}
        {busy && <span className={styles.cursor} aria-hidden />}
      </span>
    </span>
  </>;
  return <div ref={root} className="relative mb-1 min-w-0 text-xs" data-app-turn={phase}>
    {canExpand && expanded && <div className="absolute inset-x-0 bottom-full z-20 mb-1 max-h-[38vh] overflow-y-auto overscroll-contain rounded-xl border border-line2 bg-panel p-4 text-sm text-txt shadow-xl"
      data-app-reply="" onKeyDown={event => { if (event.key === "Escape") setExpanded(false); }}>
      <div className="mb-2 flex items-start gap-2 border-b border-line pb-2 text-xs text-muted">
        <p className="selectable min-w-0 flex-1 whitespace-pre-wrap break-words" data-app-query="">{question || t(phase)}</p>
        <CopyBubbleButton blocks={[{ kind: "text", text: content }]} />
      </div>
      <Markdown text={content} />
    </div>}
    {canExpand ? <button type="button" className="flex h-8 w-full items-center gap-2 rounded-md bg-card px-2 hover:bg-card2"
      aria-label={t(expanded ? "collapse" : "expand")} aria-expanded={expanded} onClick={() => setExpanded(!expanded)}
      onKeyDown={event => { if (event.key === "Escape") setExpanded(false); }}>
      {row}{expanded ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
    </button> : <div className="flex h-8 items-center gap-2 rounded-md bg-card px-2">{row}</div>}
    <span className="sr-only" role="status">{t(phase)}{busy ? "" : ` ${text ?? ""}`}</span>
  </div>;
}
