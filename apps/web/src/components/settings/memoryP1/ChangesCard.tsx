"use client";
/**
 * 变更记录卡（mem-changes，行 data-action）：后台自动保存的记录带「后台自动」标签、落库 / 待审条数、
 * 「查看来源」（回源到原消息）与「撤销」（没撤销过才出）；撤销要确认一次。其余记录保持只读。
 * 键盘：全部原生 button；窄屏 flex-wrap；颜色只用主题 token（暗色自动适配）。
 */
import { MemoryNavigation } from "./SourceButtons";
import { useContext, useEffect, useRef, useState } from "react";
import { getEntrySources, locateSource, type ChangeRecord, type SourceRef } from "@/lib/api/memoryP1";
import {
  canUndoAutoSaved, changeActionLabel, changeAutoSavedText, changeOriginLabel, errorText, formatEpoch, type Lang,
} from "@/lib/memoryP1Panel";
import { useMemoryConfirm } from "./useMemoryConfirm";
import { Compare } from "./MemoryReader";
import { fmt, p1t } from "./strings";
import { btn, card, label } from "./StatusCard";

export interface ChangesCardProps {
  agentId: string;
  changes: ChangeRecord[];
  shares?: boolean;
  hasMore: boolean;
  lang: Lang;
  busy: boolean;
  readOnly?: boolean;
  onLoadMore: () => void;
  /** 撤销一次后台自动保存（父组件发请求并刷新）；change_id 即 auto_saved 记录 id */
  onUndo?: (change: ChangeRecord) => void;
  onError?: (err: unknown) => void;
}

/** 一条 auto_saved 记录的「查看来源」：拉这条记录落库条目的来源并列出可跳转的行 */
function AutoSavedSources({ agentId, change, lang, onError }: { agentId: string; change: ChangeRecord; lang: Lang; onError?: (e: unknown) => void }) {
  const t = p1t(lang);
  const navigate = useContext(MemoryNavigation);
  const [sources, setSources] = useState<SourceRef[] | null>(null);
  const entryId = change.entry_ids?.[0] ?? change.entry_id ?? "";
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;
  useEffect(() => {
    let live = true;
    setSources(null);
    void getEntrySources(agentId, entryId).then((s) => { if (live) setSources(s); }).catch((e) => { if (live) onErrorRef.current?.(e); });
    return () => { live = false; };
  }, [agentId, entryId]);
  if (sources === null) return <p className={`${label} w-full pl-4`} data-testid="mem-change-sources-loading">{t.loadingSources}</p>;
  if (sources.length === 0) return <p className={`${label} w-full pl-4`} data-testid="mem-change-sources-empty">{t.noSources}</p>;
  return (
    <ul className="flex w-full flex-col gap-1 pl-4 text-xs text-txt" data-testid="mem-change-sources">
      {sources.map((ref) => (
        <li key={`${ref.session_id}:${ref.message_id ?? ref.turn_id}`} className="flex flex-wrap items-center gap-2">
          <button type="button" data-testid="mem-source" data-session-id={ref.session_id} data-message-id={ref.message_id ?? undefined}
            className="break-words text-left hover:underline" onClick={() => navigate(() => locateSource(ref))}>
            {`${ref.role === "user" ? t.sourceUser : t.sourceAssistant}：${ref.excerpt}`}
          </button>
          <button type="button" data-testid="mem-source-jump" className={btn} onClick={() => navigate(() => locateSource(ref))}>{t.jump}</button>
        </li>
      ))}
    </ul>
  );
}

