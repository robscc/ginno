"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useLocale } from "next-intl";
import { ConfirmModal } from "@/components/ConfirmModal";
import { BASE, H, jsonStrict } from "@/lib/api/core";

interface Resource {
  session_id: string;
  kind: "browser_tab" | "shell" | "mcp_scope";
  resource_id: string;
  generation: string;
  state: "held" | "releasing" | "quarantined" | "released" | "protected";
  reason: string;
  actions: ("release" | "retry")[];
}

function allowed(row: Resource) {
  if (row.state === "held" && row.actions.includes("release")) return "release";
  if (row.state === "quarantined" && row.actions.includes("retry")) return "retry";
}

function explanation(row: Resource, zh: boolean) {
  if (!row.reason) return null;
  if (zh) return row.reason;
  if (row.state === "protected") return "Control has passed back or the identity changed. Check manually.";
  if (!allowed(row)) return "Ownership can no longer be confirmed. Check the original browser or process manually.";
  return {
    shell: "Exit not confirmed. Check the process before stopping it again.",
    browser_tab: "Close not confirmed. Control paused. Check the browser before closing again.",
    mcp_scope: "Session connection cleanup unconfirmed. Use is paused until disconnected.",
  }[row.kind];
}

const button = "min-h-11 rounded px-2 font-medium text-violet hover:underline focus-visible:outline focus-visible:outline-violet disabled:opacity-50";

// Mounted with a session key. Authority comes only from a fresh server snapshot.
export function SessionResources({ sessionId }: { sessionId: string }) {
  const zh = useLocale().startsWith("zh");
  const url = `${BASE}/sessions/${encodeURIComponent(sessionId)}/resources`;
  const [rows, setRows] = useState<Resource[]>([]);
  const [target, setTarget] = useState<Resource>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<number>();
  const [released, setReleased] = useState("");
  const lock = useRef(false);
  const request = useCallback(async (row?: Resource) => {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    setError(undefined);
    setReleased("");
    try {
      if (!row) {
        const list = await jsonStrict<Resource[]>(url);
        setRows(list.filter(r => r.session_id === sessionId && r.state !== "released"));
        return;
      }
      const { kind, generation, resource_id } = row;
      const action = allowed(row);
      if (!action || row.session_id !== sessionId) throw new Error();
      const next = await jsonStrict<Resource>(`${url}/release`, {
        method: "POST", headers: H, body: JSON.stringify({ kind, generation, resource_id, action }),
      });
      if (next.session_id !== sessionId || next.generation !== generation || next.kind !== kind || next.resource_id !== resource_id) throw new Error();
      setRows(old => old.map(r => r.generation === generation ? next : r).filter(r => r.state !== "released"));
      if (next.state === "released") setReleased(resource_id);
    } catch (e) {
      setError((e as { ginnoStatus?: number }).ginnoStatus ?? 0);
    } finally {
      setBusy(false);
      lock.current = false;
    }
  }, [sessionId, url]);
  useEffect(() => { void request(); }, [request]);
  const kinds = zh ? { shell: "后台任务", browser_tab: "浏览器标签", mcp_scope: "专用 MCP 连接" }
    : { shell: "Background task", browser_tab: "Browser tab", mcp_scope: "Private MCP connection" };
  const verbs = zh ? { shell: "停止任务", browser_tab: "关闭标签", mcp_scope: "断开连接" }
    : { shell: "Stop task", browser_tab: "Close tab", mcp_scope: "Disconnect" };
  const states = zh ? { held: "持有中", releasing: "释放中", quarantined: "释放未确认", protected: "已保护", released: "已释放" }
    : { held: "Held", releasing: "Releasing", quarantined: "Release unconfirmed", protected: "Protected", released: "Released" };
  const label = (r: Resource) => (allowed(r) === "retry" ? (zh ? "核对后再次" : "After checking · ") : "") + verbs[r.kind];
  if (error === 404) return null;
  return <section data-session-resources={sessionId} className="border-b border-line px-4 py-2 text-xs text-txt [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-sm font-semibold">{zh ? "本会话资源" : "Session resources"}</h2>
      <button type="button" disabled={busy} className={button} onClick={() => void request()}>{zh ? "刷新" : "Refresh"}</button>
    </div>
    <p role="status" className="text-muted">
      {busy ? (zh ? "正在核对…" : "Checking…") : error !== undefined ? (
        error === 409 ? (zh ? "会话忙或资源已变化，操作结束后请刷新。" : "Busy or outdated. Refresh when the session is idle.")
        : error === 403 ? (zh ? "请在有操作权限的本机查看。" : "Use the authorized local device.")
        : (zh ? "状态未知，请刷新核对，不要重复操作。" : "State unknown. Refresh to inspect before acting."))
        : released ? `${states.released} · ${released}` : !rows.length ? (zh ? "暂无持有资源" : "No resources held") : null}
    </p>
    {rows.map(row => <div key={row.generation} data-resource-state={row.state} className="mt-2 rounded-lg border border-line bg-card p-2 leading-5">
      <div className="font-medium">{kinds[row.kind]} · {states[row.state]}</div>
      <code>{row.resource_id}</code>
      <p role={row.state === "quarantined" ? "status" : undefined}>{explanation(row, zh)}</p>
      {allowed(row) && <button className={button} type="button" disabled={busy || error !== undefined} onClick={() => setTarget(row)}>{label(row)}</button>}
    </div>)}
    {target && <ConfirmModal title={label(target)} confirmLabel={verbs[target.kind]}
      message={`${target.resource_id} · ${zh ? "可能中断工作或丢失未保存内容，请先检查目标。" : "This may interrupt work or discard unsaved changes. Inspect the target first."}`}
      onCancel={() => setTarget(undefined)} onConfirm={() => { setTarget(undefined); void request(target); }} />}
  </section>;
}
