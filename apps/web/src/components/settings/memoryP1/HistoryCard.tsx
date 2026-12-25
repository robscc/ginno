"use client";
/**
 * 本人历史多选提炼卡：mem-history-session[data-session-id]，会话级阻断行不可选并说明原因，
 * 「全选可见」只选可提炼的且不超过上限；「提炼所选会话」发 trigger="history"。
 */
import { MemoryNavigation } from "./SourceButtons";
import { useContext, useState } from "react";
import { distillHistory, type DistillResult, type HistorySession } from "@/lib/api/memoryP1";
import { blockerLabel, distillableSessions, distillSummary, errorText, type Lang } from "@/lib/memoryP1Panel";
import { fmt, p1t } from "./strings";
import { btn, card, label } from "./StatusCard";

export interface HistoryCardProps {
  agentId: string;
  sessions: HistorySession[];
  selected: Set<string>;
  cap: number;
  lang: Lang;
  /** 提炼进行中（同 agent 一次一个） */
  busy: boolean;
  readOnly?: boolean;
  onSelectionChange: (next: Set<string>) => void;
  onDistilled: (r: DistillResult) => void;
  onRequestGuard?: () => boolean;
  /** 还有更早的会话可翻页 */
  hasMore?: boolean;
  loadingMore?: boolean;
  onLoadMore?: () => void;
  /** 把一个 Hindsight 会话切到原生记忆（父组件 PATCH /api/sessions/{id}）；只改该会话的模式，不导入、不双写 */
  onSwitchNative?: (sessionId: string, title: string) => Promise<void>;
  /** 已切换为原生的会话（由父面板持有：切换成功后历史分区会重新加载并卸载本卡，本地 state 留不住回执） */
  switched?: ReadonlySet<string>;
  onSwitched?: (sessionId: string) => void;
}

