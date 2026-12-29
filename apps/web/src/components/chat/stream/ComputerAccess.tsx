"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { BASE, H } from "@/lib/api/core";
import { receipt } from "../actionEvidence";
import { ActionNotice } from "../blocks/ActionNotice";

const eventName = "ginno:computer-access";
const button = "min-h-11 rounded-lg border border-line2 bg-card px-3 text-xs text-txt hover:bg-hover focus-visible:ring-2 focus-visible:ring-violet disabled:opacity-50";
const closeButton = "min-h-ui-action rounded-md border border-line2 bg-card px-2 text-xs text-txt hover:bg-hover focus-visible:ring-2 focus-visible:ring-violet [@media(pointer:coarse)]:min-h-ui-touch [@media(pointer:coarse)]:min-w-ui-touch";
const field = "min-h-11 min-w-0 max-w-full rounded-lg border border-line2 bg-card px-2 text-txt focus-visible:ring-2 focus-visible:ring-violet";
type Backend = "native" | "dsh";
type Command = "status" | "enable" | "select" | "authorize" | "execute" | "stop" | "revoke" | "takeover";
type View = {
  stage: "off" | "probe" | "select" | "authorize" | "granted" | "executing" | "closed";
  backend?: Backend; generation?: string; busy?: boolean; code?: string; result?: string;
  windows?: { window: string; bounds: number[] }[]; window?: string; operation?: string;
  outcome?: string; evidence?: unknown;
};
const errorKeys = {
  NOT_INSTALLED: "errors.NOT_INSTALLED",
  UNSUPPORTED: "errors.UNSUPPORTED",
  UNTRUSTED_PATH: "errors.UNTRUSTED_PATH",
  INVALID_SIGNATURE: "errors.INVALID_SIGNATURE",
  SIGNATURE_UNSUPPORTED: "errors.SIGNATURE_UNSUPPORTED",
  AX_DENIED: "errors.AX_DENIED",
  AX_READ: "errors.AX_READ",
  TREE_LIMIT: "errors.TREE_LIMIT",
  NO_GRANT: "errors.NO_GRANT",
  IPC_FAILED: "errors.IPC_FAILED",
  BAD_REPLY: "errors.BAD_REPLY",
  BAD_FRAME: "errors.BAD_FRAME",
  BAD_PREPARE: "errors.BAD_PREPARE",
  NATIVE_ERROR: "errors.NATIVE_ERROR",
  OFFSCREEN: "errors.OFFSCREEN",
  NO_DISPLAY: "errors.NO_DISPLAY",
  STALE_PROCESS: "errors.STALE_PROCESS",
  STALE_PREPARE: "errors.STALE_PREPARE",
  FAILED: "errors.FAILED",
  STALE_APP: "errors.STALE_APP",
  NO_APP: "errors.NO_APP",
  MULTIPLE_APPS: "errors.MULTIPLE_APPS",
  NO_WINDOW: "errors.NO_WINDOW",
  NO_SCROLL: "errors.NO_SCROLL",
  unsupported: "errors.unsupported",
  exit: "errors.exit",
  timeout: "errors.timeout",
  operation: "errors.operation",
  profile: "errors.profile",
  grant: "errors.grant",
  TCC: "errors.TCC",
  LOCKED: "errors.LOCKED",
  protocol: "errors.protocol",
  STALE: "errors.STALE",
  BUSY: "errors.BUSY",
  CONNECTION: "errors.CONNECTION",
  IDLE: "errors.IDLE",
} as const;
function knownError(code: string): code is keyof typeof errorKeys {
  return Object.hasOwn(errorKeys, code);
}


export function ComputerAccessLink({ sid, connector = false, beforeOpen }: { sid?: string | null; connector?: boolean; beforeOpen?: () => void }) {
  const t = useTranslations("chat.computerAccess");
  const router = useRouter();
  return <button type="button" disabled={!sid} className="rounded-md px-2 py-1 text-xs text-muted hover:text-txt focus-visible:ring-2 focus-visible:ring-violet disabled:opacity-50"
    onClick={() => {
      beforeOpen?.(); // Return focus to the persistent trigger before the panel records it.
      if (connector) router.push("/");
      window.dispatchEvent(new CustomEvent(eventName, { detail: sid }));
    }}>
    {t("title")}
    {connector && (!sid ? (t("openLocal")) : (t("current")))}
  </button>;
}

