"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { useGinno } from "@/lib/store";
import { readMcpAppResult, type McpAppDisplayResult, type McpAppResult, type McpToolUiInfo } from "@/lib/mcpApps";
import type { ChatMsg } from "../streamCore";

export type McpAppTarget = {
  sessionId: string;
  app: McpToolUiInfo;
  instanceId?: string;
};

type Preview = {
  target: McpAppTarget;
  result: McpAppDisplayResult;
  chatCallId?: string;
  source?: "chat" | "app";
  appUpdated?: boolean;
};

type PreviewContextValue = {
  sessionId: string | null;
  active: Preview | null;
  open: (target: McpAppTarget, result: McpAppDisplayResult, callId?: string) => void;
  receiveChat: (target: McpAppTarget, callId: string, update: McpAppResult) => void;
  receiveApp: (target: McpAppTarget, update: McpAppResult) => void;
};

const PreviewContext = createContext<PreviewContextValue | null>(null);

export function matchesMcpApp(target: McpAppTarget, app: McpAppResult) {
  return target.app.server === app.server && target.app.resourceUri === app.resourceUri
    && target.instanceId === app.instanceId;
}

function sameTarget(left: McpAppTarget, right: McpAppTarget) {
  return left.sessionId === right.sessionId && left.app.server === right.app.server
    && left.app.resourceUri === right.app.resourceUri && left.instanceId === right.instanceId;
}

export function McpAppPreviewProvider({ children }: { children: ReactNode }) {
  const g = useGinno();
  const localSession = g.sessions.find((session) => session.id === g.activeSessionId && !session.remote_peer);
  const sessionId = localSession?.id ?? null;
  const [preview, setPreview] = useState<Preview | null>(null);
  const { setRightTab, setRightPanelOpen } = g;

  const open = useCallback((target: McpAppTarget, result: McpAppDisplayResult, chatCallId?: string) => {
    if (target.sessionId !== sessionId) return;
    setPreview((previous) => previous && sameTarget(previous.target, target)
      ? previous : { target, result, chatCallId });
    setRightTab("appPreview", { manual: true });
    setRightPanelOpen(true);
  }, [sessionId, setRightTab, setRightPanelOpen]);

  const receiveChat = useCallback((target: McpAppTarget, callId: string, update: McpAppResult) => {
    setPreview((previous) => {
      if (!previous || previous.target !== target || previous.chatCallId === callId) return previous;
      return { ...previous, result: update.result, source: "chat", chatCallId: callId };
    });
  }, []);

  const receiveApp = useCallback((target: McpAppTarget, update: McpAppResult) => {
    setPreview((previous) => {
      if (!previous || previous.target !== target || !matchesMcpApp(target, update)) return previous;
      if (update.readOnly) return { ...previous, result: update.result };
      return { ...previous, result: update.result, source: "app", appUpdated: true };
    });
  }, []);

  const active = preview?.target.sessionId === sessionId ? preview : null;
  const value = useMemo(() => ({ sessionId, active, open, receiveChat, receiveApp }),
    [sessionId, active, open, receiveChat, receiveApp]);
  return <PreviewContext.Provider value={value}>{children}</PreviewContext.Provider>;
}

export function useMcpAppPreview() {
  return useContext(PreviewContext);
}

export function useMcpAppTranscript(sessionId: string | undefined, messages: readonly ChatMsg[]) {
  const preview = useMcpAppPreview();
  const target = preview?.active?.target;
  const receiveChat = preview?.receiveChat;
  useEffect(() => {
    if (!target || target.sessionId !== sessionId || !receiveChat) return;
    // Use the same chronological projection for live turns and checkpoint replay.
    for (let row = messages.length - 1; row >= 0; row -= 1) {
      const blocks = messages[row].blocks;
      for (let index = blocks.length - 1; index >= 0; index -= 1) {
        const block = blocks[index];
        if (block.kind !== "tool" || block.pending || block.failed || !block.id) continue;
        const update = readMcpAppResult(block.mcpApp);
        if (update && matchesMcpApp(target, update)) {
          receiveChat(target, block.id, update);
          return;
        }
      }
    }
  }, [sessionId, messages, target, receiveChat]);
  const active = target?.sessionId === sessionId ? preview?.active : null;
  return active?.appUpdated ? active.target.app.server : undefined;
}
