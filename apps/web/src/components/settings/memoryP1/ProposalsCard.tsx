"use client";
/**
 * 提案审核卡：去重（duplicate 不进待审）、冲突 / 纠正（必须人工 review：取代 / 拒绝 / 合并）、新记忆（接受 / 拒绝 / 合并）。
 * - 正文可改写（accept/merge/supersede 用改写后的 text）。
 * - merge / supersede 的目标：related_entry_ids 有则下拉选；没有则手填条目 id。
 * - 409 memory_changed：提示版本差异，出现「强制」勾选；勾选后同一动作以 force:true 重发。
 * 纯展示 + 回调：请求由 MemoryP1Panel 发。
 */
import { useEffect, useState } from "react";
import type { Proposal, ProposalAction } from "@/lib/api/memoryP1";
import { factKindLabel, proposalButtons, proposalKindLabel, triggerLabel, type Lang } from "@/lib/memoryP1Panel";
import { useMemoryConfirm } from "./useMemoryConfirm";
import { SourceButtons } from "./SourceButtons";
import { fmt, p1t } from "./strings";
import { btn, card, label } from "./StatusCard";

const quiet = "min-h-7 rounded-md px-2 text-xs text-muted hover:bg-card2 hover:text-txt disabled:opacity-50";
const primaryButton = "min-h-7 rounded-md bg-violet-600 px-3 text-xs font-medium text-white hover:bg-violet-700 disabled:opacity-50";

export interface ReviewCall { proposal: Proposal; action: ProposalAction; body: { text?: string; merge_into?: string; force?: boolean } }
export interface ProposalCardProps {
  proposals: Proposal[];
  completed?: string;
  onDirty?: (dirty:boolean) => void;
  lang: Lang;
  busy: boolean;
  /** 该提案上次 review 撞到 409 memory_changed：显示强制勾选 */
  stale: { proposalId: string; currentRevision: number } | null;
  onReview: (call: ReviewCall) => void;
}

