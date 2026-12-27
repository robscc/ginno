// 自 ChatStream.tsx 拆出的 attemptSend（发送一个用户回合）：用户气泡先建、
// 携带完整发送载荷，失败可在原位重试。实现逐行搬移，外部依赖经 deps 注入
// （与拆分前闭包同源，行为不变）。
import { useTranslations } from "next-intl";
import { MAX_SEND_TEXT_BYTES, textByteLength } from "@/lib/limits";
import { splitDelegatedQuotes } from "@/lib/delegatedReferences";
import type { Block } from "@/components/chat/blocks";
import { mid, newTurnId, type ChatMsg, type SendPayload } from "../streamCore";
import type { SessionMeta } from "@/lib/types";

/** next-intl 的 chat 域翻译函数（与 ChatStream 的 useTranslations("chat") 同型）。 */
type ChatTc = ReturnType<typeof useTranslations<"chat">>;

export interface AttemptSendDeps {
  tc: ChatTc;
  session: SessionMeta | null;
  agentById: (id?: string | null) => any;
  storeRef: any;
  liveBySessionRef: any;
  socketsRef: any;
  busyBySessionRef: any;
  compactionRef: any;
  streamAgentRef: any;
  seenTurnStartRef: any;
  ioSeqRef: any;
  sendSeqRef: any;
  missingSessionsRef: any;
  pendingComposerSend: any;
  replacingSessions: any;
  syncDisplay: any;
  showComposerHint: any;
  failSend: any;
  onSessionMissing: any;
  canReplaceMissingSession: any;
}

