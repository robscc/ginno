"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ShieldCheck } from "lucide-react";
import { grantFor, grantsChanged, isRemembered, setRemembered } from "./appGrants";
import { useTranslations } from "next-intl";
import { getMcpToolUi, mcpAppCall, type McpToolUiPayload } from "@/lib/api/mcpApps";
import { validView, type McpAppTarget } from "./workspace";
import { McpAppBridge } from "@/lib/mcpAppBridge";
import type { McpAppDisplayResult, McpAppResult, McpToolUiInfo } from "@/lib/mcpApps";

// Per-tab transient presentation state. Never persisted or shared with the model.
const viewState = new WeakMap<McpAppTarget, string>();

type ViewProps = {
  viewTarget?: McpAppTarget;
  onDocumentClosed?: () => void;
  onOpenView?: (view?: McpAppTarget["view"]) => void;
};

export function McpAppFrame({ app, result, className, onCallResult, ...view }: ViewProps & {
  app: McpToolUiInfo;
  result: McpAppDisplayResult;
  className?: string;
  onCallResult?: (result: McpAppResult) => void;
}) {
  const t = useTranslations("chat.mcpApp");
  const { server, tool, resourceUri } = app;
  const [attempt, setAttempt] = useState(0);
  const [ui, setUi] = useState<McpToolUiPayload | null>();
  useEffect(() => {
    let current = true;
    setUi(undefined);
    getMcpToolUi(server, tool).then((payload) => {
      if (current) setUi(payload && (!payload.resourceUri || payload.resourceUri === resourceUri) ? payload : null);
    }, () => {
      if (current) setUi(null);
    });
    return () => { current = false; };
  }, [server, tool, resourceUri, attempt]);

  return (
    <div className={`flex min-h-0 flex-col overflow-hidden ${className ?? ""}`}>
      {ui ? (
        <McpAppDocument key={attempt} {...view} ui={ui} result={result} onCallResult={onCallResult} />
      ) : (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 p-4 text-center text-sm text-muted">
          <p role="status">{t(ui === null ? "unavailable" : "loading")}</p>
          {ui === null && (
            <button type="button" className="rounded-md border border-line2 px-3 py-2 hover:bg-card2"
              onClick={() => setAttempt((value) => value + 1)}>{t("retry")}</button>
          )}
        </div>
      )}
    </div>
  );
}

