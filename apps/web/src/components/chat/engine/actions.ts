// engine/actions — 权限/提案/问答/重试等 socket 动作与 mods UI 回发
// （自 useChatStreamEngine.ts 机械拆出，函数体逐字一致；原闭包引用改为经 ctx 取用）。

import { rememberApproval, type CodeModeApprovalTarget } from "../codeModeApproval";
import {
  subagentPlanCancelFrame,
  subagentPlanConfirmFrame,
} from "@/lib/runtime";
import { pushNotice } from "@/lib/notice";
import { uiText } from "@/i18n/uiText";
import type { SubagentPlanSubtask } from "@/lib/types";
import type { Block, QuestionBlock } from "../blocks/types";
import { withOriginals } from "./withOriginals";
import type { EngineCtx } from "./ctx";
import { withoutPageReference } from "../mcpApps/pageReference";
import { enqueueSteer, requeueSteersOnResume } from "./steer";
import { clearTurnFailure } from "../streamCore";

/** Click on the red ❗: resend the exact payload with a fresh turn id (a
 * retry is a genuinely new turn). Operates on the failed bubble IN PLACE —
 * the bubble flips back to "sending" and the response slots in right after
 * it; no duplicate message is appended. */
export function retryFailed(ctx: EngineCtx, msgId: string) {
  const sid = ctx.curSessionIdRef.current;
  if (!sid || ctx.busyBySessionRef.current[sid]) return; // one turn at a time
  const list = ctx.storeRef.current[sid] ?? [];
  const msg = list.find((m) => m.id === msgId);
  if (!msg || msg.role !== "user" || msg.status !== "failed" || !msg.sendPayload) return;
  if (msg.failReason === "unconfirmed") return;
  withOriginals(ctx, sid, msg, p => ctx.attemptSend(sid, p, msg.id));
}

/** Pull the failed payload back into the composer (text, images, files,
 * mentions, target agent) and drop the bubble — content is never lost. */
export function editResend(ctx: EngineCtx, msgId: string) {
  const sid = ctx.curSessionIdRef.current;
  if (!sid) return;
  const msg = (ctx.storeRef.current[sid] ?? []).find((m) => m.id === msgId);
  if (!msg || msg.status !== "failed" || !msg.sendPayload) return;
  withOriginals(ctx, sid, msg, p => {
    ctx.storeRef.current[sid] = (ctx.storeRef.current[sid] ?? []).filter((m) => m.id !== msgId);
    const body = withoutPageReference(p.text);
    ctx.setInput(body);
    ctx.setAttachments(p.images);
    ctx.setFileAttachments(p.files);
    ctx.setTarget(p.agentId);
    ctx.mentionsRef.current[sid] = p.mentions;
    ctx.syncDisplay(sid);
    requestAnimationFrame(() => {
      const el = ctx.textareaRef.current;
      // The user may have switched sessions, started typing or already selected
      // text before this frame. Never collapse their selection to the old end.
      if (!el || ctx.curSessionIdRef.current !== sid || el.value !== body) return;
      if (el.ownerDocument.activeElement !== el) {
        el.focus();
        el.setSelectionRange(body.length, body.length);
      }
      ctx.recomputeMenu(body);
    });
  });
}

export function dismissFailed(ctx: EngineCtx, msgId: string) {
  const sid = ctx.curSessionIdRef.current;
  if (!sid) return;
  ctx.storeRef.current[sid] = (ctx.storeRef.current[sid] ?? []).filter(
    (m) => !(m.id === msgId && m.status === "failed"),
  );
  ctx.syncDisplay(sid);
}

/** Retry on a turn-error card: keep the error card in place as a record of
 * the failure, then append a brand-new user bubble + assistant placeholder
 * at the tail of the chat. The new turn gets a fresh turnId so the server
 * treats it as a new attempt (no checkpoint dedup collision). */
export function retryError(ctx: EngineCtx, msgId: string) {
  const sid = ctx.curSessionIdRef.current;
  if (!sid || ctx.busyBySessionRef.current[sid]) return; // one turn at a time
  const list = ctx.storeRef.current[sid] ?? [];
  const card = list.find((m) => m.id === msgId);
  if (!card?.error || !card.sendPayload) return;
  // Keep the error card — don't remove it. Just start a fresh turn at the bottom.
  withOriginals(ctx, sid, card, p => ctx.attemptSend(sid, p));
}

/** Retry from checkpoint: resume the failed turn from its latest checkpoint
 * instead of re-executing from the start. Preserves tool calls and
 * intermediate results. */
