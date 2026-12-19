"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { ConfirmModal } from "@/components/ConfirmModal";
import { ChevronDown, ChevronRight } from "lucide-react";
import { BASE, H, jsonStrict } from "@/lib/api/core";
import { PANEL_PAD_X, PanelHeader } from "./PanelHeader";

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

const button = "[@media(pointer:coarse)]:min-h-[var(--ui-touch-target,44px)] min-h-[var(--ui-action-h,28px)] rounded px-2 font-medium text-violet hover:underline focus-visible:outline focus-visible:outline-violet disabled:opacity-50";
// 资源摘要默认展开（有持有/待核对资源时必须直接可见、可键盘到达）；用户收起后
// 仅在资源清空时回到折叠态，避免下一条资源悄悄藏在收起的摘要后。
const EXPAND_KEY = "ginno:right:resources:expanded";

// Mounted with a session key. Authority comes only from a fresh server snapshot.
export function SessionResources({ sessionId }: { sessionId: string }) {
  const t = useTranslations("chat.resources");
  // 「展开/收起」摘要文案归 right 词典（右栏紧凑化，ui-style.md 右侧面板）。
  const tr = useTranslations("right.resources");
  const url = `${BASE}/sessions/${encodeURIComponent(sessionId)}/resources`;
  const [rows, setRows] = useState<Resource[]>([]);
  const [target, setTarget] = useState<Resource>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<number>();
  const [released, setReleased] = useState("");
  const [expanded, setExpanded] = useState(() => {
    try { return localStorage.getItem(EXPAND_KEY) !== "0"; } catch { return true; }
  });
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
  // A server reason is already written for the user; the rest is local guidance.
  const explanation = (row: Resource) => row.reason || (row.state === "protected" ? t("protected")
    : !allowed(row) ? t("lost") : t(`explain.${row.kind}`));
  const label = (r: Resource) => (allowed(r) === "retry" ? t("afterCheck") : "") + t(`verb.${r.kind}`);
  if (error === 404) return null;
  const summary = busy ? t("checking") : error !== undefined ? (
    error === 409 ? t("busy")
    : error === 403 ? t("forbidden")
    : t("unknown"))
    : released ? `${t("state.released")} · ${released}` : !rows.length ? t("nothing") : null;
  return <section data-session-resources={sessionId} data-expanded={expanded} className={`border-b border-line pb-2 text-xs text-txt [overflow-wrap:anywhere] ${PANEL_PAD_X}`}>
    <PanelHeader
      title={t("title")}
      count={rows.length > 0 ? rows.length : undefined}
      countLabel={tr("summary", { n: rows.length })}
      actions={<button type="button" disabled={busy} className={button} onClick={() => void request()}>{t("refresh")}</button>}
      style={{ paddingTop: 4, minWidth: 0 }}
    />
    <button
      type="button"
      aria-expanded={expanded}
      aria-controls={`session-resources-list-${sessionId}`}
      data-testid="session-resources-toggle"
      onClick={() => setExpanded((v) => { try { localStorage.setItem(EXPAND_KEY, v ? "0" : "1"); } catch {} return !v; })}
      className="[@media(pointer:coarse)]:min-h-[var(--ui-touch-target,44px)] flex w-full items-center gap-1 rounded text-left text-muted hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet"
    >
      {expanded ? <ChevronDown className="h-3.5 w-3.5 shrink-0" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0" />}
      <span className="min-w-0 flex-1 truncate">{tr("summary", { n: rows.length })}</span>
    </button>
    <p role="status" className="text-muted">{summary}</p>
    {expanded && rows.length > 0 && <div id={`session-resources-list-${sessionId}`} className="space-y-1">
    {rows.map(row => <div key={row.generation} data-resource-state={row.state} className="rounded-md bg-card/50 p-2 leading-5">
      <div className="font-medium">{t(`kind.${row.kind}`)} · {t(`state.${row.state}`)}</div>
      <code className="break-all">{row.resource_id}</code>
      <p role={row.state === "quarantined" ? "status" : undefined}>{explanation(row)}</p>
      {allowed(row) && <button className={button} type="button" disabled={busy || error !== undefined} onClick={() => setTarget(row)}>{label(row)}</button>}
    </div>)}</div>}
    {target && <ConfirmModal title={label(target)} confirmLabel={t(`verb.${target.kind}`)}
      message={`${target.resource_id} · ${t("interrupt")}`}
      onCancel={() => setTarget(undefined)} onConfirm={() => { setTarget(undefined); void request(target); }} />}
  </section>;
}
