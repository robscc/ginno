"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useLocale } from "next-intl";
import { useRouter } from "next/navigation";
import { BASE, H } from "@/lib/api/core";
import { Impact } from "../blocks/ActionNotice";

type Resource = { resource: string; generation: string; session: boolean; decision: "allow" | "deny" | "ask" };
type Card = { session_id: string; request_id: string; tool: string; tab_id?: number; action?: string;
  resources: string[]; missing: string[]; expires_in: number };
type Access = { pending: Card[]; resources: Resource[] };
const button = "min-h-10 rounded-lg border border-line2 bg-card px-3 text-xs text-txt hover:bg-hover focus-visible:ring-2 focus-visible:ring-violet disabled:opacity-50";
const openEvent = "ginno:browser-access";

// AppShell keeps the chat and its local WebSocket mounted on the Connectors route.
export function BrowserAccessLink({ sid, connector = false }: { sid?: string | null; connector?: boolean }) {
  const zh = useLocale().startsWith("zh");
  const router = useRouter();
  return <button type="button" disabled={!sid} className="rounded-md px-2 py-1 text-xs text-muted hover:text-txt focus-visible:ring-2 focus-visible:ring-violet"
    onClick={() => {
      if (connector) router.push("/");
      window.dispatchEvent(new CustomEvent(openEvent, { detail: sid }));
    }}>
    {!sid ? (zh ? "打开本机会话管理授权" : "Open a local chat to manage access")
      : connector ? (zh ? "在当前会话管理浏览器授权" : "Manage browser access in current chat")
      : (zh ? "浏览器授权" : "Browser access")}
  </button>;
}

