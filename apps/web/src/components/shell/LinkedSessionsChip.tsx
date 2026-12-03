"use client";

/** 订阅会话 chip(topbar-unification.md §3;2026-12-04 起面板改纯订阅,
 * docs/design/linked-session-subscription.md)。

把其他会话的进度或终态回传到当前对话。面板 = 我订阅 / 派活的对象(一行一
目标:回传方式独立于关系来源展示——同一目标既被派活又订阅时两者都可见)
+ 折叠的「谁在派我或订阅我」(只读)+ 搜索订阅入口。手动挂载已下线:它与
「回传进度」订阅是同一件事,却没有回传方式与取消入口。
徽标 = 已订阅数;面板打开 2s / 关闭 5s 轮询(TaskCard 同款节奏);旧 sidecar
无此端点(响应无 ok)整个 chip 隐藏。 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { Rss, X, Square, ExternalLink, Search, Check } from "lucide-react";
import * as api from "@/lib/runtime";
import { useGinno } from "@/lib/store";
import type { LinkedMember, LinkedReport, SubscriptionWant } from "@/lib/api/sessions";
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
  const g = useGinno();
  const tr = useTranslations("shell");
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [rep, setRep] = useState<LinkedReport | null>(null);
  // 旧 sidecar / 会话已删:端点回非 ok → 整 chip 隐藏(不做空面板)。
  const [gone, setGone] = useState(false);
  const [search, setSearch] = useState("");
  const [results, setResults] = useState<SessionMeta[]>([]);
  const [searching, setSearching] = useState(false);
  const [pending, setPending] = useState<PendingSubscribe | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ error: boolean; text: string } | null>(null);
  const [incomingOpen, setIncomingOpen] = useState(false);
  const sessionId = session?.id ?? null;
  const sidRef = useRef(sessionId);
  sidRef.current = sessionId;

  const refresh = useCallback(async () => {
    const sid = sidRef.current;
    if (!sid) return;
    try {
      const r = await api.getLinkedSessions(sid);
      if (sid !== sidRef.current) return; // 切会话竞态:丢弃过期响应
      if (r?.ok) setRep(r);
      else setGone(true);
    } catch {
      /* sidecar 不可达:保留上次数据,徽标不炸 */
    }
  }, []);

  // 徽标 5s / 面板 2s(设计 §3.2;subagent.status 推送白拿,轮询兜底)。
  useEffect(() => {
    if (!sessionId || gone) return;
    void refresh();
    const ms = open ? 2000 : 5000;
    const t = setInterval(() => void refresh(), ms);
    return () => clearInterval(t);
  }, [sessionId, open, gone, refresh]);

  useEffect(() => {
    if (!open) {
      setSearch("");
      setResults([]);
      setPending(null);
    }
  }, [open]);

  // 操作反馈 4s 自动消失(成功/失败同款,不占面板常驻空间)。
  useEffect(() => {
    if (!notice) return;
    const t = setTimeout(() => setNotice(null), 4000);
    return () => clearTimeout(t);
  }, [notice]);

  if (!sessionId || gone) return null;

  const members = rep?.members ?? [];
  // 已订阅的常驻;只派活未订阅的在对方结束前可见(结束后不再占位)。
  const rows = members.filter((m) => m.subscriptions.length > 0 || !m.terminal);
  const subscribed = members.filter((m) => m.subscriptions.length > 0).length;
  const incoming = rep?.incoming ?? [];
  const live = rep?.live ?? 0;
  // 动态键过不了 next-intl 的字面量类型闸——switch 静态枚举(状态/关系名)。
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
  const relLabel = (r: LinkedMember["rel"] | "watching_me" | "assigned_me") => {
    switch (r) {
      case "assigned": return tr("links.rel.assigned");
      case "spawned": return tr("links.rel.spawned");
      case "delegated": return tr("links.rel.delegated");
      case "mounted": return tr("links.rel.mounted");
      case "assigned_me": return tr("links.rel.assignedMe");
      default: return tr("links.rel.watchingMe");
    }
  };
  const modeLabel = (want: SubscriptionWant) =>
    want === "terminal" ? tr("links.mode.terminal") : tr("links.mode.digest");
  const modesLabel = (m: { subscriptions: LinkedMember["subscriptions"] }) =>
    m.subscriptions.map((s) => modeLabel(s.want)).join(" + ");
  const subscribable = (s: { id: string; type?: string }) =>
    s.id !== sessionId && !(s.type ?? "").startsWith("channel");
  // tooltip(chipTitle = 按钮语义;有成员时换「前 3 个标题·状态 + +N」,设计 §2.3)
  const tipLines = rows.slice(0, 3).map((m) => `${m.title} · ${statusLabel(m.live_status)}`);
  const tip = rows.length
    ? [...tipLines, rows.length > 3 ? tr("links.more", { n: rows.length - 3 }) : ""].filter(Boolean).join("\n")
    : tr("links.chipTitle");

  function openSession(id: string) {
    setOpen(false);
    // 与通知/子代理卡同一条路径:切会话 + 落到最新消息。
    g.setActiveSession(id);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: id }));
  }

  async function stopMember(m: LinkedMember) {
    // stop 级联(含目标子孙)且破坏性 → confirm(设计 §6)。
    if (!window.confirm(tr("links.stopConfirm", { title: m.title }))) return;
    await api.stopSession(m.id);
    await refresh();
  }

  async function runSearch(q: string) {
    setSearch(q);
    setPending(null);
    if (!q.trim()) {
      setResults([]);
      return;
    }
    setSearching(true);
    try {
      const r = await api.searchSessions(q.trim(), { limit: 8 });
      const memberIds = new Set(members.map((m) => m.id));
      setResults((r.sessions || []).filter((s) => s.id !== sessionId && !memberIds.has(s.id)));
    } catch {
      setResults([]);
    } finally {
      setSearching(false);
    }
  }

  function clearSearch() {
    setSearch("");
    setResults([]);
    setPending(null);
  }

  async function confirmSubscribe() {
    const sid = sidRef.current;
    if (!sid || !pending || busy) return;
    setBusy(true);
    try {
      const r = await api.subscribeSession(sid, pending.id, pending.want);
      if (r?.ok) {
        setNotice({
          error: false,
          text: r.already_settled
            ? tr("links.alreadySettled", { title: pending.title, summary: r.result_summary ?? "" })
            : tr("links.subscribed", { title: pending.title }),
        });
        clearSearch();
        await refresh();
      } else {
        setNotice({ error: true, text: tr("links.subscribeFailed", { error: r?.error ?? "" }) });
      }
    } catch {
      setNotice({ error: true, text: tr("links.subscribeFailed", { error: "" }) });
    } finally {
      setBusy(false);
    }
  }

  async function cancelSubscription(m: LinkedMember) {
    const sid = sidRef.current;
    if (!sid || busy) return;
    setBusy(true);
    try {
      const r = await api.cancelSessionSubscription(sid, m.id);
      setNotice({
        error: r?.ok === false,
        text: r?.ok === false
          ? tr("links.subscribeFailed", { error: r.error ?? "" })
          : tr("links.unsubscribed", { title: m.title }),
      });
      await refresh();
    } catch {
      setNotice({ error: true, text: tr("links.subscribeFailed", { error: "" }) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="relative shrink-0">
      <TopBarFuncButton
        onClick={() => setOpen((o) => !o)}
        open={open}
        title={tip}
        count={subscribed}
        active={live > 0 ? "var(--st-running)" : undefined}
      >
        <Rss className="h-4 w-4" />
      </TopBarFuncButton>

      {open && (
        <>
          <div className="fixed inset-0 z-40" onClick={() => setOpen(false)} />
          <div
            role="dialog"
            aria-label={tr("links.header")}
            className="absolute right-0 z-50 mt-1.5 w-80 max-w-[min(20rem,calc(100vw-2rem))] overflow-hidden rounded-xl border border-line bg-card shadow-xl"
          >
            <div className="flex items-baseline px-3 py-2 text-xs font-medium text-muted">
              {tr("links.header")}
              {live > 0 && (
                <span className="ml-auto text-[10.5px]" style={{ color: "var(--st-running)" }}>
                  {tr("links.liveCount", { n: live })}
                </span>
              )}
            </div>

            <div className="max-h-72 overflow-y-auto px-1.5 pb-1.5">
              {rows.length === 0 && (
                <div className="px-2 py-3 text-xs text-faint">{tr("links.empty")}</div>
              )}
              {rows.map((m) => {
                const active = m.live_status === "working" || m.live_status === "waiting";
                const watched = m.subscriptions.length > 0;
                // 第二行:回传方式(或仅派活)· 状态 · 类型;派活与订阅并存时都显示。
                const lead = watched
                  ? [modesLabel(m), m.rel === "assigned" ? relLabel("assigned") : ""].filter(Boolean).join(" · ")
                  : relLabel(m.rel);
                return (
                  <div
                    key={m.id}
                    className={`group flex items-center gap-2 rounded-lg px-2 py-1.5 hover:bg-card2 ${m.terminal ? "opacity-50" : ""}`}
                  >
                    <span
                      className="h-2 w-2 shrink-0 rounded-full"
                      style={{ background: DOT[m.live_status] ?? "var(--st-skipped)" }}
                    />
                    <button onClick={() => openSession(m.id)} className="min-w-0 flex-1 text-left" title={tr("links.open")}>
                      <div className="truncate text-xs text-txt">{m.title}</div>
                      <div className="truncate text-[10px] text-faint">
                        <span style={{ color: watched ? "var(--st-ok)" : undefined }}>{lead}</span>
                        {` · ${statusLabel(m.live_status)} · ${m.type}`}
                      </div>
                    </button>
                    <span className="shrink-0 text-[10px] text-faint group-hover:hidden group-focus-within:hidden">
                      {fmtAgo(m.updated)}
                    </span>
                    <span className="hidden shrink-0 items-center gap-1 group-hover:flex group-focus-within:flex">
                      {active && (
                        <button
                          onClick={() => void stopMember(m)}
                          title={tr("links.stopTitle")}
                          className="rounded border border-red/40 px-1.5 py-px text-[10.5px] text-red hover:bg-red/10"
                        >
                          <Square className="h-3 w-3" />
                        </button>
                      )}
                      <button
                        onClick={() => openSession(m.id)}
                        title={tr("links.open")}
                        className="rounded border border-line2 p-1 text-faint hover:text-txt"
                      >
                        <ExternalLink className="h-3 w-3" />
                      </button>
                      {watched ? (
                        <button
                          onClick={() => void cancelSubscription(m)}
                          disabled={busy}
                          title={tr("links.cancelSubscriptionTitle")}
                          className="rounded border border-line2 p-1 text-faint hover:text-txt disabled:opacity-50"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      ) : (
                        subscribable(m) && (
                          <button
                            onClick={() => setPending({ id: m.id, title: m.title, type: m.type, want: "digest" })}
                            title={tr("links.subscribe")}
                            className="rounded border border-line2 px-1.5 py-px text-[10.5px] text-faint hover:text-txt"
                          >
                            {tr("links.subscribe")}
                          </button>
                        )
                      )}
                    </span>
                  </div>
                );
              })}

              {incoming.length > 0 && (
                <>
                  <button
                    onClick={() => setIncomingOpen((v) => !v)}
                    aria-expanded={incomingOpen}
                    className="mt-1 flex w-full items-center border-t border-line px-2 pb-1 pt-2 text-[10.5px] font-medium uppercase tracking-wide text-faint hover:text-txt"
                  >
                    {tr("links.incomingHeader")}
                    <span className="ml-auto normal-case tracking-normal">{incoming.length}</span>
                  </button>
                  {incomingOpen &&
                    incoming.map((m) => (
                      <button
                        key={m.id}
                        onClick={() => openSession(m.id)}
                        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-card2"
                      >
                        <span
                          className="h-2 w-2 shrink-0 rounded-full"
                          style={{ background: DOT[m.live_status] ?? "var(--st-skipped)" }}
                        />
                        <div className="min-w-0 flex-1">
                          <div className="truncate text-xs text-muted">{m.title}</div>
                          <div className="truncate text-[10px] text-faint">
                            {[relLabel(m.rel), statusLabel(m.live_status), ...m.subscriptions.map((s) => modeLabel(s.want))].join(" · ")}
                          </div>
                        </div>
                      </button>
                    ))}
                </>
              )}
            </div>

            {/* 搜索并订阅:输入框常驻,结果在下,关键词随时可改(2026-11-06
                修复先例:results>0 时不得替换输入框)。选中结果后在本区域
                内确认回传方式——任务类可选「结束时回传一次」。 */}
            <div className="border-t border-line px-2.5 py-2">
              {notice && (
                <div
                  role="status"
                  className={`mb-1.5 px-2 py-1 text-[10.5px] ${notice.error ? "text-red" : "text-txt"}`}
                >
                  {notice.text}
                </div>
              )}
              {pending ? (
                <div className="rounded-lg border border-line2 bg-card2 px-2 py-1.5">
                  <div className="truncate text-xs text-txt">{pending.title || pending.id.slice(0, 8)}</div>
                  {TASK_TYPES.has(pending.type ?? "") ? (
                    <fieldset className="mt-1 flex flex-col gap-0.5">
                      <legend className="sr-only">{tr("links.modeLegend")}</legend>
                      {(["digest", "terminal"] as const).map((want) => (
                        <label key={want} className="flex cursor-pointer items-start gap-1.5 text-[10.5px] text-muted">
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
                    <div className="mt-0.5 text-[10.5px] text-muted">
                      {modeLabel("digest")}
                      <span className="block text-faint">{tr("links.modeDigestDesc")}</span>
                    </div>
                  )}
                  <div className="mt-1 text-[10px] text-faint">{tr("links.confirmHint")}</div>
                  <div className="mt-1.5 flex justify-end gap-1.5">
                    <button onClick={() => setPending(null)} className="rounded border border-line2 px-2 py-0.5 text-[10.5px] text-muted hover:text-txt">
                      {tr("links.cancel")}
                    </button>
                    <button
                      onClick={() => void confirmSubscribe()}
                      disabled={busy}
                      className="rounded border border-line2 bg-card px-2 py-0.5 text-[10.5px] text-txt hover:border-[var(--accent)] disabled:opacity-50"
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
              {!pending && results.length > 0 && (
                <div className="max-h-40 overflow-y-auto">
                  {results.map((s) => {
                    const ok = subscribable(s);
                    const watched = members.some((m) => m.id === s.id && m.subscriptions.length > 0);
                    return (
                      <button
                        key={s.id}
                        disabled={!ok}
                        onClick={() => (watched ? openSession(s.id) : setPending({ id: s.id, title: s.title, type: s.type, want: "digest" }))}
                        title={ok ? (watched ? tr("links.open") : tr("links.subscribe")) : tr("links.notSubscribable")}
                        className="mt-0.5 flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-card2 disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        {watched ? (
                          <Check className="h-3 w-3 shrink-0 text-faint" />
                        ) : (
                          <Search className="h-3 w-3 shrink-0 text-faint" />
                        )}
                        <div className="min-w-0 flex-1">
                          <div className="truncate text-xs text-txt">{s.title || s.id.slice(0, 8)}</div>
                          <div className="truncate text-[10px] text-faint">
                            {ok ? (s.type ?? "main") : tr("links.notSubscribable")}
                            {` · ${s.id.slice(0, 8)}`}
                          </div>
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}
              {!pending && search.trim() && results.length === 0 && !searching && (
                <div className="px-2 py-1 text-[10.5px] text-faint">{tr("links.noHits")}</div>
              )}
              {searching && <div className="px-2 py-1 text-[10.5px] text-faint">{tr("links.searching")}</div>}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