// Retry from checkpoint 断线窗去重：同一张卡只挂一个「等连接」轮询，等待
// 期间（不占 busy 锁）重复点击直接忽略——否则每次点击都会再起一个 60s
// 轮询，重连后重复补发 resume 帧。
const _ckptRetryWaiting = new Set<string>();

export function retryFromCheckpoint(ctx: EngineCtx, msgId: string) {
  const sid = ctx.curSessionIdRef.current;
  if (!sid || ctx.busyBySessionRef.current[sid]) return;
  if (ctx.compactionRef.current[sid]) return;
  const list = ctx.storeRef.current[sid] ?? [];
  const card = list.find((m) => m.id === msgId);
  if (!card?.error) return;
  if (_ckptRetryWaiting.has(msgId)) return;
  const turnId = card.turnId || crypto.randomUUID();
  const send = (): boolean => {
    if (ctx.compactionRef.current[sid]) return false;
    const sock = ctx.socketsRef.current[sid];
    if (!sock || sock.readyState !== WebSocket.OPEN) return false;
    try {
      sock.send(
        JSON.stringify({
          type: "retry_from_checkpoint",
          turn_id: turnId,
        }),
      );
    } catch {
      return false; // socket flipped CLOSING/CLOSED between check and send
    }
    // 帧已发出才移除错误卡（失败记录）并置忙——顺序反了会把卡白删。
    // 同 turn 的旧失败气泡同步撤下红标：重试已开始，不再是「回复中断」。
    ctx.storeRef.current[sid] = clearTurnFailure(
      (ctx.storeRef.current[sid] ?? []).filter((m) => m.id !== msgId),
      card.turnId,
    );
    ctx.syncDisplay(sid);
    ctx.busyBySessionRef.current[sid] = true;
    return true;
  };
  if (send()) return;
  // 断线窗口（R3 巡检 Q3，2026-11-22）：此前「删卡」先于 socket 检查，
  // 断线内点重试会静默把错误卡删掉、什么都不发生；send 抛错同样丢卡。
  // 现在与 attemptSend 同款 60s 重连宽限：socket 未开时先轮询等待（卡保留
  // 可再点、不占 busy，重复点击按卡去重；先弹一条可见提示），期间连上
  // 则以原 turnId 补发，超时恢复原状并弹可见错误——卡始终是可重试入口。
  _ckptRetryWaiting.add(msgId);
  pushNotice("warn", uiText("net.resumeWaiting"), { dedupeKey: `ckpt-retry-wait:${msgId}` });
  const deadline = Date.now() + 60_000;
  const waitOpen = (): Promise<boolean> => {
    const s = ctx.socketsRef.current[sid];
    if (s?.readyState === WebSocket.OPEN) return Promise.resolve(true);
    if (Date.now() >= deadline) return Promise.resolve(false);
    return new Promise((res) => setTimeout(() => void waitOpen().then(res), 400));
  };
  void waitOpen().then((open) => {
    _ckptRetryWaiting.delete(msgId);
    if (!open) {
      // 超时：卡保留（重试入口还在），给可见错误反馈
      pushNotice("error", uiText("net.resumeOffline"), { dedupeKey: `ckpt-retry-offline:${msgId}` });
      return;
    }
    // 卡可能已被移除（刷新/数据源切换）——不在就不补发
    if (!(ctx.storeRef.current[sid] ?? []).some((m) => m.id === msgId)) return;
    send();
  });
}

export function respond(ctx: EngineCtx, decision: "allow" | "deny", expected?: CodeModeApprovalTarget) {
  const sid = ctx.curSessionIdRef.current;
  if (!sid) return;
  const prompt = ctx.permsRef.current[sid];
  if (!prompt || prompt.cuaWaitId || ctx.permission?.decisionId !== prompt.decisionId) return;
  const { target } = prompt;
  if (expected && target?.approvalId !== expected.approvalId) return;
  const socket = ctx.socketsRef.current[sid];
  if (socket?.readyState !== WebSocket.OPEN) return;
  // Anything still in the steer queue belongs to this turn: re-send it as
  // `steer` BEFORE the resume, so the resumed segment absorbs it (design
  // §3.4). Idempotent by steer_id, so a duplicate can't inject it twice.
  requeueSteersOnResume(ctx, sid);
  try {
    socket.send(JSON.stringify({ type: "permission_response", decision, decisionId: prompt.decisionId, ...target }));
    if (socket && target) rememberApproval(socket, target);
  } catch {
    return; // Preserve the card if the socket closed during the click.
  }
  ctx.permsRef.current[sid] = null;
  ctx.setPermission(null);
}

