"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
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

const button = "min-h-11 rounded px-2 font-medium text-violet hover:underline focus-visible:outline focus-visible:outline-violet disabled:opacity-50";

// Mounted with a session key. Authority comes only from a fresh server snapshot.
export function SessionResources({ sessionId }: { sessionId: string }) {
  const t = useTranslations("chat.resources");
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
  // A server reason is already written for the user; the rest is local guidance.
  const explanation = (row: Resource) => row.reason || (row.state === "protected" ? t("protected")
    : !allowed(row) ? t("lost") : t(`explain.${row.kind}`));
  const label = (r: Resource) => (allowed(r) === "retry" ? t("afterCheck") : "") + t(`verb.${r.kind}`);
  if (error === 404) return null;
  return <section data-session-resources={sessionId} className="border-b border-line px-4 py-2 text-xs text-txt [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-sm font-semibold">{t("title")}</h2>
      <button type="button" disabled={busy} className={button} onClick={() => void request()}>{t("refresh")}</button>
    </div>
    <p role="status" className="text-muted">
      {busy ? t("checking") : error !== undefined ? (
        error === 409 ? t("busy")
        : error === 403 ? t("forbidden")
        : t("unknown"))
        : released ? `${t("state.released")} · ${released}` : !rows.length ? t("nothing") : null}
    </p>
    {rows.map(row => <div key={row.generation} data-resource-state={row.state} className="mt-2 rounded-lg border border-line bg-card p-2 leading-5">
      <div className="font-medium">{t(`kind.${row.kind}`)} · {t(`state.${row.state}`)}</div>
      <code>{row.resource_id}</code>
      <p role={row.state === "quarantined" ? "status" : undefined}>{explanation(row)}</p>
      {allowed(row) && <button className={button} type="button" disabled={busy || error !== undefined} onClick={() => setTarget(row)}>{label(row)}</button>}
    </div>)}
    {target && <ConfirmModal title={label(target)} confirmLabel={t(`verb.${target.kind}`)}
      message={`${target.resource_id} · ${t("interrupt")}`}
      onCancel={() => setTarget(undefined)} onConfirm={() => { setTarget(undefined); void request(target); }} />}
  </section>;
}
