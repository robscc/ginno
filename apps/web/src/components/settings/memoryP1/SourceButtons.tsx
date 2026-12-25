"use client";
/** 来源回源按钮列表（§6/§7）：mem-source[data-session-id][data-message-id]，点击 → locateSource。 */
import { createContext, useContext } from "react";
import { locateSource, type SourceRef } from "@/lib/api/memoryP1";
import type { Lang } from "@/lib/memoryP1Panel";
import { p1t } from "./strings";

export const MemoryNavigation = createContext<(go: () => void) => void>(go => go());

export function SourceButtons({ sources, lang }: { sources: SourceRef[]; lang: Lang }) {
  const t = p1t(lang);
  const navigate = useContext(MemoryNavigation);
  if (sources.length === 0) return <p className="text-xs text-muted" data-testid="mem-source-none">{t.noSources}</p>;
  return (
    <ul className="mt-1 flex flex-col gap-1 text-xs text-txt" data-testid="mem-sources">
      {sources.map((s, i) => (
        <li key={`${s.session_id}:${s.turn_id}:${s.message_id ?? ""}:${i}`} className="flex flex-wrap items-start gap-2">
          <button type="button" data-testid="mem-source" data-session-id={s.session_id} data-message-id={s.message_id ?? ""}
            data-turn-id={s.turn_id} data-role={s.role} className="inline-flex min-h-8 max-w-full items-start gap-1.5 rounded-md border border-line2 px-2 py-1 text-left text-xs text-txt hover:bg-card2"
            disabled={!s.session_id} onClick={() => navigate(() => locateSource(s))} title={t.jump}>
            <span className="font-mono text-muted">{s.role === "user" ? t.sourceUser : t.sourceAssistant}</span>
            <span className="min-w-0 break-words">{s.excerpt}<small className="block text-muted">{s.session_id}</small></span>
          </button>
        </li>
      ))}
    </ul>
  );
}

export function SourceToggle({ count, lang, onToggle, open }: { count: number; lang: Lang; onToggle: () => void; open: boolean }) {
  const t = p1t(lang);
  return (
    <button type="button" data-testid="mem-sources-toggle" aria-expanded={open} className="inline-flex min-h-8 items-center rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2"
      onClick={onToggle}>{open ? t.hideSources : count > 0 ? `${t.showSources} (${count})` : t.showSources}</button>
  );
}