export function stopTurn(ctx: EngineCtx) {
  // Hard-stop the running turn (server abandons the in-flight step, keeps
  // what already streamed, heals state). Idempotent server-side; a stopped
  // turn ends with a turn.stopped broadcast that clears `running`.
  const sid = ctx.curSessionIdRef.current;
  if (!sid) return;
  try {
    ctx.socketsRef.current[sid]?.send(JSON.stringify({ type: "stop" }));
  } catch {
    /* socket gone — reconnect reconciles via turn_state */
  }
}

/** 拆分方案卡片的决定（P2 共享契约 2）：上行 confirm/cancel 帧到该 plan 所在
 *  会话的 socket，并把 store 里对应卡片的 status 定格为回执态。confirm 带
 *  用户编辑过的 subtasks（缺省 = 原样采纳），runtime 逐个 spawn 后经既有
 *  subagent.spawned 事件回流。socket 不必是当前展示的会话——按 planId 反查
 *  所在 store，用户在卡片存活期间切走会话再点仍能发对地方。 */
export function decideSubagentPlan(
  ctx: EngineCtx,
  planId: string,
  decision: "confirm" | "cancel",
  subtasks?: SubagentPlanSubtask[],
) {
  let sid: string | null = null;
  for (const [k, list] of Object.entries(ctx.storeRef.current)) {
    if (list.some((m) => m.blocks.some((b) => b.kind === "subagent_plan" && b.planId === planId))) {
      sid = k;
      break;
    }
  }
  if (!sid) return;
  let sent = false;
  try {
    const sock = ctx.socketsRef.current[sid];
    if (sock && sock.readyState === WebSocket.OPEN) {
      sock.send(
        JSON.stringify(
          decision === "confirm"
            ? subagentPlanConfirmFrame(planId, subtasks)
            : subagentPlanCancelFrame(planId),
        ),
      );
      sent = true;
    }
  } catch {
    /* socket flipped CLOSING/CLOSED between check and send */
  }
  // 帧没发出去就不定格：卡片留在 pending，重连后可再点一次——静默丢一次
  // confirm 等于整批子任务凭空消失，比卡片晚一拍定格严重得多。
  if (!sent) return;
  ctx.storeRef.current[sid] = (ctx.storeRef.current[sid] ?? []).map((m) => ({
    ...m,
    blocks: m.blocks.map((b) =>
      b.kind === "subagent_plan" && b.planId === planId && b.status === "pending"
        ? { ...b, status: decision === "confirm" ? ("confirmed" as const) : ("cancelled" as const) }
        : b,
    ),
  }));
  ctx.syncDisplay(sid);
}

export function respondPropose(ctx: EngineCtx, decision: "allow" | "deny") {
  const sid = ctx.curSessionIdRef.current;
  if (!sid) return;
  const p = ctx.propose;
  const socket = ctx.socketsRef.current[sid];
  if (!p || !ctx.proposeRef.current[sid] || p.decisionId !== ctx.proposeRef.current[sid]?.decisionId ||
      socket?.readyState !== WebSocket.OPEN) return;
  requeueSteersOnResume(ctx, sid);
  try {
    socket.send(JSON.stringify({ type: "permission_response", decision, decisionId: p.decisionId }));
  } catch {
    return;
  }
  ctx.proposeRef.current[sid] = null;
  ctx.setPropose(null);
  // P0 polish: the card unmounts on decide, so leave a short receipt line
  // ("已应用 · v3 → 新版本" / "已拒绝") where the card used to be.
  if (p) {
    ctx.setProposeResult({ decision, workflowId: p.workflow_id, fromVersion: p.from_version });
    window.setTimeout(() => ctx.setProposeResult(null), 4000);
  }
}

