"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { PanelRight, Puzzle } from "lucide-react";
import { readMcpAppResult, type McpAppDisplayResult, type McpAppResult, type McpToolUiInfo } from "@/lib/mcpApps";
import { useChatT } from "./blocks/i18n";
import { McpAppFrame } from "./mcpApps/McpAppFrame";
import { matchesMcpApp, useMcpAppPreview } from "./mcpApps/McpAppPreviewContext";

export function McpAppCard({ app, sessionId, callId, data, result }: {
  app: McpToolUiInfo;
  sessionId?: string | null;
  callId?: string;
  data: string;
  result?: McpAppResult;
}) {
  const { tc } = useChatT();
  const preview = useMcpAppPreview();
  const validResult = readMcpAppResult(result);
  const snapshot = validResult?.server === app.server && validResult.resourceUri === app.resourceUri
    ? validResult : undefined;
  const fallback = useMemo<McpAppDisplayResult>(() => ({ content: [data] }), [data]);
  const initialResult = snapshot?.result ?? fallback;
  const inlineResult = useRef<{ initial: McpAppDisplayResult; current: McpAppDisplayResult }>();
  const resultForOpen = inlineResult.current?.initial === initialResult ? inlineResult.current.current : initialResult;
  const target = sessionId ? { app, sessionId, instanceId: snapshot?.instanceId } : null;
  const active = preview?.active?.target;
  const canDock = target && target.sessionId === preview?.sessionId;
  const docked = canDock && active?.sessionId === target.sessionId && active.app.server === app.server
    && active.app.resourceUri === app.resourceUri && active.instanceId === target.instanceId;
  const box = useRef<HTMLDivElement>(null);
  const [inView, setInView] = useState(false);
  const [open, setOpen] = useState(true);

  useEffect(() => {
    if (inView || !box.current) return;
    if (typeof IntersectionObserver === "undefined") {
      setInView(true);
      return;
    }
    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return;
      observer.disconnect();
      setInView(true);
    }, { rootMargin: "400px 0px" });
    observer.observe(box.current);
    return () => observer.disconnect();
  }, [inView]);

  return (
    <div ref={box} className="my-1.5 overflow-hidden rounded-lg border border-violet/35 bg-violet/[0.06]">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 px-2 py-1">
        <button type="button" onClick={() => setOpen((value) => !value)} disabled={!!docked}
          aria-expanded={!docked && open}
          className="flex min-h-8 min-w-0 flex-1 items-center gap-1.5 rounded px-1.5 text-left text-xs text-violet disabled:cursor-default enabled:hover:bg-violet/10">
          <Puzzle className="h-3.5 w-3.5 shrink-0" aria-hidden />
          <span className="truncate font-medium">{app.server}</span>
          <span className="shrink-0 text-muted">· {tc("mcpApp.protocol")}</span>
          {!docked && <span className="ml-auto shrink-0 text-muted">{open ? tc("tools.collapse") : tc("tools.expand")}</span>}
        </button>
        {canDock && target && (
          <button type="button" onClick={() => preview?.open(target, resultForOpen, callId)}
            className="flex min-h-8 shrink-0 items-center gap-1 rounded-md border border-violet/30 px-2 text-xs font-medium text-violet hover:bg-violet/10">
            <PanelRight className="h-3.5 w-3.5" aria-hidden />
            {tc(docked ? "mcpApp.previewActive" : "mcpApp.openPreview")}
          </button>
        )}
      </div>
      {!docked && open && inView && (
        <McpAppFrame key={app.resourceUri} app={app} result={initialResult} className="h-[360px] border-t border-violet/20"
          onCallResult={target ? (update) => {
            if (matchesMcpApp(target, update)) inlineResult.current = { initial: initialResult, current: update.result };
          } : undefined} />
      )}
    </div>
  );
}