export function ChangesCard({ agentId, readOnly, shares, changes, hasMore, lang, busy, onLoadMore, onUndo, onError }: ChangesCardProps) {
  const t = p1t(lang);
  const {ask,modal} = useMemoryConfirm();
  const [showSources, setShowSources] = useState<string | null>(null);
  // 服务端：一条 auto_saved 记录 = 一个落库条目；撤销记录 action=undo_auto_saved、undo_of 指回原记录
  const undone = new Set(changes.filter((c) => c.action === "undo_auto_saved" && c.undo_of).map((c) => c.undo_of as string));
  return (
    <div className={card} data-testid="mem-p1-changes">
      {modal}
      <h3 className="font-semibold text-txt">{shares ? (lang === "zh" ? "分享事件" : "Share events") : t.changesTitle}</h3>
      {changes.length === 0 ? (
        <p className={`${label} mt-2`} data-testid="mem-changes-empty">{t.changesEmpty}</p>
      ) : (
        <ul className="mt-2 flex flex-col gap-1 text-xs text-txt" data-testid="mem-changes">
          {changes.map((c) => {
            const origin = changeOriginLabel(c, lang);
            const isAutoSaved = c.action === "auto_saved";
            const canUndo = onUndo && canUndoAutoSaved(c, changes);
            return (
              <li key={c.id} data-action={c.action} data-entry-id={c.entry_id ?? undefined} data-proposal-id={c.proposal_id ?? undefined}
                data-session-id={c.session_id ?? undefined} data-request-id={c.request_id ?? undefined} data-change-id={c.id}
                data-trigger={c.trigger || undefined} data-run-id={c.run_id || undefined} data-undo-of={c.undo_of ?? undefined}
                data-can-undo={canUndo ? "true" : undefined}
                className="flex flex-wrap items-start gap-2 rounded-lg border border-line p-3">
                <time dateTime={new Date(c.at * 1000).toISOString()} className="font-mono text-muted">{formatEpoch(c.at, lang)}</time>
                <span data-testid="mem-change-action">{changeActionLabel(c.action, lang)}</span>
                {c.target && <span className="text-violet">{lang === "zh" ? ({share:"分享到全局",entry:"私有条目",index:"手写索引"})[c.target] : c.target}</span>}
                {c.session_id && <span>{c.session_id}</span>}
                {c.proposal_id && <span>{c.proposal_id}</span>}
                {origin && <span data-testid="mem-change-origin" className="rounded bg-card2 px-1.5 py-0.5">{origin}</span>}
                {isAutoSaved && <span data-testid="mem-change-auto-counts" data-saved={c.saved_count} data-pending={c.pending_count}>{changeAutoSavedText(c, lang)}</span>}
                {c.action === "undo_auto_saved" && (
                  <span data-testid="mem-change-undo-counts" className="text-muted">{fmt(t.undoDone, { removed: (c.entry_ids ?? []).length })}</span>
                )}
                {!isAutoSaved && <span className="break-all">{c.detail}</span>}
                {c.entry_id && <span className="font-mono text-muted">{c.entry_id}</span>}
                {isAutoSaved && undone.has(c.id) && <span data-testid="mem-change-undone" className="text-muted">{t.changeUndone}</span>}
                {isAutoSaved && (
                  <button type="button" data-testid="mem-change-sources-toggle" aria-expanded={showSources === c.id} className={btn}
                    onClick={() => setShowSources(showSources === c.id ? null : c.id)}>{t.changeSources}</button>
                )}
                {canUndo && (
                  <button type="button" data-testid="mem-change-undo" className={`${btn} text-red-600 night:text-red-400`} disabled={readOnly || busy}
                    onClick={() => ask({label:t.changeUndo,message:t.undoConfirm,proceed:() => onUndo(c)})}>{t.changeUndo}</button>
                )}
                {c.target === "share" ? (typeof c.after === "string" ? (
                  <details className="w-full min-w-0">
                    <summary className="cursor-pointer text-xs text-muted">{lang === "zh" ? "分享时的正文" : "Original shared text"}</summary>
                    <pre className="mt-2 whitespace-pre-wrap break-words font-sans text-sm text-txt">{c.after}</pre>
                  </details>
                ) : <span className="text-xs text-faint">{lang === "zh" ? "此记录没有正文快照" : "No snapshot for this event"}</span>) :
                (c.before != null || c.after != null) && <details className="w-full min-w-0">
                  <summary className="cursor-pointer text-violet">{lang === "zh" ? "查看变更内容" : "View changes"}</summary>
                  {Array.isArray(c.before) && Array.isArray(c.after) ? c.before.map((v,i) => <div key={i}>
                    {(lang === "zh" ? ["前段","后段"] : ["Before index","After index"])[i]}
                    <Compare zh={lang === "zh"} before={v} after={c.after?.[i] ?? ""}/></div>) :
                    <Compare zh={lang === "zh"} before={String(c.before ?? "")} after={String(c.after ?? "")}/>}
                </details>}
                {isAutoSaved && showSources === c.id && <AutoSavedSources agentId={agentId} change={c} lang={lang} onError={onError} />}
              </li>
            );
          })}
        </ul>
      )}
      {hasMore && (
        <button type="button" data-testid="mem-changes-more" className={`${btn} mt-2`} disabled={busy} onClick={onLoadMore}>{t.loadMore}</button>
      )}
    </div>
  );
}