export function createAttemptSend(deps: AttemptSendDeps) {
  const {
    tc, session, agentById, storeRef, liveBySessionRef, socketsRef, busyBySessionRef,
    compactionRef, streamAgentRef, seenTurnStartRef, ioSeqRef, sendSeqRef,
    missingSessionsRef, pendingComposerSend, replacingSessions, syncDisplay,
    showComposerHint, failSend, onSessionMissing, canReplaceMissingSession,
  } = deps;

  /**
   * Post one user turn. The user bubble is created up-front and carries the
   * full send payload, so a failed delivery shows a red ❗ and can be retried
   * (or re-edited) without losing content. Passing `userMsgId` reuses an
   * existing failed bubble in place (retry); otherwise a new one is appended.
   */
  function attemptSend(sid: string, payload: SendPayload, userMsgId?: string, fromComposer = false) {
    if (compactionRef.current[sid]) {
      if (userMsgId) {
        storeRef.current[sid] = (storeRef.current[sid] ?? []).map((m: any) =>
          m.id === userMsgId && m.status === "sending"
            ? { ...m, status: "failed" as const, failReason: "compacting" } : m,
        );
        syncDisplay(sid);
      }
      showComposerHint(tc("composer.compactingPlaceholder"));
      return;
    }
    // On retry reuse the original turnId — the server sets HumanMessage.id = turn_id,
    // so resending the same id lets LangGraph's add_messages deduplicate the user
    // message in the checkpoint (update-in-place rather than append).
    const original = userMsgId ? (storeRef.current[sid] ?? []).find((m: any) => m.id === userMsgId) : undefined;
    const turnId = original?.turnId ?? newTurnId();
    const guessName = agentById(payload.agentId)?.name ?? "Agent";
    const userBlocks: Block[] = [
      ...payload.files.map((f) => ({
        kind: "file" as const,
        fileId: f.id,
        name: f.name,
        path: f.path,
        fileKind: f.kind,
      })),
      ...payload.images.map((a) => ({ kind: "image" as const, url: a.preview, name: a.name })),
      ...(payload.text ? [{ kind: "text" as const, text: payload.text }] : []),
    ];
    const uid = userMsgId ?? mid();
    const sock = socketsRef.current[sid];
    const missing = missingSessionsRef.current.has(sid);
    const sockReady = !missing && sock?.readyState === WebSocket.OPEN;
    const canReplace = (fromComposer || original?.failReason === "replacementFailed")
      && session?.id === sid && canReplaceMissingSession(session) && !splitDelegatedQuotes(payload.text).references.length;

    // 超大文本前置拦截（D11）：后端 WS 对 >1MB 文本帧回 error 事件（uvicorn
    // 层 >16MB 直接 1009 断连）——与其发出后收到报错，发送前就拦下并给
    // 可见失败原因，payload 保留可编辑/重试。
    if (textByteLength(payload.text) > MAX_SEND_TEXT_BYTES) {
      storeRef.current[sid] = userMsgId
        ? (storeRef.current[sid] ?? []).map((m: any) =>
            m.id === userMsgId
              ? { ...m, status: "failed" as const, failReason: "textTooLong" }
              : m,
          )
        : [
            ...(storeRef.current[sid] ?? []),
            {
              id: uid,
              role: "user" as const,
              blocks: userBlocks,
              turnId,
              agentId: payload.agentId,
              status: "failed" as const,
              failReason: "textTooLong",
              sendPayload: payload,
            },
          ];
      syncDisplay(sid);
      return;
    }

    if (canReplace) {
      pendingComposerSend.current = { sid, userMsgId: uid, turnId, socket: sockReady ? sock : undefined };
    }
    if (!sockReady) {
      // 断线窗口发送（2026-11-07 /compact「连接断开——未送达」实案）：
      // 断开后前端固定 3s 重连 + 握手，此前一击即标 connNotReady 太早。
      // 先以 sending 落位并轮询等连接（6s > 3s 重连 + 握手余量；不用
      // waitForSocketOpen——重连 timer 未走到时旧 armSocketReady promise
      // 已 reject，它会立即误判 false）。连上即以原 turnId 重走 attemptSend
      // （existingTurn 复用，LangGraph add_messages 按 id 幂等）；超时仍断
      // 才标 connNotReady，红色感叹号重试兜底。等待期间不占 busy 锁；
      // 气泡若被撤回/编辑（status 离开 sending）则放弃补发。
      storeRef.current[sid] = userMsgId
        ? (storeRef.current[sid] ?? []).map((m: any) =>
            m.id === userMsgId
              ? { ...m, turnId, status: "sending" as const, sendPayload: payload }
              : m,
          )
        : [
            ...(storeRef.current[sid] ?? []),
            {
              id: uid,
              role: "user" as const,
              blocks: userBlocks,
              turnId,
              agentId: payload.agentId,
              status: "sending" as const,
              sendPayload: payload,
            },
          ];
      syncDisplay(sid);
      if (missing) {
        if (!canReplace || !onSessionMissing(sid)) failSend(sid, uid, "sessionUnavailable");
        return;
      }
      // Reconnect window: 60s (was 6s — 2026-11-09 user repro: sidecar cold
      // start / post-sleep WKWebView reconnect takes longer than 6s, the
      // short window produced false "未送达" marks while the socket was
      // merely still coming up). The bubble keeps its sending state (still
      // cancellable via edit/recall); the red retry badge only appears when
      // the socket truly stayed down for a minute.
      const deadline = Date.now() + 60_000;
      const waitOpen = (): Promise<boolean> => {
        if (missingSessionsRef.current.has(sid)) return Promise.resolve(false);
        const s = socketsRef.current[sid];
        if (s?.readyState === WebSocket.OPEN) return Promise.resolve(true);
        if (Date.now() >= deadline) return Promise.resolve(false);
        return new Promise((res) => setTimeout(() => void waitOpen().then(res), 400));
      };
      void waitOpen().then((open) => {
        const cur = (storeRef.current[sid] ?? []).find((m: any) => m.id === uid);
        if (!cur || cur.status !== "sending" || replacingSessions.current.has(sid)) return;
        if (!open) {
          failSend(sid, uid, "connNotReady");
          return;
        }
        attemptSend(sid, payload, uid, !!canReplace);
      });
      return;
    }

    const live = mid();
    busyBySessionRef.current[sid] = true;
    seenTurnStartRef.current[sid] = true;
    streamAgentRef.current[sid] = payload.agentId;
    const liveBubble: ChatMsg = {
      id: live,
      role: "assistant",
      blocks: [],
      agentId: payload.agentId,
      agentName: guessName,
      turnId,
    };
    storeRef.current[sid] = userMsgId
      ? // Retry: keep the old user bubble and its response history untouched,
        // append a NEW user bubble at the tail with the same payload, followed
        // by a fresh assistant placeholder. This preserves the conversation
        // trail instead of mutating history in place.
        ((store) => {
          const orig = store.find((m: any) => m.id === userMsgId);
          if (!orig) {
            // Original bubble gone — append fresh user + live
            return [
              ...store,
              {
                id: uid,
                role: "user" as const,
                blocks: userBlocks,
                turnId,
                agentId: payload.agentId,
                status: "sending" as const,
                sendPayload: payload,
              },
              liveBubble,
            ];
          }
          // 团队投递复用 turnId，替换同一气泡并清空上次归并结果。
          if (orig.teamDelivery) {
            return [
              ...store.map((m: any) => m !== orig ? m : {
                ...orig, turnId, status: "sending" as const, failReason: undefined,
                teamDelivery: undefined,
                teamDeliveries: orig.teamDeliveries?.filter((r: any) => r.receipt !== "failed"),
              }),
              liveBubble,
            ];
          }
          // Append new user bubble + live bubble at the tail; leave everything
          // before untouched (old turns stay in the conversation trail).
          return [
            ...(orig.status === "sending" ? store.filter((m: any) => m !== orig) : store),
            { ...orig, id: uid, turnId, status: "sending" as const, failReason: undefined },
            liveBubble,
          ];
        })(storeRef.current[sid] ?? [])
      : [
          ...(storeRef.current[sid] ?? []),
          {
            id: uid,
            role: "user" as const,
            blocks: userBlocks,
            turnId,
            agentId: payload.agentId,
            status: "sending" as const,
            sendPayload: payload,
          },
          liveBubble,
        ];
    liveBySessionRef.current[sid] = live;
    syncDisplay(sid);
    try {
      sock!.send(
        JSON.stringify({
          type: "invoke",
          message: payload.text,
          agent_id: payload.agentId,
          turn_id: turnId,
          images: payload.images.map((a) => ({ data: a.data, media_type: a.mediaType, name: a.name })),
          files: payload.files.map((f) => ({ id: f.id, name: f.name, path: f.path })),
          ...(payload.mentions.length
            ? { mentions: payload.mentions.map(({ kind, id }) => ({ kind, id })) }
            : {}),
        }),
      );
      // Only a send that actually went out gets stamped — a turn.state answer
      // to a probe we sent earlier is older than this turn and must not judge
      // it (see probeSeqRef).
      sendSeqRef.current[sid] = ++ioSeqRef.current;
    } catch {
      // sock.send throws when the socket flipped to CLOSING/CLOSED between the
      // readyState check and here. Drop the assistant placeholder and mark the
      // user bubble failed — the payload on it keeps retry/re-edit lossless.
      busyBySessionRef.current[sid] = false;
      liveBySessionRef.current[sid] = null;
      storeRef.current[sid] = (storeRef.current[sid] ?? [])
        .filter((m: any) => m.id !== live);
      failSend(sid, uid, "connLost");
    }
  }
  return attemptSend;
}