export function ProposalsCard({ proposals, lang, busy, stale, onReview, completed, onDirty }: ProposalCardProps) {
  const t = p1t(lang);
  const [texts, setTexts] = useState<Record<string, string>>({});
  const [targets, setTargets] = useState<Record<string, string>>({});
  const {ask,modal} = useMemoryConfirm();
  const [force, setForce] = useState(false);
  const input = "w-full rounded border border-line2 bg-card2 px-2 py-1 text-sm text-txt disabled:opacity-50";

  const resetText = (id: string) => setTexts(prev => { const next = { ...prev }; delete next[id]; return next; });
  const resetTarget = (id: string) => setTargets(prev => { const next = { ...prev }; delete next[id]; return next; });

  useEffect(() => {
    if (completed) {
      resetText(completed);
      resetTarget(completed);
    }
  }, [completed]);
  useEffect(() => {setForce(false);}, [stale]);
  const modified = Array.from(new Set([...Object.keys(texts), ...Object.keys(targets)])).filter(id => {
    const p = proposals.find(row => row.id === id);
    return !p || (texts[id] !== undefined && texts[id] !== p.text) || (targets[id] !== undefined && targets[id] !== (p.related_entry_ids[0] ?? ""));
  });
  const dirty = modified.length > 0;
  useEffect(() => {onDirty?.(dirty);}, [dirty,onDirty]);
  const missing = modified.filter(id => !proposals.some(p => p.id === id));
  if (!dirty && proposals.length === 0) return (
    <div className={card} data-testid="mem-p1-proposals"><h3 className="font-semibold text-txt">{t.proposalsTitle}</h3><p className={`${label} mt-2`}>{t.proposalsEmpty}</p></div>
  );

  const act = (p: Proposal, action: ProposalAction) => {
    const text = (texts[p.id] ?? p.text).trim();
    const needsTarget = action === "merge" || action === "supersede";
    const merge_into = (targets[p.id] ?? p.related_entry_ids[0] ?? "").trim();
    if ((action !== "reject" && !text) || (needsTarget && !merge_into)) return;
    const override = stale?.proposalId === p.id && force;
    const proceed = () => {
      setForce(false);
      onReview({proposal:p, action, body:{text:action === "reject" ? undefined : text, merge_into:needsTarget ? merge_into : undefined, force:override}});
    };
    if (override || action === "reject") {
      const message = override ? t.confirmOverride
        : t.confirmReject;
      ask({label:t[action],message,proceed});
    } else proceed();
  };

  return (
    <div className={card} data-testid="mem-p1-proposals">
      <h3 className="font-semibold text-txt">{t.proposalsTitle} <span className="ml-1 rounded-full bg-card2 px-2 py-0.5 text-xs font-medium tabular-nums text-muted">{proposals.length}</span></h3>
      {modal}
      {missing.map(id => <div role="alert" key={id}>
        {t.proposalGone}
        <pre className="whitespace-pre-wrap">{texts[id]} {targets[id]}</pre>
        <button type="button" className={btn} onClick={() => {
          const a = {...texts}, b = {...targets}; delete a[id]; delete b[id]; setTexts(a); setTargets(b);
        }}>{t.discardEdits}</button></div>)}
      <ul className="mt-2 divide-y divide-line">
        {proposals.map((p) => {
          const actions = proposalButtons(p.kind);
          const isStale = stale?.proposalId === p.id;
          const editing = texts[p.id] !== undefined;
          const optionalMerge = p.kind === "new";
          const needsTarget = actions.includes("supersede") || targets[p.id] !== undefined;
          const chosen = targets[p.id] ?? p.related_entry_ids[0] ?? "";
          const text = texts[p.id] ?? p.text;
          return (
            <li key={p.id} data-testid="mem-proposal" data-kind={p.kind} data-proposal-id={p.id} data-fact-kind={p.fact_kind} data-trigger={p.trigger}
              className="flex flex-wrap items-center gap-x-1 gap-y-1.5 py-2 text-sm text-txt">
              <div className="min-w-0 flex-[1_1_12rem] pr-2 space-y-1.5 [overflow-wrap:anywhere]">
                {!optionalMerge && (
                  <span data-testid="mem-proposal-kind" className="rounded bg-amber-500/10 px-1.5 py-0.5 text-xs font-medium text-amber-700 night:text-amber-400">
                    {proposalKindLabel(p.kind, lang)}
                  </span>
                )}
                {isStale && (
                  <p role="alert" className="text-xs text-amber-700 night:text-amber-400" data-testid="mem-proposal-stale">
                    {fmt(t.staleHint, { base: p.base_revision, current: stale?.currentRevision ?? "" })}
                  </p>
                )}
                {editing ? (
                  <textarea data-testid="mem-proposal-text" aria-label={t.editText} className={`${input} block leading-relaxed`} rows={3} maxLength={4000} disabled={busy}
                    value={text} onChange={(e) => setTexts({ ...texts, [p.id]: e.target.value })} />
                ) : (
                  <p className="whitespace-pre-wrap leading-relaxed [overflow-wrap:anywhere]">{text}</p>
                )}
                {needsTarget && (
                  <label className="flex flex-wrap items-center gap-2 text-xs text-muted">
                    <span>{t.targetEntry}</span>
                    <input data-testid="mem-proposal-target" aria-label={t.targetEntry} className={`${input} min-w-0 flex-[1_1_10rem] font-mono text-xs`} list={`mem-targets-${p.id}`} disabled={busy}
                      value={chosen} onChange={(e) => setTargets({ ...targets, [p.id]: e.target.value })} />
                    <datalist id={`mem-targets-${p.id}`}>{p.related_entry_ids.map((id) => <option key={id} value={id} />)}</datalist>
                  </label>
                )}
                {isStale && (
                  <label className="flex items-center gap-2 text-xs text-txt">
                    <input type="checkbox" data-testid="mem-proposal-force" className="h-4 w-4 accent-violet-600" disabled={busy} checked={force} onChange={(e) => setForce(e.target.checked)} />{t.force}
                  </label>
                )}
              </div>
              <div className="ml-auto flex flex-wrap items-center justify-end gap-1">
                {actions.filter(a => a !== (needsTarget ? "accept" : "merge")).reverse().map((a) => {
                  const disabled = busy || (a !== "reject" && !text.trim()) || ((a === "merge" || a === "supersede") && !chosen.trim());
                  const primary = a === "accept" || (a === "merge" && optionalMerge);
                  return (
                    <button key={a} type="button" data-testid={`mem-proposal-${a}`} data-proposal-id={p.id}
                      aria-label={t[a]} className={primary ? primaryButton : a === "reject" ? `${quiet} hover:text-red-600` : btn} disabled={disabled}
                      onClick={() => act(p, a)}>{a === "accept" ? t.acceptShort : t[a]}</button>
                  );
                })}
              </div>
              <details className="group text-xs text-muted open:w-full">
                <summary data-testid="mem-proposal-details" title={t.proposalDetails}
                  className="ml-auto flex h-7 w-8 cursor-pointer list-none items-center justify-center rounded-md hover:bg-card2 hover:text-txt group-open:bg-card2 [&::-webkit-details-marker]:hidden">
                  <span aria-hidden="true" className="pb-1 text-lg leading-none">…</span>
                  <span className="sr-only">{t.proposalDetails}</span>
                </summary>
                <div className="space-y-1 rounded-lg bg-card2 p-2 [overflow-wrap:anywhere]">
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                    <button type="button" data-testid="mem-proposal-edit" className={btn} disabled={busy} aria-expanded={editing}
                      onClick={() => editing ? resetText(p.id) : setTexts({ ...texts, [p.id]: p.text })}>
                      {editing ? t.cancelEdit : t.editProposal}
                    </button>
                    {optionalMerge && (
                      <button type="button" data-testid="mem-proposal-toggle-merge" className={btn} disabled={busy} aria-expanded={needsTarget}
                        onClick={() => needsTarget ? resetTarget(p.id) : setTargets({ ...targets, [p.id]: chosen })}>
                        {needsTarget ? t.cancelMerge : t.openMerge}
                      </button>
                    )}
                    {optionalMerge && <span data-testid="mem-proposal-kind">{proposalKindLabel(p.kind, lang)}</span>}
                    <span>{factKindLabel(p.fact_kind, lang)}</span>
                    <span>{triggerLabel(p.trigger, lang)}</span>
                    <span>{t.conf}{t.separator}{Math.round(p.confidence * 100)}%</span>
                    {!!p.sources.length && <span>{fmt(t.sourceCount, { n: p.sources.length })}</span>}
                  </div>
                  <SourceButtons sources={p.sources} lang={lang} />
                  {p.related_entry_ids.length > 0 && (
                    <p data-testid="mem-proposal-related">{t.relatedTitle}{t.separator}{p.related_entry_ids.join(", ")}</p>
                  )}
                  <p className="font-mono" data-testid="mem-proposal-id">{p.id}</p>
                </div>
              </details>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