export function BrowserAccess({ sid, running, parked, hasDraft, draft }: {
  sid: string; running: boolean; parked: boolean; hasDraft: boolean; draft: (text: string) => void;
}) {
  const zh = useLocale().startsWith("zh");
  const [view, setView] = useState<Access>();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [notice, setNotice] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  const previous = useRef<HTMLElement | null>(null);
  const focus = useRef(false);
  const posting = useRef(false);
  const revision = useRef(0);
  const request = useCallback(async (method: "list" | "manage" | "decide", body?: Record<string, string>) => {
    if (posting.current) return;
    posting.current = method !== "list";
    const current = ++revision.current;
    setBusy(true);
    setError(false);
    setNotice("");
    try {
      const response = await fetch(`${BASE}/sessions/${encodeURIComponent(sid)}/cua-access/${method}`, {
        method: "POST", headers: { ...H, "X-Cua-Session": sid }, body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error();
      const next: Access = await response.json();
      if (current !== revision.current) return;
      const pending = next.pending.filter(c => c.session_id === sid);
      setView({ ...next, pending });
      if (pending.length) setOpen(true);
      if (body) {
        focus.current = true;
        setNotice(zh ? "授权已更新。未执行任何操作。" : "Access updated. No action was run.");
      }
    } catch {
      if (current === revision.current) {
        setView(undefined);
        setError(true);
      }
    } finally {
      if (current === revision.current) {
        posting.current = false;
        setBusy(false);
      }
    }
  }, [sid, zh]);

  useEffect(() => {
    if (!running) void request("list");
  }, [request, running]);
  useEffect(() => {
    const show = (event: Event) => {
      if ((event as CustomEvent).detail !== sid) return;
      previous.current = document.activeElement as HTMLElement;
      focus.current = true;
      setOpen(true);
      void request("list");
    };
    window.addEventListener(openEvent, show);
    return () => window.removeEventListener(openEvent, show);
  }, [sid, request]);
  useEffect(() => {
    if (!parked && open && focus.current && !busy) {
      heading.current?.focus();
      focus.current = false;
    }
  }, [busy, open, parked]);
  useEffect(() => {
    if (!view?.pending.length) return;
    const timeout = window.setTimeout(() => void request("list"),
      1000 * (1 + Math.min(...view.pending.map(c => c.expires_in))));
    return () => window.clearTimeout(timeout);
  }, [view, request]);

  if (!open || parked) return null;
  function close() {
    setOpen(false);
    previous.current?.focus();
  }
  const label = {
    allow: zh ? "始终允许" : "Always allow", deny: zh ? "始终拒绝" : "Always deny",
    session: zh ? "本会话允许" : "Allow for session", ask: zh ? "清除持久设置" : "Clear persistent rule",
    revoke: zh ? "撤销会话授权" : "Revoke session access",
  };
  const control = (decision: keyof typeof label, target: Card | Resource) => {
    const immediate = decision === "deny" || decision === "revoke";
    return <button type="button" className={button} disabled={busy || (running && !immediate)}
      onClick={() => "request_id" in target
        ? void request("decide", { request_id: target.request_id, decision })
        : void request("manage", { resource: target.resource, generation: target.generation, decision })}>
      {decision === "ask" && !('request_id' in target) && !target.session ? (zh ? "恢复再次询问" : "Ask again") : label[decision]}
    </button>;
  };
  return <section data-browser-access={sid} aria-labelledby="access-heading" aria-busy={busy}
    onKeyDown={e => { if (e.key === "Escape") { e.stopPropagation(); close(); } }}
    className="mx-auto mb-2 max-h-[42vh] w-full max-w-3xl shrink-0 overflow-y-auto rounded-xl border border-line bg-card p-3 text-xs leading-5 text-txt [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center gap-2">
      <h3 id="access-heading" ref={heading} tabIndex={-1} className="mr-auto text-sm font-semibold focus-visible:ring-2 focus-visible:ring-violet">
        {zh ? "浏览器授权" : "Browser access"}
      </h3>
      <button type="button" className={button} disabled={busy} onClick={() => void request("list")}>{zh ? "刷新" : "Refresh"}</button>
      <button type="button" className={button} onClick={close}>{zh ? "收起" : "Close"}</button>
    </div>
    <p>{zh ? "根会话与其标准委派任务" : "Root chat and its standard delegates"} · <code>{sid}</code></p>
    <p>{zh ? "连接授权可查看标签来源。站点授权允许读取页面和操作已登录账号，仍需遵守工具审批。持久设置适用于本机所有会话。" : "Connection access reveals tab origins. Site access permits reading pages and acting on signed-in accounts. Tool approvals still apply. Persistent rules affect all local chats."}</p>
    {running && <p role="status">{zh ? "等待当前任务和委派结束后再允许。" : "Wait for this turn and delegates to finish before granting access."}</p>}
    {error && <p role="alert">{zh ? "状态未确认。请在本机根会话保持连接，等待任务结束后刷新。过期请求需重新观察。" : "Status unconfirmed. Stay connected in the local root chat, then refresh after tasks finish. Observe again for expired requests."}</p>}
    <p role="status">{busy ? (zh ? "正在核对…" : "Checking…") : notice}</p>
    {view?.pending.map(card => <article key={card.request_id} className="mt-2 border-t border-line pt-2">
      <strong>{zh ? "待授权" : "Access requested"} · {card.tool} {card.action} {card.tab_id != null && `#${card.tab_id}`}</strong>
      <Impact name={card.tool} action={card.action} />
      {card.resources.map(key => <div key={key}>
        {card.missing.includes(key) ? (zh ? "本次授权" : "Grant applies to") : (zh ? "已有授权" : "Already allowed")} · <code dir="ltr">{key}</code>
      </div>)}
      <div className="mt-2 flex flex-wrap gap-2">{control("session", card)}{control("allow", card)}{control("deny", card)}</div>
    </article>)}
    {view && !view.pending.length && <p>{zh ? "当前没有待授权请求。" : "No pending requests."}</p>}
    {view && <button type="button" className={`${button} my-2`} disabled={running || busy || hasDraft} onClick={() => {
      setOpen(false);
      draft(zh ? "仅重新观察浏览器标签来源，先报告当前目标和状态。不要点击、输入、导航或重放之前的动作。" : "Only inspect browser tab origins and report the current target and state. Do not click, type, navigate or replay prior actions.");
    }}>{zh ? "起草只读检查请求（不发送）" : "Draft a read-only check (no send)"}</button>}
    {view && hasDraft && <p>{zh ? "请先保留或清空现有草稿。" : "Save or clear your current draft first."}</p>}
    {view?.resources.map(row => <article key={row.resource} className="mt-2 border-t border-line pt-2">
      <code dir="ltr">{row.resource}</code>
      <p>{row.decision !== "ask" && label[row.decision]} {row.session && label.session}</p>
      <div className="mt-1 flex flex-wrap gap-2">
        {row.session && control("revoke", row)}
        {row.decision !== "ask" && control("ask", row)}
        {row.decision !== "allow" && control("allow", row)}
        {row.decision !== "deny" && control("deny", row)}
      </div>
    </article>)}
  </section>;
}
