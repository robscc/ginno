"use client";

// RememberMessageActions — 消息操作条里的「记住」按钮、结果反馈、Hindsight 落点选择与
// 内联「已记住」标记（契约 docs/memory-p1/contract.md §4.3/§5/§6；选择器 §7）。
//
// 纯逻辑全在 rememberMessage.ts（Vitest 覆盖）；这里只做渲染与 DOM 取值：
//  - excerpt 取自点击时的选区（必须落在所选消息行内）；
//  - toast 以 HTTP 结果为准，正文/摘录不进提示（不泄露内容）；
//  - 事件路径（memory.changed）由 TranscriptList 统一监听，只打内联标记不弹 toast。

import { useEffect, useReducer, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Bookmark, BookmarkCheck, X } from "lucide-react";
import { pushNotice } from "@/lib/notice";
import { getAgentWithPolicy } from "@/lib/api/agentMemory";
import type { FactStatus } from "@/lib/api/memoryP1";
import type { ChatMsg } from "../streamCore";
import { blocksToPlainText } from "./CopyBubbleButton";
import { useChatT } from "@/components/chat/blocks/i18n";
import {
  SETTINGS_MEMORY_PATH,
  errorKeyOf,
  feedbackFor,
  hindsightWriteAllowed,
  markOwnRequest,
  newRequestId,
  reduceRemember,
  rememberBlocker,
  rememberCommand,
  needsTargetChoice,
  buildCaptureBody,
  derivePolicy,
  REMEMBER_IDLE,
  selectedExcerpt,
  turnKeyOf,
  analyzeFeedbackOf,
  type RememberClient,
  type RememberPolicy,
  type RememberRole,
  type RememberState,
} from "./rememberMessage";

/** 提示里带「去设置」入口的 key：先审降级 / 冲突待审 / 可在设置里解开的阻断 */
const SETTINGS_KEYS = new Set([
  "sentReviewFallback", "needConfirm", "errors.capture_off", "errors.memory_off", "errors.hindsight_write_denied",
]);

const ACTION_STYLE = "inline-flex items-center gap-1 rounded px-1 py-0.5 text-muted hover:bg-hover hover:text-violet disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:bg-transparent";

/** 本组件用到的会话级上下文（TranscriptList 从 session 取一次，逐行透传） */
export interface RememberContext {
  sessionId: string;
  agentId: string | null;
  agentName: string;
  sessionType?: string;
  memoryMode?: string;
  client: RememberClient | null;
  policy: RememberPolicy;
  /** Hindsight 方向：由客户端发送 `/remember` 一次性消息（契约 §4.3） */
  sendText?: (sessionId: string, text: string) => void;
}

// ── 实际采集模式 / Hindsight 写入预判（每个会话取一次，memory.changed 时重取）──

const policyCache = new Map<string, Promise<RememberPolicy>>();

export function invalidateRememberPolicy(): void {
  policyCache.clear();
}

type PolicyInput = Pick<RememberContext, "agentId" | "sessionId" | "client">;
const UNKNOWN_POLICY: RememberPolicy = { mode: "unknown", hindsightWrite: null };

export function fetchRememberPolicy(ctx: PolicyInput): Promise<RememberPolicy> {
  const key = `${ctx.agentId ?? ""}|${ctx.sessionId}`;
  const cached = policyCache.get(key);
  if (cached) return cached;
  const pending = (async (): Promise<RememberPolicy> => {
    if (!ctx.client || !ctx.agentId) return UNKNOWN_POLICY;
    let status: Partial<FactStatus> | null = null;
    if (ctx.client.getFactStatus) {
      try { status = await ctx.client.getFactStatus(ctx.agentId, { session_id: ctx.sessionId }); } catch { status = null; }
    }
    // 只有状态里没有 hindsight_write 时才补查 agent 策略（少一次请求）
    const needsAgentPolicy = hindsightWriteAllowed(status, null) === null;
    let agentPolicy: { hindsight_write?: boolean } | null = null;
    if (needsAgentPolicy) {
      try { agentPolicy = (await getAgentWithPolicy(ctx.agentId)).memory_policy ?? null; } catch { agentPolicy = null; }
    }
    return derivePolicy(status, agentPolicy);
  })().catch(() => UNKNOWN_POLICY);
  policyCache.set(key, pending);
  return pending;
}

