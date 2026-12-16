"use client";

/** docs/design/linked-session-subscription.md — relations 按完整会话 ID 聚合。 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { Rss, X, Square, ExternalLink, Search } from "lucide-react";
import * as api from "@/lib/runtime";
import { useGinno } from "@/lib/store";
import type { LinkedMember, SessionRelation, RelationAction, LinkedReport, SubscriptionWant } from "@/lib/api/sessions";
import type { SessionMeta } from "@/lib/types";
import { TopBarFuncButton } from "./TopBarFuncButton";

// 状态点语义色:全走 --st-*(主题感知,与定时任务/状态位同源)——暗色青/
// 亮色深青表示在跑、紫=完成、玫红=失败、琥珀=等待。不用绿色(白底洗白)。
const DOT: Record<string, string> = {
  working: "var(--st-running)",
  waiting: "var(--st-missed)",
  done: "var(--st-ok)",
  failed: "var(--st-error)",
  stopped: "var(--st-error)",
  idle: "var(--st-skipped)",
  unknown: "var(--st-skipped)",
  missing: "var(--st-skipped)",
};

// 有终态语义、可「任务结束时回传」的会话类型(与 runtime TASK_TYPES 同口径)。
const TASK_TYPES = new Set(["subagent", "delegation", "scheduled", "team-member"]);

function fmtAgo(updated: number | null): string {
  if (!updated) return "";
  const s = Math.max(0, Math.floor(Date.now() / 1000 - updated));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h) return `${h}h`;
  if (m) return `${m}m`;
  return `${s}s`;
}

interface PendingSubscribe {
  id: string;
  title: string;
  type?: string;
  want: SubscriptionWant;
}

export function LinkedSessionsChip({ session }: { session: SessionMeta | null }) {
  return session ? <Relations key={session.id} sessionId={session.id} /> : null;
}

const actionStyle = "min-h-8 rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2 disabled:opacity-50 [@media(pointer:coarse)]:min-h-11";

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
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ error: boolean; text: string } | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const reading = useRef(false);
  const writing = useRef(false);
  const revision = useRef(0);
  const query = useRef(0);
  const [stale, setStale] = useState(false);

  const refresh = useCallback(async () => {
    const request = ++revision.current;
    reading.current = true;
    try {
      const r = await api.getLinkedSessions(sessionId);
      if (request !== revision.current) return;
      if (!r?.ok) throw new Error();
      if (!Array.isArray(r.relations)) return setGone(true);
      setRep(r);
      setStale(false);
    } catch {
      if (request === revision.current) setStale(true);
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

  useEffect(() => {
    if (open) dialog.current?.showModal();
    else clearSearch();
  }, [open]);

  useEffect(() => {
    if (!notice || notice.error) return;
    const timer = setTimeout(() => setNotice(null), 4000);
    return () => clearTimeout(timer);
  }, [notice]);

  const cancelRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    cancelRef.current?.focus();
  }, [pending?.id]);

  if (gone) return null;
  const rows = rep?.relations ?? [];
  const subscribed = rows.filter((r) => r.watching).length;
  const live = rows.some((r) => r.live_status === "working" || r.live_status === "waiting");
  const statusLabel = (s: LinkedMember["live_status"]) => {
    switch (s) {
      case "working": return tr("links.status.working");
      case "waiting": return tr("links.status.waiting");
      case "idle": return tr("links.status.idle");
      case "done": return tr("links.status.done");
      case "failed": return tr("links.status.failed");
      case "stopped": return tr("links.status.stopped");
      case "unknown": return tr("links.status.unknown");
      default: return tr("links.status.missing");
    }
  };
  const modeLabel = (want: SubscriptionWant) =>
    want === "terminal" ? tr("links.mode.terminal") : tr("links.mode.digest");
  const subscribable = (s: { id: string; type?: string }) =>
    s.id !== sessionId && !(s.type ?? "").startsWith("channel");
  function openSession(id: string) {
    dialog.current?.close();
    // 与通知/子代理卡同一条路径:切会话 + 落到最新消息。
    g.setActiveSession(id);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: id }));
  }

  async function mutate(operation: () => Promise<string>) {
    if (writing.current || stale) return;
    writing.current = true;
    revision.current++; // 写入前发出的轮询不得覆盖写后快照。
    setBusy(true);
    setNotice(null);
    try {
      const text = await operation();
      setNotice({ error: false, text });
    } catch (error) {
      setNotice({ error: true, text: tr("links.failed", { error: error instanceof Error ? error.message : "" }) });
    } finally {
      await refresh();
      writing.current = false;
      setBusy(false);
    }
  }

  function unlink(m: SessionRelation, action: RelationAction, label: string, impact: string) {
    const heading = tr("links.confirmAction", { action: label, title: m.title });
    if (!window.confirm([heading, m.id, impact, tr("links.safe")].join("\n"))) return;
    void mutate(async () => {
      const staleOnly = action === "watching" && m.stale_watch && !m.watching;
      const r = await api.unlinkSession(sessionId, m.id, action, staleOnly);
      if (!r?.ok || r.target !== m.id || r.relation !== action) throw new Error(r?.error ?? r?.detail?.error);
      return tr("links.success", { action: label });
    });
  }

  function stopMember(m: SessionRelation) {
    if (!window.confirm(tr("links.stopConfirm", { title: m.title }) + "\n" + m.id)) return;
    void mutate(async () => {
      if (!(await api.stopSession(m.id))?.stopped) throw new Error();
      return tr("links.success", { action: tr("links.stopTitle") });
    });
  }

  function clearSearch() {
    query.current++;
    setSearching(false);
    setSearch("");
    setResults([]);
    setPending(null);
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
    void mutate(async () => {
      const r = await api.subscribeSession(sessionId, pending.id, pending.want);
      if (!r?.ok) throw new Error(r?.error ?? r?.detail?.error);
      clearSearch();
      return r.already_settled
        ? tr("links.alreadySettled", { title: pending.title, summary: r.result_summary ?? "" })
        : tr("links.subscribed", { title: pending.title });
    });
  }

  const hits = results.filter((s) => !rows.some((m) => m.id === s.id && (m.watching || m.readonly || m.state !== "available")));
  const directions = {
    watching: [tr("links.watching"), tr("links.cancelWatch"), tr("links.watchImpact")],
    watching_me: [tr("links.watching_me"), tr("links.endDelivery"), tr("links.deliveryImpact")],
    assigned: [tr("links.assigned"), tr("links.unlinkOut"), tr("links.assignImpact")],
    assigned_me: [tr("links.assigned_me"), tr("links.unlinkIn"), tr("links.assignImpact")],
  };

  return (
    <div className="relative shrink-0">
      <TopBarFuncButton onClick={() => setOpen(true)} open={open} title={tr("links.chipTitle")}
        count={subscribed} active={live ? "var(--st-running)" : undefined}>
        <Rss className="h-4 w-4" />
      </TopBarFuncButton>
      <dialog ref={dialog} aria-label={tr("links.header")} onClose={() => setOpen(false)}
        onClick={(e) => { if (e.target === e.currentTarget) dialog.current?.close(); }}
        className="fixed inset-auto right-2 top-12 m-0 w-[26rem] max-w-[calc(100vw-1rem)] rounded-xl border border-line bg-card p-0 text-xs text-txt shadow-xl backdrop:bg-transparent [&_:focus-visible]:outline [&_:focus-visible]:outline-2 [&_:focus-visible]:outline-[var(--accent)]">
        <div className="flex max-h-[calc(100dvh-4rem)] flex-col whitespace-normal">
          <div className="flex items-center gap-2 border-b border-line px-3 py-2">
            <h2 className="font-medium">{tr("links.header")}</h2>
            <span className="ml-auto text-muted">{rep && tr("links.counts", { total: rows.length, n: subscribed })}</span>
            <button className="grid h-8 w-8 shrink-0 place-items-center rounded-md hover:bg-card2" aria-label={tr("links.close")} onClick={() => dialog.current?.close()}><X size={16} /></button>
          </div>
          {stale && <div role="alert" className="px-3 py-2 text-red">{tr("links.refreshFailed")}</div>}
          {busy ? <div role="status" className="px-3 py-2">{tr("links.busy")}</div> : notice && (
            <div role={notice.error ? "alert" : "status"} className={`max-h-20 overflow-auto break-words px-3 py-2 ${notice.error ? "text-red" : "text-txt"}`}>{notice.text}</div>
          )}
          <div className="min-h-0 overflow-y-auto overscroll-contain">
            <div className="divide-y divide-line">
              {rep && !rows.length && <div className="p-3 text-muted">{tr("links.empty")}</div>}
              {rows.map((m) => {
                const available = m.state === "available";
                const missing = m.state === "missing" && m.live_status === "missing";
                const editable = available && !m.readonly;
                const active = m.live_status === "working" || m.live_status === "waiting";
                const canStop = editable && active && (m.watching || m.assigned);
                const expired = m.stale_watch && !m.watching;
                return (
                  <section key={m.id} data-session-id={m.id} className="space-y-1 px-3 py-2.5">
                    <div className="flex items-center gap-2">
                      <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: DOT[m.live_status] }} />
                      <button disabled={!available} title={tr("links.open")} onClick={() => openSession(m.id)}
                        className="flex min-h-8 min-w-0 flex-1 items-center gap-1 text-left font-medium enabled:hover:underline">
                        <span className="truncate">{m.title}</span>{available && <ExternalLink className="shrink-0" size={13} />}
                      </button>
                      <span className="text-muted">{available || missing ? statusLabel(m.live_status) : tr("links.unavailable")} {fmtAgo(m.updated)}</span>
                    </div>
                    <div className="break-all font-mono text-muted">{m.type} · {m.id} {m.readonly && tr("links.readonly")}</div>
                    {api.relationDirections.map((key) => {
                      const stamp = key === "watching" && expired;
                      if (!m[key] && !stamp) return null;
                      const [label, action, impact] = stamp
                        ? [tr("links.stale"), tr("links.clearStamp"), tr("links.stampImpact")]
                        : directions[key];
                      const modes = key === "watching" ? m.subscriptions : key === "watching_me" ? m.incoming_subscriptions : [];
                      return (
                        <div key={key} className="flex flex-wrap items-center justify-between gap-1 py-0.5">
                          <div>{label}{modes.length > 0 && <div className="text-muted">{modes.map((s) => modeLabel(s.want)).join(" + ")}</div>}</div>
                          {available && (!m.readonly || key === "watching_me") && m.actions.includes(key) && (!stamp || m.live_status !== "unknown") && (
                            <button disabled={busy || stale} className={actionStyle} onClick={() => unlink(m, key, action, impact)}>{action}</button>
                          )}
                        </div>
                      );
                    })}
                    {missing && !m.readonly && m.actions.includes("orphan") && (
                      <button disabled={busy || stale} className={actionStyle} onClick={() => unlink(m, "orphan", tr("links.orphan"), tr("links.orphanImpact"))}>{tr("links.orphan")}</button>
                    )}
                    {editable && !m.watching && subscribable(m) && (
                      <button disabled={busy || stale} className={actionStyle} onClick={() => setPending({ id: m.id, title: m.title, type: m.type, want: "digest" })}>{tr("links.subscribe")}</button>
                    )}
                    {canStop && (
                      <div className="flex justify-end border-t border-line pt-1">
                        <button disabled={busy || stale} onClick={() => stopMember(m)} className="flex min-h-8 items-center gap-1 rounded-md px-2 text-red hover:bg-red/10 disabled:opacity-50">
                          <Square size={12} />{tr("links.stopTitle")}
                        </button>
                      </div>
                    )}
                  </section>
                );
              })}
            </div>
          </div>
          <div className="max-h-[45dvh] shrink-0 overflow-y-auto border-t border-line px-3 py-2">
            {pending ? (
              <div className="rounded-lg border border-line2 bg-card2 px-2 py-1.5">
                <div className="break-all text-xs text-txt">{pending.title} · {pending.id}</div>
                {TASK_TYPES.has(pending.type ?? "") ? (
                  <fieldset disabled={busy} className="mt-1 flex flex-col gap-0.5">
                    <legend className="sr-only">{tr("links.modeLegend")}</legend>
                    {(["digest", "terminal"] as const).map((want) => (
                      <label key={want} className="flex cursor-pointer items-start gap-1.5 text-xs text-muted">
                        <input
                          type="radio"
                          name="subscribe-want"
                          className="mt-0.5 accent-[var(--accent)]"
                          checked={pending.want === want}
                          onChange={() => setPending({ ...pending, want })}
                        />
                        <span>
                          {modeLabel(want)}
                          <span className="block text-faint">
                            {want === "terminal" ? tr("links.modeTerminalDesc") : tr("links.modeDigestDesc")}
                          </span>
                        </span>
                      </label>
                    ))}
                  </fieldset>
                ) : (
                  <div className="mt-0.5 text-xs text-muted">
                    {modeLabel("digest")}
                    <span className="block text-faint">{tr("links.modeDigestDesc")}</span>
                  </div>
                )}
                <div className="mt-1 text-xs text-faint">{tr("links.confirmHint")}</div>
                <div className="mt-1.5 flex justify-end gap-1.5">
                  <button ref={cancelRef} disabled={busy} onClick={() => setPending(null)} className="rounded border border-line2 px-2 min-h-8 text-xs text-muted hover:text-txt">
                    {tr("links.cancel")}
                  </button>
                  <button
                    onClick={() => void confirmSubscribe()}
                    disabled={busy || stale}
                    className="rounded border border-line2 bg-card px-2 min-h-8 text-xs text-txt hover:border-[var(--accent)] disabled:opacity-50"
                  >
                    {tr("links.confirmSubscribe")}
                  </button>
                </div>
              </div>
            ) : (
              <div className="relative">
                <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-faint" />
                <input
                  value={search}
                  onChange={(e) => void runSearch(e.target.value)}
                  placeholder={tr("links.searchPlaceholder")}
                  aria-label={tr("links.searchPlaceholder")}
                  className="field w-full py-1 pl-7 pr-6 text-xs"
                />
                {search && (
                  <button
                    aria-label={tr("links.clearAria")}
                    onClick={clearSearch}
                    className="absolute right-1.5 top-1/2 -translate-y-1/2 px-1 text-[11px] text-faint hover:text-txt"
                  >
                    ×
                  </button>
                )}
              </div>
            )}
            {!pending && hits.length > 0 && (
              <div className="max-h-40 overflow-y-auto">
                {hits.map((s) => {
                  const ok = subscribable(s);
                  return (
                    <button
                      key={s.id}
                      disabled={!ok || busy || stale}
                      onClick={() => setPending({ id: s.id, title: s.title, type: s.type, want: "digest" })}
                      title={ok ? tr("links.subscribe") : tr("links.notSubscribable")}
                      className="mt-0.5 flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-card2 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-xs text-txt">{s.title || s.id}</div>
                        <div className="break-all text-xs text-muted">
                          {ok ? (s.type ?? "main") : tr("links.notSubscribable")}
                          {` · ${s.id}`}
                        </div>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
            {!pending && search.trim() && hits.length === 0 && !searching && (
              <div className="px-2 py-1 text-xs text-faint">{tr("links.noHits")}</div>
            )}
            {searching && <div className="px-2 py-1 text-xs text-faint">{tr("links.searching")}</div>}
          </div>
        </div>
      </dialog>
    </div>
  );
}