// Answer a parked ask_user card. The server ignores the message unless the
// session is actually parked on a user_question interrupt (stale/duplicate
// answers are dropped there, not here). The optimistic fold collapses EVERY
// pending copy of the card by id — a post-reload re-emit can briefly have
// the history card and a live one on screen; the authoritative receipt still
// arrives via the tool's tool.end.
export function answerQuestion(
  ctx: EngineCtx, id: string, answer: string, optionIndex: number | null, skip: boolean, qid?: string,
  redirect?: { text: string; agentId: string | null },
) {
  const sid = ctx.curSessionIdRef.current;
  if (!sid) return false;
  // A history card may lack qid while a live duplicate already carries it.
  // Check before requeueing steers so a stale click has no side effects.
  const matches = (b: Block): b is QuestionBlock => b.kind === "question" && b.id === id && b.status === "pending";
  const copies = (ctx.storeRef.current[sid] ?? []).flatMap(m => m.blocks.filter(matches));
  if (!id || !copies.length) return false;
  const localId = qid || copies.find(b => b.qid)?.qid;
  if (copies.some(b => b.qid && b.qid !== localId)) return false;
  const identity = { question_id: id, qid: localId };
  // 多问题把逐题答案序列化成 JSON 数组放在 answer 里
  // ——这里解包走 multi 恢复通道（服务端 user_answer.multi/answers）。
  let multiAnswers: Array<{ answer: string; option_index: number | null; skip: boolean }> | null = null;
  if (copies.some(b => b.multi) && !skip && optionIndex === null && answer.startsWith("[")) {
    try {
      const parsed = JSON.parse(answer);
      if (Array.isArray(parsed) && parsed.length >= 2 && parsed.every((a) => a && typeof a === "object")) {
        multiAnswers = parsed.map((a) => ({
          answer: String(a.answer ?? ""),
          option_index: typeof a.option_index === "number" ? a.option_index : null,
          skip: !!a.skip,
        }));
      }
    } catch {
      /* 纯文本回答恰好以 [ 开头——按单答原样发送 */
    }
  }
  // A partial or malformed multi-answer must never resume as a single string.
  if (copies.some(b => b.multi) && !skip && (!multiAnswers || copies.some(b =>
    b.multi && b.questions?.length !== multiAnswers?.length))) return false;
  const socket = ctx.socketsRef.current[sid];
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  // Same rule as the permission path: queued entries belong to this turn, so
  // re-send them as `steer` before the answer resumes it (design §3.4).
  try {
    if (redirect) {
      if (!skip || !redirect.text.trim() || copies.some(b => b.multi || b.allowFreeText)) return false;
      enqueueSteer(ctx, sid, redirect.text, redirect.agentId);
    }
    requeueSteersOnResume(ctx, sid);
    socket.send(
      JSON.stringify(
        multiAnswers
          ? { type: "user_answer", ...identity, multi: true, answers: multiAnswers }
          : { type: "user_answer", ...identity, answer, option_index: optionIndex, skip },
      ),
    );
  } catch {
    // Only fold after the socket accepted the frame. Leave the editor retryable.
    return false;
  }
  ctx.storeRef.current[sid] = (ctx.storeRef.current[sid] ?? []).map((m) =>
    m.blocks.some(matches)
      ? {
          ...m,
          blocks: m.blocks.map((b) => {
            if (!matches(b)) return b;
            if (skip) return { ...b, status: "skipped" as const };
            if (multiAnswers && b.multi && b.questions) {
              // 乐观回填逐题答案（receipt 由 tool.end 权威覆盖）
              return {
                ...b,
                status: "answered" as const,
                questions: b.questions.map((sq, i) => {
                  const a = multiAnswers[i];
                  if (!a || a.skip) return { ...sq, skipped: true };
                  const label =
                    a.option_index !== null && sq.options[a.option_index] !== undefined
                      ? sq.options[a.option_index]
                      : a.answer;
                  return { ...sq, answer: label, optionIndex: a.option_index };
                }),
              };
            }
            return { ...b, status: "answered" as const, answer, optionIndex };
          }),
        }
      : m,
  );
  ctx.syncDisplay(sid);
  return true;
}

// Band 按钮 press 回发(§7.1):后端/broker 未就绪时静默——按钮是「禁用
// 样式但可点」,发送失败不该打扰用户;过期代际由 broker 侧忽略。
// value 仅 pane 的 Input/Select 提交携带(随帧多余字段,broker 按需取用)。
export function sendModUiPress(ctx: EngineCtx, sid: string, generation: number, actionId: string, value?: string) {
  const sock = ctx.socketsRef.current[sid];
  if (!sock || sock.readyState !== WebSocket.OPEN) return;
  try {
    sock.send(JSON.stringify(value === undefined ? { type: "mod.ui.press", generation, actionId } : { type: "mod.ui.press", generation, actionId, value }));
  } catch {
    /* socket closing */
  }
}

// $.ui.ask 回答回发(§7.3):乐观清卡——即使 broker 侧已超时/孤儿,回答
// 被丢弃也比让用户对着一张死卡片重试好;卡没了问题自然消失。
export function sendModUiAnswer(ctx: EngineCtx, sid: string, id: string, value: string) {
  ctx.setModAsks((prev) => (prev[sid] ? { ...prev, [sid]: null } : prev));
  const sock = ctx.socketsRef.current[sid];
  if (!sock || sock.readyState !== WebSocket.OPEN) return;
  try {
    sock.send(JSON.stringify({ type: "mod.ui.answer", id, value }));
  } catch {
    /* socket closing */
  }
}
