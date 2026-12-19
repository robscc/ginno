"use client";
/** 变更记录卡（mem-changes，行 data-action）：只读 + 「加载更多」游标翻页。 */
import type { ChangeRecord } from "@/lib/api/memoryP1";
import { changeActionLabel, formatEpoch, type Lang } from "@/lib/memoryP1Panel";
import { p1t } from "./strings";
import { btn, card, label } from "./StatusCard";

export function ChangesCard({ changes, hasMore, lang, busy, onLoadMore }: {
  changes: ChangeRecord[]; hasMore: boolean; lang: Lang; busy: boolean; onLoadMore: () => void;
}) {
  const t = p1t(lang);
  return (
    <div className={card} data-testid="mem-p1-changes">
      <h3 className="font-semibold text-txt">{t.changesTitle}</h3>
      {changes.length === 0 ? (
        <p className={`${label} mt-2`} data-testid="mem-changes-empty">{t.changesEmpty}</p>
      ) : (
        <ul className="mt-2 flex flex-col gap-1 text-xs text-txt" data-testid="mem-changes">
          {changes.map((c) => (
            <li key={c.id} data-action={c.action} data-entry-id={c.entry_id ?? undefined} data-proposal-id={c.proposal_id ?? undefined}
              data-session-id={c.session_id ?? undefined} data-request-id={c.request_id ?? undefined} className="flex flex-wrap gap-2">
              <time dateTime={new Date(c.at * 1000).toISOString()} className="font-mono text-muted">{formatEpoch(c.at, lang)}</time>
              <span data-testid="mem-change-action">{changeActionLabel(c.action, lang)}</span>
              <span className="break-all">{c.detail}</span>
              {c.entry_id && <span className="font-mono text-muted">{c.entry_id}</span>}
            </li>
          ))}
        </ul>
      )}
      {hasMore && (
        <button type="button" data-testid="mem-changes-more" className={`${btn} mt-2`} disabled={busy} onClick={onLoadMore}>{t.loadMore}</button>
      )}
    </div>
  );
}
