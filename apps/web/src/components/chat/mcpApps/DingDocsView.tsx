"use client";

import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useLocale } from "next-intl";
import { invoke } from "@tauri-apps/api/core";
import { lease, visibleRect, type DocumentTarget, type ViewState } from "./dingdocs";
import { dingdocsCopy } from "./dingdocsCopy";

const button = "min-h-7 rounded-md px-2 text-body text-violet hover:bg-violet/10";

export function DingDocsView({ target, children }: { target?: DocumentTarget; children: ReactNode }) {
  const copy = dingdocsCopy[useLocale().startsWith("zh") ? "zh" : "en"];
  const [opened, setOpened] = useState<{ key: string; owner: number }>();
  const key = JSON.stringify(target);
  const owner = opened?.key === key ? opened?.owner : undefined;
  const [state, setState] = useState<ViewState>("loading");
  const [focus, setFocus] = useState(true);
  const mode = useRef(true);
  const surface = useRef<HTMLDivElement>(null);
  const { host, nodeId, documentRef, title } = target ?? {};
  const supported = typeof window !== "undefined" && "__TAURI_INTERNALS__" in window && /Mac/.test(navigator.platform);
  useLayoutEffect(() => { mode.current = focus; }, [focus]);
  useLayoutEffect(() => {
    const element = surface.current;
    if (!owner || !element || !host || !nodeId || !documentRef || !title) {
      setOpened(undefined);
      return;
    }
    const view = lease({ host, nodeId, documentRef, title }, request =>
      invoke<ViewState>("dingdocs_view", { owner, request }), setState);
    let frame = 0, last = -Infinity;
    const tick = (now: number) => {
      if (now - last >= 32) {
        view.update(visibleRect(element), mode.current, now);
        last = now;
      }
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    const visibility = () => {
      if (document.hidden) view.update(undefined, mode.current, performance.now());
    };
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("pagehide", view.finish);
    return () => {
      cancelAnimationFrame(frame);
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("pagehide", view.finish);
      view.finish();
    };
  }, [owner, host, nodeId, documentRef, title]);
  return <>
    {target && <div className="flex shrink-0 flex-wrap items-center gap-1 border-b border-line px-3 py-1 text-body">
      <bdi className="min-w-0 flex-1 truncate text-txt" title={title}>{title}</bdi>
      <span className="break-all text-meta text-muted" title={`/i/nodes/${nodeId}`}>{host} · …{target.nodeId.slice(-6)}</span>
      {!supported ? <span className="text-muted">{copy.unsupported}</span> : owner ? <>
        {state !== "login" && <button type="button" className={button} onClick={() => setFocus(!focus)}>{focus ? copy.restore : copy.focus}</button>}
        <button type="button" className={button} onClick={() => setOpened(undefined)}>{copy.close}</button>
        <span className="basis-full text-muted" role="status">{copy[state]}</span>
      </> : <button type="button" className={button} onClick={event => {
        if (!event.isTrusted) return;
        setFocus(true);
        setState("loading");
        setOpened({ key, owner: crypto.getRandomValues(new Uint32Array(1))[0] || 1 });
      }}>{copy.open}</button>}
    </div>}
    {owner ? <div className="min-h-0 flex-1" ref={surface} /> : children}
  </>;
}