/** 每个会话取一次实际采集模式 / Hindsight 写入预判；收到 memory.changed 时重取 */
export function useRememberPolicy(input: PolicyInput): RememberPolicy {
  const [policy, setPolicy] = useState<RememberPolicy>(UNKNOWN_POLICY);
  const { agentId, sessionId, client } = input;
  useEffect(() => {
    let alive = true;
    const run = () => void fetchRememberPolicy({ agentId, sessionId, client }).then((p) => { if (alive) setPolicy(p); });
    run();
    const onChanged = () => { invalidateRememberPolicy(); run(); };
    window.addEventListener("ginno:memory-changed", onChanged);
    return () => { alive = false; window.removeEventListener("ginno:memory-changed", onChanged); };
  }, [agentId, sessionId, client]);
  return policy;
}

// ── 单行操作条 ──

export function RememberMessageActions({
  message, context, userIdByTurn, rememberedTurns, pendingTurns, onRemembered, onPending, align,
}: {
  message: ChatMsg;
  context: RememberContext;
  userIdByTurn: ReadonlyMap<string, string>;
  /** 已记住（已落条目）的回合键：自己的成功请求 + 其它端的 capture 事件 */
  rememberedTurns: ReadonlySet<string>;
  /** 已加入待审的回合键：先审落点 / 自动提炼提案 */
  pendingTurns: ReadonlySet<string>;
  onRemembered: (turnKey: string) => void;
  onPending: (turnKey: string) => void;
  align?: "right";
}) {
  const { tr } = useChatT();
  // chat.remember.* 全部是本功能新增的 key；tr 为 string 签名版本（见 blocks/i18n）
  const t = (key: string, values?: Record<string, string | number>) => tr(`remember.${key}`, values);
  const router = useRouter();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const nativeRef = useRef<HTMLButtonElement | null>(null);
  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const [state, dispatch] = useReducer(reduceRemember, REMEMBER_IDLE);

  const turnKey = turnKeyOf(message, userIdByTurn);
  const role: RememberRole = message.role === "user" ? "user" : "assistant";
  const text = blocksToPlainText(message.blocks);
  const blocker = rememberBlocker({
    hasClient: !!context.client, agentId: context.agentId, sessionType: context.sessionType,
    memoryMode: context.memoryMode, text,
  });
  const busy = state.phase === "busy";
  // 「已记住」每回合只标一处：落在该回合的用户行（助手行点「记住」也标到同一处）
  const remembered = role === "user" && !!turnKey && rememberedTurns.has(turnKey);
  const pending = role === "user" && !!turnKey && !remembered && pendingTurns.has(turnKey);
  const choiceOpen = state.phase === "choose";

  // 落点选择打开时把焦点交给第一项；Esc 关闭后（按钮重新启用时）把焦点还给「记住」按钮（键盘路径）。
  const returnFocusRef = useRef(false);
  useEffect(() => {
    if (choiceOpen) nativeRef.current?.focus();
    else if (returnFocusRef.current) {
      returnFocusRef.current = false;
      buttonRef.current?.focus();
    }
  }, [choiceOpen]);

  const toast = (level: "success" | "warn" | "error", key: string, count?: number) => {
    // 只带数量与智能体名；正文/摘录不进提示
    const textOut = t(key, { ...(typeof count === "number" ? { count } : {}), name: context.agentName || context.agentId || "" });
    const needSettings = SETTINGS_KEYS.has(key);
    pushNotice(level, textOut, {
      source: "general",
      inbox: false,
      dedupeKey: `remember:${state.requestId ?? key}`,
      ...(needSettings && context.agentId ? {
        action: { label: t("goSettings"), onClick: () => router.push(SETTINGS_MEMORY_PATH(context.agentId as string)) },
      } : {}),
    });
  };

  const excerptNow = () => selectedExcerpt(rootRef.current?.closest("[data-msg-id]") ?? null, window.getSelection());

  const capture = async (nativeConfirm: boolean) => {
    if (!context.client || !context.agentId || !turnKey || busy) return;
    const requestId = newRequestId();
    const excerpt = excerptNow();
    // Hindsight 会话：先选落点（契约红线 6）；nativeConfirm=true 表示用户显式选了原生
    if (needsTargetChoice(context.memoryMode, nativeConfirm)) {
      dispatch({ type: "choose", requestId, turnId: turnKey });
      return;
    }
    markOwnRequest(requestId);
    dispatch({ type: "start", requestId, turnId: turnKey });
    try {
      const result = await context.client.captureFromMessage(context.agentId, buildCaptureBody({
        sessionId: context.sessionId, turnId: turnKey, role, excerpt, nativeConfirm, requestId,
      }));
      const feedback = feedbackFor({ result, mode: context.policy.mode });
      dispatch({ type: "succeeded", feedback });
      if (result.target === "agent" && result.entry?.id) onRemembered(turnKey);
      else if (result.target === "review" && (result.proposals ?? []).some((p) => p.status === "pending")) onPending(turnKey);
      toast(feedback.key === "analyzeFailed" ? "warn" : "success", feedback.key, feedback.count);
    } catch (err) {
      const key = errorKeyOf(err);
      if (key === "hindsight_choose_target") {
        // 会话 meta 比实际旧：服务端判定这是 Hindsight 会话 → 仍走选择
        dispatch({ type: "choose", requestId, turnId: turnKey });
        return;
      }
      dispatch({ type: "failed", error: key });
      toast("error", `errors.${key}`);
    }
  };

  const chooseHindsight = () => {
    if (context.policy.hindsightWrite === false) {
      dispatch({ type: "failed", error: "hindsight_write_denied" });
      toast("error", "errors.hindsight_write_denied");
      return;
    }
    const command = rememberCommand(excerptNow(), text);
    if (!command || !context.sendText) {
      dispatch({ type: "failed", error: "other" });
      toast("error", "errors.other");
      return;
    }
    context.sendText(context.sessionId, command);
    dispatch({ type: "succeeded", feedback: { key: "hindsightSent", settings: false } });
    toast("success", "hindsightSent");
  };

  const cancelChoose = () => {
    returnFocusRef.current = true;
    dispatch({ type: "cancelChoose" });
  };

  if (!turnKey) return null;
  const showButton = blocker !== "not_personal" && blocker !== "empty" && !!text.trim();
  if (!showButton && !remembered && !pending) return null;
  const blockerTitle: Record<string, string> = {
    unavailable: t("disabledUnavailable"), no_agent: t("disabledNoAgent"), memory_off: t("disabledSessionOff"),
  };
  const modeTitle: Record<string, string> = {
    "auto-save": t("modeAutoSave"), review: t("modeReview"), off: t("modeOff"), unknown: t("action"),
  };
  const title = blocker ? (blockerTitle[blocker] ?? t("action")) : (state.error ? t(`errors.${state.error}`) : modeTitle[context.policy.mode] ?? t("action"));

  return (
    <div ref={rootRef} data-testid="msg-remember-row"
      className={`flex flex-wrap items-center gap-2 text-[11px] ${align === "right" ? "justify-end" : "mt-1"}`}
      onKeyDown={(e) => { if (e.key === "Escape" && choiceOpen) { e.stopPropagation(); cancelChoose(); } }}>
      {remembered && (
        <span data-testid="msg-remembered" data-turn-id={turnKey} className="inline-flex items-center gap-1 text-faint">
          <BookmarkCheck aria-hidden className="size-3" />{t("remembered")}
        </span>
      )}
      {pending && (
        <span data-testid="msg-remember-pending" data-turn-id={turnKey} className="inline-flex items-center gap-1 text-faint">
          <Bookmark aria-hidden className="size-3" />{t("pending")}
        </span>
      )}
      {showButton && (
        <button ref={buttonRef} type="button" data-testid="msg-remember" data-turn-id={turnKey} data-role={role}
          data-state={state.phase} data-blocker={blocker || undefined} data-mode={context.policy.mode}
          disabled={blocker !== "" || busy || choiceOpen}
          onClick={() => void capture(false)}
          title={title} aria-label={title} aria-expanded={choiceOpen || undefined}
          className={`${ACTION_STYLE} ${align === "right" ? "opacity-0 group-hover/delegated-message:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100" : ""}`}>
          {state.phase === "busy" ? <Bookmark aria-hidden className="size-3 animate-pulse" /> : <Bookmark aria-hidden className="size-3" />}
          <span className="sr-only">{t("action")}</span>
        </button>
      )}
      {state.phase === "busy" && <span role="status" className="text-faint">{t("busy")}</span>}
      {state.phase === "error" && (
        <span role="alert" data-testid="msg-remember-status" data-error={state.error} className="text-red/80">
          {t(`errors.${state.error}`)}
        </span>
      )}
      {choiceOpen && (
        <div role="group" data-testid="mem-target-choice" aria-label={t("choiceTitle")}
          className="flex w-full flex-wrap items-center gap-2 rounded-lg border border-line bg-card px-3 py-2 text-txt">
          <span className="min-w-0 flex-1 basis-full text-muted">{t("choiceTitle")}</span>
          <button ref={nativeRef} type="button" data-testid="mem-target-native"
            onClick={() => void capture(true)}
            className="rounded-md border border-line bg-elev px-2 py-1 text-txt hover:text-violet focus-visible:outline focus-visible:outline-violet">
            {t("choiceNative")}
          </button>
          <button type="button" data-testid="mem-target-hindsight"
            onClick={chooseHindsight}
            className="rounded-md border border-line bg-elev px-2 py-1 text-txt hover:text-violet focus-visible:outline focus-visible:outline-violet">
            {t("choiceHindsight")}
          </button>
          <button type="button" data-testid="mem-target-cancel" onClick={cancelChoose} aria-label={t("choiceCancel")}
            className="inline-flex items-center rounded px-1 py-0.5 text-faint hover:text-txt focus-visible:outline focus-visible:outline-violet">
            <X aria-hidden className="size-3" />
          </button>
        </div>
      )}
    </div>
  );
}