export function HistoryCard({ agentId, readOnly, sessions, selected, cap, lang, busy, onSelectionChange, onDistilled, onRequestGuard, hasMore, loadingMore, onLoadMore, onSwitchNative, switched, onSwitched }: HistoryCardProps) {
  const navigate = useContext(MemoryNavigation);
  const switchedIds = switched ?? new Set<string>();
  const t = p1t(lang);
  const [running, setRunning] = useState(false);
  const [switching, setSwitching] = useState<string | null>(null);
  const [switchError, setSwitchError] = useState<string | null>(null);
  const switchNative = async (sessionId: string, title: string) => {
    if (!onSwitchNative || switching) return;
    setSwitching(sessionId); setSwitchError(null);
    try {
      // 刻意不查 onRequestGuard：父组件切换成功后会刷新历史列表（领新序号），按旧序号判定会把回执丢掉
      await onSwitchNative(sessionId, title);
      onSwitched?.(sessionId);
    } catch (err) {
      setSwitchError(errorText(err, lang));
    } finally {
      setSwitching(null);
    }
  };
  const [result, setResult] = useState<DistillResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const distillable = distillableSessions(sessions);
  const ids = [...selected].filter((id) => distillable.some((s) => s.session_id === id));

  const distill = async () => {
    if (ids.length === 0 || running) return;
    setRunning(true); setError(null);
    try {
      const r = await distillHistory(agentId, ids);
      if (onRequestGuard && !onRequestGuard()) return;
      setResult(r); onDistilled(r);
    } catch (err) {
      if (onRequestGuard && !onRequestGuard()) return;
      setError(errorText(err, lang));
    } finally {
      setRunning(false);
    }
  };

  return (
    <div className={card} data-testid="mem-p1-history" data-selected={ids.length}>
      <h3 className="font-semibold text-txt">{t.historyTitle}</h3>
      <p className={`${label} mt-1`}>{t.historyHint} {fmt(t.selectCap, { n: cap })}</p>
      {sessions.length === 0 ? (
        <p className={`${label} mt-2`} data-testid="mem-history-empty">{t.historyEmpty}</p>
      ) : (
        <ul className="mt-2 flex flex-col gap-1 text-sm text-txt" data-testid="mem-history-list">
          {sessions.map((s) => {
            const blocked = s.capture_blocker !== "" || s.turns === 0;
            const why = s.capture_blocker ? blockerLabel(s.capture_blocker, lang) : s.turns === 0 ? t.blockedRow : "";
            return (
              <li key={s.session_id} data-testid="mem-history-session" data-session-id={s.session_id} data-blocked={blocked}
                className={`flex flex-wrap items-start gap-2 rounded-md border border-line px-2 py-1 ${blocked ? "opacity-70" : ""}`}>
                <input type="checkbox" data-testid="mem-history-check" className="mt-1 h-4 w-4 accent-violet-600" disabled={readOnly || blocked || running || busy}
                  checked={selected.has(s.session_id)}
                  aria-label={`${s.title} (${s.project_slug})`}
                  onChange={(e) => {
                    const next = new Set(selected);
                    if (e.target.checked) { if (next.size < cap) next.add(s.session_id); } else next.delete(s.session_id);
                    onSelectionChange(next);
                  }} />
                <div className="min-w-0 flex-1">
                  <button type="button" data-testid="mem-history-title" className="break-words text-left hover:underline"
                    onClick={() => navigate(() => window.dispatchEvent(new CustomEvent("ginno:open-session", { detail: { id: s.session_id } })))}
                    title={s.session_id}>{s.title || s.session_id}</button>
                  <p className={`${label} break-all`}>
                    <span data-testid="mem-history-turns">{s.turns === null ? "" : fmt(t.turns, { n: s.turns })}</span> · {s.project_slug} · {s.memory_mode}
                    {s.archived ? ` · ${t.archivedTag}` : ""}{why ? ` · ${why}` : ""}
                  </p>
                  {/* Hindsight 边界由用户亲自切换：只改这个会话的记忆模式，项目 Hindsight 设置不动 */}
                  {(s.capture_blocker === "mode_hindsight" || switchedIds.has(s.session_id)) && onSwitchNative && (
                    <div className="mt-1 flex flex-wrap items-center gap-2" data-testid="mem-hindsight-row">
                      {/* 切换后列表刷新，行已变成原生：仍显示「已切换」的回执 */}
                      {switchedIds.has(s.session_id) ? (
                        <span role="status" data-testid="mem-hindsight-switched" className="text-xs text-txt">{t.hindsightSwitched}</span>
                      ) : (
                        <>
                          <button type="button" data-testid="mem-hindsight-switch-native" className={btn} disabled={readOnly || busy || running || switching !== null}
                            onClick={() => void switchNative(s.session_id, s.title)}>{switching === s.session_id ? t.hindsightSwitching : t.hindsightSwitch}</button>
                          <span className={`${label} basis-full`}>{t.hindsightSwitchHint}</span>
                        </>
                      )}
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <button type="button" data-testid="mem-history-select-visible" className={btn} disabled={readOnly || running || busy || distillable.length === 0}
          onClick={() => onSelectionChange(new Set(distillable.map((s) => s.session_id).slice(0, cap)))}>{t.selectVisible}</button>
        <span data-testid="mem-history-selected" className={label}>{fmt(t.selected, { n: ids.length })}</span>
        <button type="button" data-testid="mem-history-distill" data-count={ids.length} className={`${btn} ml-auto`} disabled={readOnly || running || busy || ids.length === 0}
          onClick={() => void distill()}>{running ? t.distilling : t.distill}</button>
      </div>
      {hasMore && onLoadMore && (
        <button type="button" data-testid="mem-history-more" className={`${btn} mt-1`} disabled={loadingMore || busy || running} onClick={onLoadMore}>
          {loadingMore ? t.historyLoading : t.loadMoreHistory}
        </button>
      )}
      {result && <p role="status" data-testid="mem-history-result" data-skipped={result.skipped} data-skipped-sessions={(result.skipped_session_ids ?? []).length} className="mt-2 text-xs text-txt">{distillSummary(result, lang)}</p>}
      {error && <p role="alert" data-testid="mem-history-error" className="mt-2 text-xs text-red-600 night:text-red-400">{error}</p>}
      {switchError && <p role="alert" data-testid="mem-hindsight-switch-error" className="mt-2 text-xs text-red-600 night:text-red-400">{switchError}</p>}
      {distillable.length > cap && <p className={`${label} mt-1`}>{fmt(t.selectCap, { n: cap })}</p>}
    </div>
  );
}
