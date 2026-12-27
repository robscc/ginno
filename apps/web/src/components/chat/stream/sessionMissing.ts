"use client";

// sessionMissing — 发送命中「会话不存在」时的替换重建流程（自 ChatStream.tsx
// 机械拆出，行为逐字一致）：校验 pending 发送 → 重建普通本地会话 → 重发；
// 以及失败气泡落库的 failSend。

import { useTranslations } from "next-intl";
import { pushNotice } from "@/lib/notice";
import { splitDelegatedQuotes } from "@/lib/delegatedReferences";
import type { useGinno } from "@/lib/store";
import type { SessionMeta } from "@/lib/types";
import { isReplyPlaceholder, type ChatMsg, type SendPayload } from "../streamCore";

/** next-intl 的 chat 域翻译函数（与 ChatStream 的 useTranslations("chat") 同型）。 */
type ChatTc = ReturnType<typeof useTranslations<"chat">>;

export type PendingComposerSend = { sid: string; userMsgId: string; turnId: string; socket?: WebSocket };

export function canReplaceMissingSession(session: SessionMeta) {
  // Scoped credentials and execution restrictions cannot be reconstructed from
  // the public session metadata. Only ordinary local chats can be replaced.
  return (!session.type || session.type === "main" || session.type === "quick")
    && !session.channel && !session.remote_peer && !session.parent_session_id && !session.workflow_id
    && (!session.memory_mode || session.memory_mode === "native")
    && !session.session_mcp?.length && !session.env_passthrough_keys?.length
    && !session.skill_dirs?.length && !session.restrict_tools?.length && !session.tool_policy;
}

export function createSessionMissingHandler({
  g,
  tc,
  session,
  storeRef,
  liveBySessionRef,
  busyBySessionRef,
  syncDisplay,
  replacingSessions,
  pendingComposerSend,
  connectSession,
  waitForSocketOpen,
  attemptSend,
}: {
  g: ReturnType<typeof useGinno>;
  tc: ChatTc;
  session: SessionMeta | null;
  storeRef: { current: Record<string, ChatMsg[]> };
  liveBySessionRef: { current: Record<string, string | null> };
  busyBySessionRef: { current: Record<string, boolean> };
  syncDisplay: (sid: string) => void;
  replacingSessions: { current: Set<string> };
  pendingComposerSend: { current: PendingComposerSend | null };
  connectSession: (sid: string) => void;
  waitForSocketOpen: (sid: string, timeoutMs?: number) => Promise<boolean>;
  attemptSend: (sid: string, payload: SendPayload, userMsgId?: string, fromComposer?: boolean) => void;
}) {
  function onSessionMissing(sid: string, socket?: WebSocket, turnId?: string): boolean {
    if (replacingSessions.current.has(sid)) return true;
    const pending = pendingComposerSend.current;
    // An unknown-session handshake can only reject sends on that same socket.
    // A reconnect cannot prove that the previous socket's invoke was rejected.
    if (pending?.sid !== sid || (pending.socket && pending.socket !== socket) || (turnId && pending.turnId !== turnId)) {
      return false;
    }
    const message = (storeRef.current[sid] ?? []).find((m) => m.id === pending.userMsgId && m.turnId === pending.turnId);
    pendingComposerSend.current = null;
    if (session?.id !== sid || !canReplaceMissingSession(session) || !message?.sendPayload || message.status !== "sending"
        || splitDelegatedQuotes(message.sendPayload.text).references.length) {
      return false;
    }
    const payload = message.sendPayload;
    replacingSessions.current.add(sid);
    const live = liveBySessionRef.current[sid];
    liveBySessionRef.current[sid] = null;
    busyBySessionRef.current[sid] = false;
    storeRef.current[sid] = (storeRef.current[sid] ?? []).filter((m) => m.id !== live || !isReplyPlaceholder(m.blocks));
    syncDisplay(sid);

    void (async () => {
      try {
        const replacement = await g.newSession(payload.agentId ?? session.agent_id ?? undefined, {
          provider: session.provider,
          model: session.model,
          thinking_effort: session.thinking_effort,
          project_slug: session.project_slug,
          context_folders: session.context_folders,
          primary_folder: session.primary_folder,
          type: session.type === "quick" ? "quick" : undefined,
          replaceMissingSessionId: sid,
        });
        if (!replacement) {
          failSend(sid, message.id, "replacementFailed");
          return;
        }
        connectSession(replacement.id);
        await waitForSocketOpen(replacement.id);
        attemptSend(replacement.id, payload);
        pushNotice("info", tc("composer.replacedSession"), { inbox: false });
      } finally {
        replacingSessions.current.delete(sid);
      }
    })();
    return true;
  }

  function failSend(sid: string, uid: string, reason: string) {
    storeRef.current[sid] = (storeRef.current[sid] ?? []).map((m) =>
      m.id === uid ? { ...m, status: "failed" as const, failReason: reason } : m,
    );
    syncDisplay(sid);
  }

  return { onSessionMissing, failSend };
}