export function ComputerAccess({ sid, running, parked }: { sid: string; running: boolean; parked: boolean }) {
  const t = useTranslations("chat.computerAccess");
  const [open, setOpen] = useState(false);
  const [backend, setBackend] = useState<Backend>("native");
  const [view, setView] = useState<View>();
  const [pending, setPending] = useState<Command>();
  const [pid, setPid] = useState("");
  const [launch, setLaunch] = useState(false);
  const [target, setTarget] = useState("");
  const [scope, setScope] = useState("observe");
  const [error, setError] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  const previous = useRef<HTMLElement | null>(null);
  const revision = useRef(0);
  const generation = useRef<string>();
  const inFlight = useRef<Command>();
  const active = !!view && !["off", "closed"].includes(view.stage);
  const request = useCallback(async (command: Command, data = {}) => {
    // Only a cancellation may supersede a mutation. Ignore late replies after stop.
    const cancel = ["revoke", "stop", "takeover"].includes(command);
    if (inFlight.current && !(cancel || (inFlight.current === "status" && command !== "status"))) return;
    const token = ++revision.current;
    inFlight.current = command;
    if (command !== "status") setPending(command);
    if (command === "enable") setView({ stage: "off" });
    try {
      const response = await fetch(`${BASE}/sessions/${encodeURIComponent(sid)}/computer-use`, {
        method: "POST", headers: { ...H, "X-Cua-Session": sid }, body: JSON.stringify({ command, ...data }),
        signal: AbortSignal.timeout(50000),
      });
      if (!response.ok) throw new Error(response.status === 409 ? "IDLE" : "CONNECTION");
      const next: View = await response.json();
      if (revision.current !== token) return;
      if (!next.stage || next.code === "BUSY") throw new Error(next.code || "CONNECTION");
      if (!["off", "closed"].includes(next.stage) && (!next.generation || !next.backend ||
        (command !== "status" && "backend" in data && next.backend !== data.backend))) {
        throw new Error("CONNECTION");
      }
      if (next.backend) setBackend(next.backend);
      if (command !== "status" || next.generation !== generation.current) {
        setTarget(""); setScope("observe"); setLaunch(false); setPid("");
      }
      generation.current = next.generation;
      setError("");
      setView(next);
    } catch (e) {
      if (revision.current === token) setError(e instanceof Error && knownError(e.message) ? e.message : "CONNECTION");
    } finally {
      if (revision.current === token) {
        inFlight.current = undefined;
        setPending(undefined);
        if (command !== "status") heading.current?.focus();
      }
    }
  }, [sid]);
  useEffect(() => {
    const show = (event: Event) => {
      if ((event as CustomEvent).detail !== sid) return;
      previous.current = document.activeElement as HTMLElement;
      setOpen(true);
      if (!open) { setView(undefined); setError(""); void request("status"); }
      else heading.current?.focus();
    };
    window.addEventListener(eventName, show);
    return () => window.removeEventListener(eventName, show);
  }, [sid, request, open]);
  useEffect(() => { if (open && !parked) heading.current?.focus(); }, [open, parked]);
  useEffect(() => {
    if (!open || !active || pending || error) return;
    const timer = window.setInterval(() => void request("status"), 1500);
    return () => window.clearInterval(timer);
  }, [open, active, pending, error, request]);

  if (!open) return null;
  const stage = view?.stage;
  const busy = !!pending || view?.busy || stage === "executing" || stage === "probe";
  // While a question or permission is parked, keep only the emergency controls.
  if (parked && !active && !busy && !error) return null;
  const locked = !!(busy || running || error);
  const canClose = !busy && !active;
  function close() { if (canClose) { setOpen(false); previous.current?.focus(); } }
  const result = view?.result?.split(" ")[0];
  const code = error || view?.code || result;
  const evidence = receipt(view?.evidence);
  const warning = code && !code.startsWith("OBSERVED") && !code.startsWith("DISPATCHED_") && code !== "SCROLL_POSITION_INCREASED" && code !== "OUTCOME_UNKNOWN";
  const selected = view?.windows?.find(w => w.window === (view.window || target));
  const observe = t("observe");
  const scroll = t("scroll");
  const identity = { backend, generation: view?.generation };
  const cancel = (command: Command, label: string) => <button type="button" className={button}
    disabled={pending === "stop" || pending === "revoke" || pending === "takeover"} onClick={() => void request(command)}>{label}</button>;
  return <section data-computer-access={sid} aria-labelledby="computer-heading" onKeyDown={e => {
    if (e.key === "Escape") { e.stopPropagation(); close(); }
  }} className="mx-auto mb-2 max-h-[48vh] w-full min-w-0 max-w-3xl shrink-0 space-y-2 overflow-y-auto rounded-xl border border-line bg-card p-3 text-xs leading-5 text-txt [overflow-wrap:anywhere]">
    <div className="sticky top-0 z-10 flex flex-wrap items-center gap-2 bg-card">
      <h3 ref={heading} id="computer-heading" tabIndex={-1} className="mr-auto text-sm font-semibold focus-visible:ring-2 focus-visible:ring-violet">{t("title")}</h3>
      {canClose && <button type="button" className={closeButton} onClick={close}>{t("close")}</button>}
      {(busy || error) && cancel("stop", t("stop"))}
      {active && !busy && !error && cancel("revoke", stage === "granted" ? (t("revoke")) : (t("deny")))}
      {(active || busy) && cancel("takeover", t("takeOver"))}
    </div>
    {!parked && <>
    <p>{t("local")} · <code>{sid}</code> · TextEdit · {backend === "native" ? (t("native")) : "DSH"}</p>
    <div role="status">
      {error ? null : busy ? t("pending") :
        !view ? t("checking") : active ? t("enabled") : t("disabled")}
      {view?.outcome === "unknown" || (stage === "closed" && !evidence)
        ? t("unknown")
        : <ActionNotice evidence={view?.evidence} hasDiagnostic={!!warning} />}
      {result && !warning && <code>{result}</code>}
    </div>
    {warning && <p role="alert"><code>{code}</code> · {knownError(code) ? t(errorKeys[code]) : t("fallback")}</p>}
    {error && <button type="button" className={button} onClick={() => void request("status")}>{t("refresh")}</button>}
    {running && <p>{t("waiting")}</p>}
    {view && !active && !error && <fieldset disabled={locked} className="min-w-0">
      <legend>{t("backend")}</legend>
      <div className="flex flex-wrap items-center gap-2">
        {(["native", "dsh"] as const).map(b => <label key={b} className="flex min-h-11 items-center gap-2"><input type="radio" name="computer-backend" checked={backend === b} onChange={() => setBackend(b)} />{b === "native" ? (t("native")) : "DSH"}</label>)}
        <button type="button" className={button} onClick={() => void request("enable", { backend })}>{t("enable")}</button>
      </div>
      <p>{backend === "native" ? (t("nativeRequirements")) : (t("dshRequirements"))}</p>
      <p>{t("observeAgain")}</p>
    </fieldset>}
    {stage === "select" && <fieldset disabled={locked} className="flex min-w-0 flex-wrap items-center gap-2">
      <legend>{t("selectInfo")}</legend>
      {backend === "native" ? <>
        <button type="button" className={button} onClick={() => void request("select", identity)}>
          {t("findWindows")}
        </button>
        <span className="text-muted">{t("openOnly")}</span>
        <details className="w-full">
          <summary className="cursor-pointer py-2">{t("manual")}</summary>
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex min-w-0 flex-wrap items-center gap-2">{t("pid")}<input className={field} inputMode="numeric" value={pid} onChange={e => setPid(e.target.value)} /></label>
            <button type="button" className={button} disabled={!/^[1-9]\d{0,8}$/.test(pid) || Number(pid) < 2} onClick={() => void request("select", { ...identity, pid: Number(pid) })}>{t("listWindows")}</button>
          </div>
        </details>
      </> : <>
        <label className="flex min-h-11 items-center gap-2"><input type="checkbox" checked={launch} onChange={e => setLaunch(e.target.checked)} />{t("launch")}</label>
        <button type="button" className={button} disabled={!launch} onClick={() => void request("select", { ...identity, allow_launch: true })}>{t("selectWindow")}</button>
      </>}
    </fieldset>}
    {stage === "authorize" && <fieldset disabled={locked} className="flex min-w-0 flex-wrap items-center gap-2">
      <legend>{t("grantInfo")}</legend>
      <select className={field} aria-label={t("window")} value={target} onChange={e => { setTarget(e.target.value); setScope("observe"); }}>
        <option value="">{t("chooseWindow")}</option>
        {view?.windows?.map(w => <option key={w.window} value={w.window}>{t("position")} {w.bounds.slice(0, 2).join(", ")} · {t("size")} {w.bounds.slice(2).join(" × ")}</option>)}
      </select>
      <select className={field} aria-label={t("scope")} value={scope} onChange={e => setScope(e.target.value)}><option value="observe">{observe}</option><option value="scroll_down">{scroll}</option></select>
      <button type="button" className={button} disabled={!selected} onClick={() => void request("authorize", { ...identity, window: target, operation: scope })}>{t("confirm")}</button>
    </fieldset>}
    {(stage === "granted" || stage === "executing") && <div className="flex flex-wrap items-center gap-2">
      <strong>{t("single")} · {selected?.bounds.join(", ")} · {view?.operation === "observe" ? observe : scroll}</strong>
      {stage === "granted" && <button type="button" disabled={locked || !selected} className={button} onClick={() => void request("execute", identity)}>{t("execute")}</button>}
    </div>}
    </>}
  </section>;
}