function McpAppDocument({ ui, result, onCallResult, viewTarget, onOpenView, onDocumentClosed }: ViewProps & {
  ui: McpToolUiPayload;
  result: McpAppDisplayResult;
  onCallResult?: (result: McpAppResult) => void;
}) {
  const t = useTranslations("chat.mcpApp");
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const bridgeRef = useRef<McpAppBridge | null>(null);
  const propsRef = useRef({ result, onCallResult, onOpenView, onDocumentClosed });
  const approval = useRef<((ok: boolean) => void) | null>(null);
  const modal = useRef<HTMLDialogElement>(null);
  const [pending, setPending] = useState<{ name: string; args: Record<string, unknown> }>();
  const grant = useMemo(() => grantFor(ui), [ui]);
  const [remembered, setGranted] = useState(() => isRemembered(grant));
  const [storageError, setStorageError] = useState(false);
  useEffect(() => {
    const sync = () => setGranted(isRemembered(grant));
    sync();
    window.addEventListener("storage", sync);
    window.addEventListener(grantsChanged, sync);
    return () => {
      window.removeEventListener("storage", sync);
      window.removeEventListener(grantsChanged, sync);
    };
  }, [grant]);
  function remember(allow: boolean) {
    if (allow && !approval.current) return;
    const ok = setRemembered(grant, allow);
    setStorageError(!ok);
    if (ok && allow) decide(true);
  }
  function decide(ok: boolean) {
    const resolve = approval.current;
    approval.current = null;
    modal.current?.close();
    setStorageError(false);
    setPending(undefined);
    resolve?.(ok);
  }
  useEffect(() => {
    if (pending && modal.current && !modal.current.open) modal.current.showModal();
  }, [pending]);
  const delivery = useRef<{
    loads: number;
    ready: boolean;
    initialized: boolean;
    fallback?: number;
    last?: McpAppDisplayResult;
  }>({ loads: 0, ready: false, initialized: false });
  const [navigated, setNavigated] = useState(false);
  const permissions = (ui.permissions ?? []).filter((permission) => typeof permission === "string" && permission);
  const state = delivery.current;

  useLayoutEffect(() => {
    propsRef.current = { result, onCallResult, onOpenView, onDocumentClosed };
  }, [result, onCallResult, onOpenView, onDocumentClosed]);

  useLayoutEffect(() => {
    const target = iframeRef.current?.contentWindow;
    if (!target) return;
    const bridge = new McpAppBridge({
      targetWindow: target,
      viewId: viewTarget?.view?.id,
      subviews: !!propsRef.current.onOpenView,
      beforeCall: (name, args) => new Promise<boolean>(resolve => {
        if (approval.current || !iframeRef.current?.getClientRects().length) return resolve(false);
        // Read on every dispatch, including items that were queued before the user chose Always.
        if (isRemembered(grant)) return resolve(true);
        let data: Record<string, unknown>;
        try { data = JSON.parse(JSON.stringify(args)); } catch { return resolve(false); }
        approval.current = resolve;
        setPending({ name, args: data });
      }),
      postToApp: (message) => target.postMessage(message, "*"),
      callMcp: (name, args) => mcpAppCall(ui.server, name, args, undefined, ui.sourceVersion),
      theme: document.documentElement.classList.contains("light") ? "light" : "dark",
      onInitialized: () => {
        if (state.initialized) return;
        state.initialized = true;
        const saved = viewTarget && viewState.get(viewTarget);
        if (saved) target.postMessage({ jsonrpc: "2.0", method: "io.ginno/restore-view-state", params: saved }, "*");
        window.clearTimeout(state.fallback);
        state.ready = true;
        state.last = propsRef.current.result;
        bridge.pushData(state.last);
      },
      onCallResult: (update) => {
        // The bridge already delivered this callback result to the iframe.
        state.last = update.result;
        propsRef.current.onCallResult?.(update);
      },
    });
    bridgeRef.current = bridge;
    const themeObserver = new MutationObserver(() => {
      if (!state.initialized || !iframeRef.current || state.loads > 1) return;
      const theme = document.documentElement.classList.contains("light") ? "light" : "dark";
      target.postMessage({ jsonrpc: "2.0", method: "ui/notifications/host-context-changed", params: { theme } }, "*");
    });
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
    const receive = (event: MessageEvent) => {
      if (event.source !== target || state.loads > 1) return;
      if (ui.server === "dingdocs" && state.initialized && event.data?.method === "io.ginno/document-closed") {
        propsRef.current.onDocumentClosed?.();
        return;
      }
      if (event.data?.method === "io.ginno/view-state") {
        const data = event.data.params;
        if (viewTarget && state.initialized && typeof data === "string" && data.length <= 2048) {
          viewState.set(viewTarget, data);
        }
        return;
      }
      // Only a subview of the same resource can be requested. Never accept a URL,
      // another service, launch arguments, or a command from the iframe.
      if (event.data?.method === "io.ginno/open-view") {
        if (!state.ready || approval.current || !iframeRef.current?.getClientRects().length
            || !navigator.userActivation?.isActive) return;
        const view = event.data.params;
        if (view === null) propsRef.current.onOpenView?.();
        else if (validView(view)) propsRef.current.onOpenView?.({ id: view.id, title: view.title });
        return;
      }
      bridge.handleMessage(event);
    };
    window.addEventListener("message", receive);
    return () => {
      themeObserver.disconnect();
      window.removeEventListener("message", receive);
      window.clearTimeout(state.fallback);
      bridge.dispose();
      approval.current?.(false);
      approval.current = null;
      bridgeRef.current = null;
    };
  }, [ui.server, ui.sourceVersion, state, viewTarget, grant]);

  useEffect(() => {
    if (state.ready && state.last !== result) {
      state.last = result;
      bridgeRef.current?.pushData(result);
    }
  }, [result, state]);

  return (
    <>
      {pending && <dialog ref={modal} onCancel={() => decide(false)} aria-label={t("confirmCall")}
        className="m-auto max-h-[90vh] w-[min(29rem,92vw)] overflow-y-auto rounded-xl border border-line bg-panel p-4 text-txt shadow-xl backdrop:bg-black/45">
        <p className="mb-2 font-semibold">{t("confirmCall")}</p>
        <p className="break-all text-sm">{ui.server} · <bdi>{pending.name}</bdi></p>
        <div className="my-3 max-h-[42vh] overflow-auto rounded-md bg-base p-3 text-sm">
          {Object.keys(pending.args).length === 0 ? <span className="text-muted">{t("noArguments")}</span> : <>
            <dl className="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-x-3 gap-y-2 break-all">
              {Object.entries(pending.args).map(([key, value]) => <div key={key} className="contents">
                <dt className="text-muted"><bdi>{key}</bdi></dt>
                <dd className="selectable whitespace-pre-wrap"><bdi>{JSON.stringify(value)}</bdi></dd>
              </div>)}
            </dl>
            <details className="mt-3 border-t border-line pt-2 text-xs text-muted">
              <summary className="cursor-pointer">{t("callDetails")}</summary>
              <pre className="selectable mt-2 whitespace-pre-wrap break-all">{JSON.stringify(pending.args, null, 2)}</pre>
            </details>
          </>}
        </div>
        {grant && <p className="mb-3 break-words text-xs leading-5 text-muted">{t("alwaysHint", { app: ui.server })}</p>}
        {storageError && <p role="alert" className="mb-3 text-xs text-red">{t("grantSaveFailed")}</p>}
        <div className="flex flex-wrap items-center justify-end gap-2 text-sm">
          <button type="button" className="mr-auto rounded-md border border-line px-3 py-1.5" onClick={() => decide(false)}>{t("cancel")}</button>
          {grant && <button type="button" className="rounded-md border border-violet/30 px-3 py-1.5 text-violet hover:bg-violet/10"
            onClick={() => remember(true)}>{t("allowAlways")}</button>}
          <button type="button" className="rounded-md bg-violet px-3 py-1.5 text-white" onClick={() => decide(true)}>{t("allowOnce")}</button>
        </div>
      </dialog>}
      {remembered && !pending && <div className="flex shrink-0 flex-wrap items-center gap-x-2 border-b border-line bg-panel px-3 py-1 text-xs text-muted">
        <ShieldCheck size={14} aria-hidden className="text-violet" />
        <span>{t("allAllowed")}</span>
        <button type="button" className="ml-auto rounded px-2 py-1 text-violet hover:bg-violet/10" onClick={() => remember(false)}>
          {t("revokeAlways")}
        </button>
        {storageError && <span className="w-full text-red" role="alert">{t("grantRevokeFailed")}</span>}
      </div>}
      {permissions.length > 0 && (
        <p className="shrink-0 border-b border-line px-3 py-2 text-xs text-muted">
          {t("permissions", { perms: permissions.join(", ") })}
        </p>
      )}
      {navigated ? <p role="status" className="p-4 text-sm text-muted">{t("unavailable")}</p> : (
        <iframe ref={iframeRef} title={`MCP App · ${ui.server}`} sandbox="allow-scripts" srcDoc={ui.html}
          allow={permissions.length ? permissions.join("; ") : undefined}
          className="block min-h-0 w-full flex-1 border-0"
          onLoad={() => {
            state.loads += 1;
            if (state.loads > 1) {
              // A replacement document shares the WindowProxy. Retire its bridge.
              window.clearTimeout(state.fallback);
              bridgeRef.current?.dispose();
              decide(false);
              setNavigated(true);
            } else if (!state.initialized) {
              // Legacy apps that listen for results without a UI handshake.
              state.fallback = window.setTimeout(() => {
                state.ready = true;
                state.last = propsRef.current.result;
                bridgeRef.current?.pushData(state.last);
              }, 300);
            }
          }} />
      )}
    </>
  );
}
