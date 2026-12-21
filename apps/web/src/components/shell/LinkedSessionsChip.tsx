"use client";

/** docs/design/linked-session-subscription.md — relations 按完整会话 ID 聚合。
 *  紧凑面板：顶部摘要 → 关系行（方向即操作，按钮旁给原因）→ 底部搜索订阅。
 *  纯逻辑（状态语义/可用动作/停止结果判定）在 @/lib/linkedRelations。 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { Rss, X, Square, ExternalLink, Search, Undo2 } from "lucide-react";
import * as api from "@/lib/runtime";
import { useGinno } from "@/lib/store";
import type { SessionRelation, RelationAction, LinkedReport, SubscriptionWant } from "@/lib/api/sessions";
import type { SessionMeta } from "@/lib/types";
import {
  DOT, TASK_TYPES, canStop, fmtAgo, isChannel, isLive, modeKey, ownerIsLocked,
  rowReason, stopOutcome, subscribable, summarize, toLiveStatus, wantsOf,
} from "@/lib/linkedRelations";
import { TopBarFuncButton } from "./TopBarFuncButton";

interface PendingSubscribe {
  id: string;
  title: string;
  type?: string;
  want: SubscriptionWant;
}

type RowConfirm =
  | { kind: "unlink"; m: SessionRelation; action: RelationAction; staleOnly: boolean }
  | { kind: "stop"; m: SessionRelation };

interface Undo {
  id: string;
  title: string;
  wants: SubscriptionWant[];
}

const btn = "min-h-8 rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2 disabled:opacity-50 [@media(pointer:coarse)]:min-h-11";
const btnQuiet = "min-h-8 rounded-md px-2 text-xs text-muted hover:bg-card2 hover:text-txt disabled:opacity-50 [@media(pointer:coarse)]:min-h-11";

export function LinkedSessionsChip({ session }: { session: SessionMeta | null }) {
  return session ? <Relations key={session.id} sessionId={session.id} /> : null;
}

function Relations({ sessionId }: { sessionId: string }) {
  const g = useGinno();
  const tr = useTranslations("shell");
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [rep, setRep] = useState<LinkedReport | null>(null);
  // 旧 sidecar 缺少独立方向投影，隐藏管理入口。临时错误保留数据并重试。
  const [gone, setGone] = useState(false);
  const [search, setSearch] = useState("");
  const [results, setResults] = useState<SessionMeta[]>([]);
  const [searching, setSearching] = useState(false);
  const [pending, setPending] = useState<PendingSubscribe | null>(null);
  // 行内二次确认（代替原生 confirm）：目标、影响和确认/取消都在触发行里。
  const [confirming, setConfirming] = useState<RowConfirm | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ error: boolean; text: string; undo?: Undo } | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const reading = useRef(false);
  const writing = useRef(false);
  const revision = useRef(0);
  const query = useRef(0);
  const [stale, setStale] = useState(false);

  const refresh = useCallback(async (): Promise<LinkedReport | null> => {
    const request = ++revision.current;
    reading.current = true;
    try {
      const r = await api.getLinkedSessions(sessionId);
      if (request !== revision.current) return null;
      if (!r?.ok) throw new Error();
      if (!Array.isArray(r.relations)) { setGone(true); return null; }
      setRep(r);
      setStale(false);
      return r;
    } catch {
      if (request === revision.current) setStale(true);
      return null;
    } finally {
      if (request === revision.current) reading.current = false;
    }
  }, [sessionId]);

  useEffect(() => {
    if (gone) return;
    const poll = () => { if (!writing.current && !reading.current) void refresh(); };
    poll();
    const timer = setInterval(poll, open ? 2000 : 5000);
    return () => clearInterval(timer);
  }, [open, gone, refresh]);

  const clearSearch = useCallback(() => {
    query.current++;
    setSearching(false);
    setSearch("");
    setResults([]);
    setPending(null);
  }, []);

  useEffect(() => {
    if (open) dialog.current?.showModal();
    else { clearSearch(); setConfirming(null); }
  }, [open, clearSearch]);

  useEffect(() => {
    if (!notice || notice.error || notice.undo) return; // 可撤销的成功提示保留到下一次操作
    const timer = setTimeout(() => setNotice(null), 4000);
    return () => clearTimeout(timer);
  }, [notice]);

  // 焦点管理：出现行内确认/订阅确认时落到「取消」上（破坏性操作不默认聚焦）。
  const cancelRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    cancelRef.current?.focus();
  }, [confirming, pending?.id]);

  // Esc 先取消行内确认，再次 Esc 才关面板（关闭后焦点由 <dialog> 还给入口按钮）。
  const cancelConfirm = useCallback(() => {
    setConfirming(null);
    setPending(null);
  }, []);
  function onDialogKey(e: React.KeyboardEvent<HTMLDialogElement>) {
    if (e.key !== "Escape" || (!confirming && !pending)) return;
    e.preventDefault();
    e.stopPropagation();
    cancelConfirm();
  }

  if (gone) return null;
  const rows = rep?.relations ?? [];
  const sum = summarize(rows);
  const ownerLocked = ownerIsLocked(rows);
  const summary = tr("links.counts", { total: sum.total, n: sum.subscribed });
  const statusLabel = (s: string) => tr(`links.status.${toLiveStatus(s)}`);
  function openSession(id: string) {
    dialog.current?.close();
    // 与通知/子代理卡同一条路径:切会话 + 落到最新消息。
    g.setActiveSession(id);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: id }));
  }

  async function mutate(operation: () => Promise<string | { text: string; undo?: Undo }>) {
    if (writing.current || stale) return;
    writing.current = true;
    revision.current++; // 写入前发出的轮询不得覆盖写后快照。
    setBusy(true);
    setNotice(null);
    try {
      const out = await operation();
      setNotice({ error: false, ...(typeof out === "string" ? { text: out } : out) });
    } catch (error) {
      setNotice({ error: true, text: tr("links.failed", { error: error instanceof Error ? error.message : "" }) });
    } finally {
      await refresh();
      writing.current = false;
      setBusy(false);
    }
  }

  function askUnlink(m: SessionRelation, action: RelationAction) {
    const stamp = action === "watching" && m.stale_watch && !m.watching;
    setConfirming({ kind: "unlink", m, action, staleOnly: stamp });
  }

  const DIRECTION: Record<"watching" | "watching_me" | "assigned" | "assigned_me", { label: string; action: string; impact: string }> = {
    watching: { label: tr("links.watching"), action: tr("links.cancelWatch"), impact: tr("links.watchImpact") },
    watching_me: { label: tr("links.watching_me"), action: tr("links.endDelivery"), impact: tr("links.deliveryImpact") },
    assigned: { label: tr("links.assigned"), action: tr("links.unlinkOut"), impact: tr("links.assignImpact") },
    assigned_me: { label: tr("links.assigned_me"), action: tr("links.unlinkIn"), impact: tr("links.assignImpact") },
  };

  async function runUnlink(c: Extract<RowConfirm, { kind: "unlink" }>) {
    const { m, action, staleOnly } = c;
    const label = staleOnly
      ? tr("links.clearStamp")
      : action === "orphan" ? tr("links.orphan") : DIRECTION[action].action;
    setConfirming(null);
    await mutate(async () => {
      const r = await api.unlinkSession(sessionId, m.id, action, staleOnly);
      if (!r?.ok || r.target !== m.id || r.relation !== action) throw new Error(r?.error ?? r?.detail?.error);
      const text = tr("links.success", { action: label });
      // 只有「取消订阅」能原样恢复：按之前的回传方式重新登记。
      const wants = staleOnly ? [] : wantsOf(m.subscriptions);
      return action === "watching" && wants.length ? { text, undo: { id: m.id, title: m.title, wants } } : text;
    });
  }

  async function runStop(c: Extract<RowConfirm, { kind: "stop" }>) {
    const { m } = c;
    setConfirming(null);
    await mutate(async () => {
      const r = await api.stopSession(m.id);
      if (!r?.stopped) throw new Error();
      // stopped:true 只是受理；用写后快照的实际状态决定怎么说。
      const after = (await refresh())?.relations?.find((x) => x.id === m.id);
      const outcome = stopOutcome(r, after);
      return tr(`links.stop.${outcome}`, { title: m.title });
    });
  }

  async function runUndo(u: Undo) {
    setNotice(null);
    await mutate(async () => {
      for (const want of u.wants) {
        const r = await api.subscribeSession(sessionId, u.id, want);
        if (!r?.ok || r.already_settled) throw new Error(r?.error ?? r?.detail?.error);
      }
      return tr("links.undone", { title: u.title });
    });
  }

  async function runSearch(q: string) {
    clearSearch();
    setSearch(q);
    if (!q.trim()) return;
    const request = query.current;
    setSearching(true);
    try {
      const r = await api.searchSessions(q.trim(), { limit: 8 });
      if (request === query.current) setResults((r.sessions ?? []).filter((s) => s.id !== sessionId));
    } catch {
      if (request === query.current) setNotice({ error: true, text: tr("links.failed", { error: "" }) });
    } finally {
      if (request === query.current) setSearching(false);
    }
  }

  function confirmSubscribe() {
    if (!pending) return;
    const target = pending;
    setPending(null);
    void mutate(async () => {
      const r = await api.subscribeSession(sessionId, target.id, target.want);
      if (!r?.ok) throw new Error(r?.error ?? r?.detail?.error);
      clearSearch();
      return r.already_settled
        ? tr("links.alreadySettled", { title: target.title, summary: r.result_summary ?? "" })
        : tr("links.subscribed", { title: target.title });
    });
  }

  const hits = results.filter((s) => !rows.some((m) => m.id === s.id && (m.watching || m.readonly || m.state !== "available")));
  const disabled = busy || stale;

  return (
    <div className="relative shrink-0">
      <TopBarFuncButton onClick={() => setOpen(true)} open={open} title={tr("links.chipTitle")}
        count={sum.subscribed} active={sum.live ? "var(--st-running)" : undefined}>
        <Rss className="h-4 w-4" />
      </TopBarFuncButton>
      <dialog ref={dialog} aria-label={tr("links.header")} onClose={() => setOpen(false)}
        onClick={(e) => { if (e.target === e.currentTarget) dialog.current?.close(); }}
        onKeyDown={onDialogKey}
        className="fixed inset-auto right-2 top-12 m-0 w-96 max-w-[calc(100vw-1rem)] rounded-xl border border-line bg-card p-0 text-xs text-txt shadow-xl backdrop:bg-transparent [&_:focus-visible]:outline [&_:focus-visible]:outline-2 [&_:focus-visible]:outline-[var(--accent)]">
        <div className="flex max-h-[calc(100dvh-4rem)] flex-col whitespace-normal">
          {/* 顶部摘要 */}
          <div className="flex items-center gap-2 border-b border-line px-3 py-2">
            <h2 className="font-medium">{tr("links.header")}</h2>
            <span className="ml-auto text-muted" aria-live="off">
              {rep && summary}{rep && sum.live > 0 && ` · ${tr("links.countsLive", { n: sum.live })}`}
            </span>
            <button className="grid h-8 w-8 shrink-0 place-items-center rounded-md hover:bg-card2" aria-label={tr("links.close")} onClick={() => dialog.current?.close()}><X size={16} /></button>
          </div>
          {ownerLocked && <div className="px-3 pt-2 text-muted">{tr("links.reason.ownerReadonly")}</div>}
          {stale && <div role="alert" className="px-3 py-2 text-red">{tr("links.refreshFailed")}</div>}
          {busy ? <div role="status" className="px-3 py-2">{tr("links.busy")}</div> : notice && (
            <div role={notice.error ? "alert" : "status"} className={`flex max-h-24 items-start gap-2 px-3 py-2 ${notice.error ? "text-red" : "text-txt"}`}>
              <span className="min-w-0 flex-1 break-words">{notice.text}</span>
              {notice.undo && (
                <button disabled={disabled} onClick={() => void runUndo(notice.undo!)} className={`${btnQuiet} flex shrink-0 items-center gap-1 border border-line2 hover:text-txt`}>
                  <Undo2 size={12} />{tr("links.undo")}
                </button>
              )}
            </div>
          )}

          {/* 关系列表 */}
          <div className="min-h-0 overflow-y-auto overscroll-contain">
            <div className="divide-y divide-line">
              {rep && !rows.length && <div className="p-3 text-muted">{tr("links.empty")}</div>}
              {rows.map((m) => {
                const live = toLiveStatus(m.live_status);
                const available = m.state === "available";
                // 仅 state 与 live_status 均为 missing 且后端允许 orphan 时才给「清理失效记录」。
                const missing = m.state === "missing" && live === "missing";
                const reason = rowReason(m, sessionId, ownerLocked);
                const expired = m.stale_watch && !m.watching;
                const showSubscribe = available && !m.readonly && !m.watching && subscribable(m, sessionId);
                const stop = canStop(m);
                return (
                  <section key={m.id} data-session-id={m.id} className="space-y-1 px-3 py-2">
                    <div className="flex items-center gap-2">
                      <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: DOT[live] }} />
                      <button disabled={!available} title={available ? tr("links.open") : undefined} onClick={() => openSession(m.id)}
                        className="flex min-h-8 min-w-0 flex-1 items-center gap-1 text-left font-medium enabled:hover:underline">
                        <span className="truncate">{m.title}</span>{available && <ExternalLink className="shrink-0" size={13} />}
                      </button>
                      <span className="shrink-0 text-muted">{available || missing ? statusLabel(m.live_status) : tr("links.unavailable")}{fmtAgo(m.updated) && ` ${fmtAgo(m.updated)}`}</span>
                    </div>
                    <div className="flex flex-wrap items-center gap-x-1 text-muted">
                      <span className="truncate font-mono" title={m.id}>{m.type} · {m.id}</span>
                      {m.readonly && <span className="rounded border border-line2 px-1">{tr("links.readonly")}</span>}
                    </div>
                    {live === "stale" && <div className="text-muted">{tr("links.staleHint")}</div>}
                    {/* 关系行：方向标签（含回传方式）+ 操作；没有操作时说明原因 */}
                    {api.relationDirections.map((key) => {
                      const stamp = key === "watching" && expired;
                      if (!m[key] && !stamp) return null;
                      const d = DIRECTION[key];
                      const label = stamp ? tr("links.stale") : d.label;
                      const action = stamp ? tr("links.clearStamp") : d.action;
                      const impact = stamp ? tr("links.stampImpact") : d.impact;
                      const modes = key === "watching" ? m.subscriptions : key === "watching_me" ? m.incoming_subscriptions : [];
                      const c = confirming?.kind === "unlink" && confirming.m.id === m.id && confirming.action === key ? confirming : null;
                      const offer = available && m.actions.includes(key) && (!stamp || live !== "unknown");
                      return (
                        <div key={key} className="py-0.5">
                          <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
                            <div className="min-w-0">
                              {label}
                              {modes.length > 0 && <span className="text-muted"> · {modes.map((s) => tr(modeKey(s.want))).join(" + ")}</span>}
                            </div>
                            {offer && !c && (
                              <button disabled={disabled} className={btn} onClick={() => askUnlink(m, key)}>{action}</button>
                            )}
                          </div>
                          {c && (
                            <div role="group" aria-label={tr("links.confirmAction", { action, title: m.title })} className="mt-1 rounded-md border border-line2 bg-card2 p-2">
                              <div className="font-medium">{tr("links.confirmAction", { action, title: m.title })}</div>
                              <div className="text-muted">{impact}</div>
                              <div className="text-muted">{tr("links.safe")}</div>
                              <div className="mt-1.5 flex justify-end gap-1.5">
                                <button ref={cancelRef} disabled={busy} onClick={cancelConfirm} className={btnQuiet}>{tr("links.cancel")}</button>
                                <button disabled={busy} onClick={() => void runUnlink(c)} className={`${btn} bg-card hover:border-[var(--accent)]`}>{tr("links.confirmYes", { action })}</button>
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })}
                    {missing && !m.readonly && m.actions.includes("orphan") && (
                      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
                        <div>{tr("links.orphan")}</div>
                        <button disabled={disabled} onClick={() => setConfirming({ kind: "unlink", m, action: "orphan", staleOnly: false })} className={btn}>{tr("links.orphan")}</button>
                      </div>
                    )}
                    {reason && !(reason === "staleWatch") && (
                      <div className="text-muted">{tr(`links.reason.${reason}`)}</div>
                    )}
                    <div className="flex flex-wrap items-center justify-end gap-1.5">
                      {showSubscribe && (
                        <button disabled={disabled} className={btn} onClick={() => { setConfirming(null); setPending({ id: m.id, title: m.title, type: m.type, want: "digest" }); }}>
                          {tr("links.subscribe")}
                        </button>
                      )}
                      {stop && (
                        <button disabled={disabled} onClick={() => setConfirming({ kind: "stop", m })}
                          className="flex min-h-8 items-center gap-1 rounded-md px-2 text-red hover:bg-red/10 disabled:opacity-50 [@media(pointer:coarse)]:min-h-11">
                          <Square size={12} />{tr("links.stopTitle")}
                        </button>
                      )}
                    </div>
                    {confirming?.kind === "stop" && confirming.m.id === m.id && (
                      <div role="group" aria-label={tr("links.stopConfirm", { title: m.title })} className="rounded-md border border-line2 bg-card2 p-2">
                        <div className="font-medium">{tr("links.stopConfirm", { title: m.title })}</div>
                        <div className="text-muted">{tr("links.stopImpact")}</div>
                        <div className="mt-1.5 flex justify-end gap-1.5">
                          <button ref={cancelRef} disabled={busy} onClick={cancelConfirm} className={btnQuiet}>{tr("links.cancel")}</button>
                          <button disabled={busy} onClick={() => void runStop(confirming)} className={`${btn} bg-card text-red hover:border-red`}>{tr("links.stopConfirmYes")}</button>
                        </div>
                      </div>
                    )}
                    {/* orphan 的确认条 */}
                    {confirming?.kind === "unlink" && confirming.m.id === m.id && confirming.action === "orphan" && (
                      <div role="group" aria-label={tr("links.orphan")} className="rounded-md border border-line2 bg-card2 p-2">
                        <div className="font-medium">{tr("links.confirmAction", { action: tr("links.orphan"), title: m.title })}</div>
                        <div className="break-all text-muted">{m.id}</div>
                        <div className="text-muted">{tr("links.orphanImpact")}</div>
                        <div className="mt-1.5 flex justify-end gap-1.5">
                          <button ref={cancelRef} disabled={busy} onClick={cancelConfirm} className={btnQuiet}>{tr("links.cancel")}</button>
                          <button disabled={busy} onClick={() => void runUnlink(confirming)} className={`${btn} bg-card hover:border-[var(--accent)]`}>{tr("links.confirmYes", { action: tr("links.orphan") })}</button>
                        </div>
                      </div>
                    )}
                  </section>
                );
              })}
            </div>
          </div>

          {/* 底部：搜索 + 订阅确认 */}
          <div className="max-h-[45dvh] shrink-0 overflow-y-auto border-t border-line px-3 py-2">
            {pending ? (
              <div className="rounded-lg border border-line2 bg-card2 px-2 py-1.5" role="group" aria-label={tr("links.confirmSubscribe")}>
                <div className="truncate text-txt" title={pending.id}>{pending.title} · {pending.id}</div>
                {TASK_TYPES.has(pending.type ?? "") ? (
                  <fieldset disabled={busy} className="mt-1 flex flex-col gap-0.5">
                    <legend className="sr-only">{tr("links.modeLegend")}</legend>
                    {(["digest", "terminal"] as const).map((want) => (
                      <label key={want} className="flex cursor-pointer items-start gap-1.5 text-muted">
                        <input type="radio" name="subscribe-want" className="mt-0.5 accent-[var(--accent)]" checked={pending.want === want} onChange={() => setPending({ ...pending, want })} />
                        <span>{tr(modeKey(want))}<span className="block text-faint">{tr(want === "terminal" ? "links.modeTerminalDesc" : "links.modeDigestDesc")}</span></span>
                      </label>
                    ))}
                  </fieldset>
                ) : (
                  <div className="mt-0.5 text-muted">{tr(modeKey("digest"))}<span className="block text-faint">{tr("links.modeDigestDesc")}</span></div>
                )}
                <div className="mt-1 text-faint">{tr("links.confirmHint")}</div>
                <div className="mt-1.5 flex justify-end gap-1.5">
                  <button ref={cancelRef} disabled={busy} onClick={cancelConfirm} className={btnQuiet}>{tr("links.cancel")}</button>
                  <button onClick={() => void confirmSubscribe()} disabled={disabled} className={`${btn} bg-card hover:border-[var(--accent)]`}>{tr("links.confirmSubscribe")}</button>
                </div>
              </div>
            ) : (
              <div className="relative">
                <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-faint" />
                <input value={search} onChange={(e) => void runSearch(e.target.value)} placeholder={tr("links.searchPlaceholder")} aria-label={tr("links.searchPlaceholder")} className="field w-full py-1 pl-7 pr-6 text-xs" />
                {search && (
                  <button aria-label={tr("links.clearAria")} onClick={clearSearch} className="absolute right-1.5 top-1/2 -translate-y-1/2 px-1 text-[11px] text-faint hover:text-txt">×</button>
                )}
              </div>
            )}
            {!pending && hits.length > 0 && (
              <div className="max-h-40 overflow-y-auto">
                {hits.map((s) => {
                  const ok = subscribable(s, sessionId);
                  return (
                    <button key={s.id} disabled={!ok || disabled}
                      onClick={() => setPending({ id: s.id, title: s.title, type: s.type, want: "digest" })}
                      title={ok ? tr("links.subscribe") : isChannel(s) ? tr("links.reason.channel") : tr("links.notSubscribable")}
                      className="mt-0.5 flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-card2 disabled:cursor-not-allowed disabled:opacity-50">
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-txt">{s.title || s.id}</div>
                        <div className="truncate text-muted">{ok ? (s.type ?? "main") : tr("links.notSubscribable")}{` · ${s.id}`}</div>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
            {!pending && search.trim() && hits.length === 0 && !searching && <div className="px-2 py-1 text-faint">{tr("links.noHits")}</div>}
            {searching && <div className="px-2 py-1 text-faint">{tr("links.searching")}</div>}
          </div>
        </div>
      </dialog>
    </div>
  );
}
