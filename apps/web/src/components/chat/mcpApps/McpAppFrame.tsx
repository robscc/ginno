"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { getMcpToolUi, mcpAppCall, type McpToolUiPayload } from "@/lib/api/mcpApps";
import { McpAppBridge } from "@/lib/mcpAppBridge";
import type { McpAppDisplayResult, McpAppResult, McpToolUiInfo } from "@/lib/mcpApps";

export function McpAppFrame({ app, result, className, onCallResult }: {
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
        <McpAppDocument key={attempt} ui={ui} result={result} onCallResult={onCallResult} />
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

function McpAppDocument({ ui, result, onCallResult }: {
  ui: McpToolUiPayload;
  result: McpAppDisplayResult;
  onCallResult?: (result: McpAppResult) => void;
}) {
  const t = useTranslations("chat.mcpApp");
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const bridgeRef = useRef<McpAppBridge | null>(null);
  const propsRef = useRef({ result, onCallResult });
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
    propsRef.current = { result, onCallResult };
  }, [result, onCallResult]);

  useLayoutEffect(() => {
    const target = iframeRef.current?.contentWindow;
    if (!target) return;
    const bridge = new McpAppBridge({
      targetWindow: target,
      postToApp: (message) => target.postMessage(message, "*"),
      callMcp: (name, args) => mcpAppCall(ui.server, name, args),
      theme: document.documentElement.classList.contains("light") ? "light" : "dark",
      onInitialized: () => {
        if (state.initialized) return;
        state.initialized = true;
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
    const receive = (event: MessageEvent) => bridge.handleMessage(event);
    window.addEventListener("message", receive);
    return () => {
      window.removeEventListener("message", receive);
      window.clearTimeout(state.fallback);
      bridge.dispose();
      bridgeRef.current = null;
    };
  }, [ui.server, state]);

  useEffect(() => {
    if (state.ready && state.last !== result) {
      state.last = result;
      bridgeRef.current?.pushData(result);
    }
  }, [result, state]);

  return (
    <>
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
