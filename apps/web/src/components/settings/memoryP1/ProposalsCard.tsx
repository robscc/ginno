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
import { factKindLabel, proposalButtons, proposalKindLabel, type Lang } from "@/lib/memoryP1Panel";
import { useMemoryConfirm } from "./useMemoryConfirm";
import { SourceButtons } from "./SourceButtons";
import { fmt, p1t } from "./strings";
import { btn, card, label } from "./StatusCard";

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

  useEffect(() => {
    if (completed) {
      setTexts(prev => {const values = {...prev}; delete values[completed]; return values;});
      setTargets(prev => {const values = {...prev}; delete values[completed]; return values;});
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
    const merge_into = targets[p.id] ?? p.related_entry_ids[0] ?? "";
    if ((action !== "reject" && !text) || (needsTarget && !merge_into)) return;
    const override = stale?.proposalId === p.id && force;
    const proceed = () => {
      setForce(false);
      onReview({proposal:p, action, body:{text:action === "reject" ? undefined : text, merge_into:needsTarget ? merge_into : undefined, force:override}});
    };
    if (override || action === "reject") {
      const message = override ? (lang === "zh" ? "已重新核对当前记忆？继续操作会跳过版本检查。" : "Reviewed current memory? Continuing skips the revision check.")
        : (lang === "zh" ? "拒绝提案并放弃对它的修改？" : "Reject proposal and discard its edits?");
      ask({label:t[action],message,proceed});
    } else proceed();
  };

  return (
    <div className={card} data-testid="mem-p1-proposals">
      <h3 className="font-semibold text-txt">{t.proposalsTitle} <span className={label}>({proposals.length})</span></h3>
      {modal}
      {missing.map(id => <div role="alert" key={id}>
        {lang === "zh" ? "提案已不在待审列表，请保留所需修改" : "Proposal no longer pending. Copy any edits you need."}
        <pre className="whitespace-pre-wrap">{texts[id]} {targets[id]}</pre>
        <button type="button" className={btn} onClick={() => {
          const a = {...texts}, b = {...targets}; delete a[id]; delete b[id]; setTexts(a); setTargets(b);
        }}>{lang === "zh" ? "放弃修改" : "Discard edits"}</button></div>)}
      <ul className="mt-2 flex flex-col gap-3">
        {proposals.map((p) => {
          const actions = proposalButtons(p.kind);
          const isStale = stale?.proposalId === p.id;
          const needsTarget = actions.includes("merge") || actions.includes("supersede");
          const chosen = targets[p.id] ?? p.related_entry_ids[0] ?? "";
          const text = texts[p.id] ?? p.text;
          return (
            <li key={p.id} data-testid="mem-proposal" data-kind={p.kind} data-proposal-id={p.id} data-fact-kind={p.fact_kind} data-trigger={p.trigger}
              className="rounded-lg border border-line bg-card2 p-3 text-sm text-txt">
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span data-testid="mem-proposal-kind" className={`rounded px-2 py-0.5 ${p.kind === "conflict" || p.kind === "correction" ? "text-amber-700 night:text-amber-400" : "text-muted"}`}>{proposalKindLabel(p.kind, lang)}</span>
                <span className={label}>{t.pkind}{t.separator}{factKindLabel(p.fact_kind, lang)}</span>
                <span className={label}>{t.pfrom}{t.separator}{p.trigger}</span>
                <span className={label}>{t.conf}{t.separator}{Math.round(p.confidence * 100)}%</span>
                <span className="font-mono text-muted" data-testid="mem-proposal-id">{p.id}</span>
              </div>
              {p.related_entry_ids.length > 0 && (
                <p className={`${label} mt-1`} data-testid="mem-proposal-related">{t.relatedTitle}{t.separator}{p.related_entry_ids.join(", ")}</p>
              )}
              {isStale && (
                <p role="alert" className="mt-2 text-xs text-amber-700 night:text-amber-400" data-testid="mem-proposal-stale">
                  {fmt(t.staleHint, { base: p.base_revision, current: stale?.currentRevision ?? "" })}
                </p>
              )}
              <label className="mt-2 flex flex-col gap-1">
                <span>{t.editText}</span>
                <textarea data-testid="mem-proposal-text" aria-label={t.editText} className={input} rows={3} maxLength={4000} disabled={busy}
                  value={text} onChange={(e) => setTexts({ ...texts, [p.id]: e.target.value })} />
              </label>
              {needsTarget && (
                <label className="mt-2 flex flex-col gap-1 text-xs">
                  <span>{t.mergeInto}</span>
                  <input data-testid="mem-proposal-target" aria-label={t.mergeInto} className={`${input} font-mono`} list={`mem-targets-${p.id}`} disabled={busy}
                    value={chosen} onChange={(e) => setTargets({ ...targets, [p.id]: e.target.value })} />
                  <datalist id={`mem-targets-${p.id}`}>{p.related_entry_ids.map((id) => <option key={id} value={id} />)}</datalist>
                </label>
              )}
              {isStale && (
                <label className="mt-2 flex items-center gap-2 text-xs text-txt">
                  <input type="checkbox" data-testid="mem-proposal-force" className="h-4 w-4 accent-violet-600" disabled={busy} checked={force} onChange={(e) => setForce(e.target.checked)} />{t.force}
                </label>
              )}
              <div className="mt-2 flex flex-wrap gap-2">
                {actions.map((a) => {
                  const disabled = busy || (a !== "reject" && !text.trim()) || ((a === "merge" || a === "supersede") && !chosen);
                  return (
                    <button key={a} type="button" data-testid={`mem-proposal-${a}`} data-proposal-id={p.id} className={btn} disabled={disabled}
                      onClick={() => act(p, a)}>{t[a]}</button>
                  );
                })}
              </div>
              <div className="mt-2"><SourceButtons sources={p.sources} lang={lang} /></div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