export type { RememberState };

// ── 当前会话「立即分析」入口 ──

/**
 * 聊天里的第二个记忆入口（契约 §0「设置页多选本人历史会话提炼」在聊天内的单会话形态）：
 * 把**当前会话**整体送提炼（``POST …/memory/distill`` trigger=history，只选本会话），结果一律进待审。
 * 与单条「记住」并列存在：单条是精确采集，整会话是「立即分析」。
 *  - Hindsight 会话不显示（原生提炼不适用，去设置里做单次导入）；会话记忆 off → 禁用并说明；
 *  - 没有可分析的用户消息 / 助手正在回复 / 非个人会话 / 未绑定智能体 → 不显示；
 *  - 提示以 HTTP 结果为准：进待审的条数、没有提炼出内容、模型不可用（不算完成）、被策略拒绝的原因。
 */
export function AnalyzeSessionBar({ context, analyzableTurns, running }: {
  context: RememberContext; analyzableTurns: number; running: boolean;
}) {
  const { tr } = useChatT();
  const t = (key: string, values?: Record<string, string | number>) => tr(`remember.${key}`, values);
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  const distill = context.client?.distillHistory;
  const visible = !!context.client && !!context.agentId && !!context.sessionId && context.memoryMode !== "hindsight"
    && context.sessionType !== "team" && context.sessionType !== "team-member";
  if (!visible || (analyzableTurns === 0 && !busy)) return null;
  const blocker = rememberBlocker({ hasClient: !!context.client, agentId: context.agentId, sessionType: context.sessionType,
    memoryMode: context.memoryMode, text: "x" });
  const disabled = busy || running || blocker !== "" || !distill;
  const title = blocker === "memory_off" ? t("disabledSessionOff")
    : blocker === "no_agent" ? t("disabledNoAgent")
    : !distill ? t("disabledUnavailable") : t("analyzeTitle");
  const analyze = async () => {
    if (disabled || !context.client || !context.agentId || !distill) return;
    const requestId = newRequestId();
    markOwnRequest(requestId);
    setBusy(true);
    try {
      const result = await distill(context.agentId, [context.sessionId], { request_id: requestId });
      const feedback = analyzeFeedbackOf(result);
      pushNotice(feedback.key === "analyzeFailed" ? "warn" : feedback.count > 0 ? "success" : "info",
        t(feedback.key, { count: feedback.count }), { source: "general", inbox: false, dedupeKey: `remember:${requestId}` });
    } catch (err) {
      const key = errorKeyOf(err);
      pushNotice("error", t(`errors.${key}`), {
        source: "general", inbox: false, dedupeKey: `remember:${requestId}`,
        ...(key === "capture_off" && context.agentId ? {
          action: { label: t("goSettings"), onClick: () => router.push(SETTINGS_MEMORY_PATH(context.agentId as string)) },
        } : {}),
      });
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="my-2 flex justify-center" data-testid="msg-analyze-session" data-mode={context.policy.mode} data-blocker={blocker || undefined}>
      <button type="button" data-testid="msg-analyze-session-btn" disabled={disabled} onClick={() => void analyze()} title={title} aria-label={title}
        className="rounded-full border border-line bg-card px-3 py-1 text-[11px] text-muted transition-colors hover:bg-elev hover:text-violet focus-visible:outline focus-visible:outline-violet disabled:cursor-not-allowed disabled:opacity-50">
        <Bookmark aria-hidden className={`mr-1 inline size-3 ${busy ? "animate-pulse" : ""}`} />
        {busy ? t("busy") : t("analyzeAction")}
      </button>
    </div>
  );
}
