"use client";
/**
 * 既有条目行上的 P1 元信息：状态 / 类别 / 不生效原因、归档与恢复（If-Match revision）、来源回源。
 * 条目列表接口若未附带 P1 字段，按 core `fact_of` 规则视为 kind:"fact" state:"effective"。
 */
import { useRef, useState } from "react";
import { getEntrySources, setFactState, factOfEntry, type MemoryEntryP1, type SourceRef } from "@/lib/api/memoryP1";
import { factKindLabel, factStateLabel, ineffectiveReasonLabel, type Lang } from "@/lib/memoryP1Panel";
import { SourceButtons, SourceToggle } from "./SourceButtons";
import { p1t } from "./strings";

export interface EntryP1MetaProps {
  agentId: string;
  entry: MemoryEntryP1;
  listRevision?: number;
  lang: Lang;
  busy: boolean;
  /** 归档 / 恢复成功后回调（父组件刷新条目与状态） */
  onChanged: () => void;
  onError: (err: unknown) => void;
}

export function EntryP1Meta({ agentId, entry, listRevision, lang, busy, onChanged, onError }: EntryP1MetaProps) {
  const t = p1t(lang);
  const fact = factOfEntry(entry);
  const [open, setOpen] = useState(false);
  const [sources, setSources] = useState<SourceRef[] | null>(null);
  const [failed, setFailed] = useState(false);
  const seq = useRef(0);
  const label = "text-xs text-muted";

  const toggle = async (next = !open) => {
    setOpen(next);
    if (!next || sources) return;
    const token = ++seq.current;
    setFailed(false);
    try {
      const s = await getEntrySources(agentId, entry.id);
      if (token === seq.current) setSources(s);
    } catch {
      if (token === seq.current) setFailed(true);
    }
  };

  const flip = async () => {
    if (listRevision === undefined) return;
    try {
      await setFactState(agentId, entry.id, fact.state === "archived" ? "effective" : "archived", listRevision);
      onChanged();
    } catch (err) { onError(err); }
  };

  return (
    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs" data-testid="mem-fact-meta" data-fact-id={entry.id} data-state={fact.state} data-kind={fact.kind}>
      <span data-testid="mem-fact-state" data-state={fact.state} className={`rounded px-2 py-0.5 ${fact.state === "effective" ? "bg-card2 text-txt" : "text-amber-700 night:text-amber-400"}`}>
        {t.entryState}{t.separator}{factStateLabel(fact.state, lang)}
      </span>
      <span className={label}>{t.entryKind}{t.separator}{factKindLabel(fact.kind, lang)}</span>
      {fact.reason && (
        <span data-testid="mem-fact-reason" data-reason={fact.reason} className="text-amber-700 night:text-amber-400">
          {ineffectiveReasonLabel(fact.reason, lang)}{fact.reason_ref ? ` → ${fact.reason_ref}` : ""}
        </span>
      )}
      {!entry.legacy && (
        <button type="button" data-testid={fact.state === "archived" ? "mem-entry-restore" : "mem-entry-archive"} className="underline text-txt disabled:opacity-50"
          disabled={busy || fact.state === "superseded" || fact.state === "conflict" || listRevision === undefined} onClick={() => void flip()}>
          {fact.state === "archived" ? t.entryRestore : t.entryArchive}
        </button>
      )}
      <SourceToggle count={fact.sources.length} lang={lang} onToggle={() => void toggle()} open={open} />
      {open && (
        <div className="w-full">
          {failed ? (
            <p role="alert" className="text-xs text-red-600 night:text-red-400" data-testid="mem-sources-failed">
              {t.sourcesFailed} <button type="button" className="underline" onClick={() => { void toggle(true); }}>{t.retry}</button></p>
          ) : sources === null ? (
            <p role="status" className={label}>{t.loadingSources}</p>
          ) : <SourceButtons sources={sources} lang={lang} />}
        </div>
      )}
    </div>
  );
}
