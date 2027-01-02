"use client";

// useComposerSend — composer 的发送管线（自 ChatStream.tsx 机械拆出，行为
// 逐字一致）：↑/↓ 输入历史、parked 卡片的「回答/改主意」分派、忙碌时的
// steering 排队、首页懒建会话后的首发。attemptSend 仍留在 ChatStream（它与
// engine 的 refs 互相依赖），这里只调用它。

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";
import { useTranslations } from "next-intl";
import type { useGinno } from "@/lib/store";
import type { SessionMeta } from "@/lib/types";
import { createKeyConflict, forgetCreateKey, takeCreateKey } from "@/lib/createKey";
import { HOME_SLOT, draftSlotOf, type useChatStreamEngine } from "../useChatStreamEngine";
import type { useModelPick } from "../useModelPick";
import type { useComposerFiles } from "../useComposerFiles";
import { pruneMentions, dedupeMentions, type MenuItem, type ResolvedMention, type Trigger , materializeMentions, mentionDisplayMap} from "../commandMenu";
import {
  appendEntry,
  initHistory,
  seedEntries,
  type HistoryState,
} from "../inputHistory";
import {
  type Attachment,
  type ChatMsg,
  type FileAttachment,
  type PermissionPrompt,
  type SendPayload,
  type VersionPropose,
} from "../streamCore";
import { parsePeerTarget } from "./peerTarget";
import { resolveDraftAgentId } from "@/lib/draftTarget";
import { appendPageReference, withoutPageReference } from "../mcpApps/pageReference";
import { appendDelegatedQuotes, splitDelegatedQuotes, type DelegatedQuote } from "@/lib/delegatedReferences";

const NO_QUOTES: readonly DelegatedQuote[] = [];

export function useComposerSend({
  g,
  session,
  pageRef,
  diagram,
  trackAppTurn,
  delegatedQuotes = NO_QUOTES,
  clearDelegatedQuotes,
  input,
  setInput,
  attachments,
  setAttachments,
  fileAttachments,
  setFileAttachments,
  target,
  setTarget,
  setMenu,
  parked,
  permission,
  propose,
  imagesReading,
  showComposerHint,
  attemptSend,
  isReplacingSession,
  pendingModelSave,
  onSubmit,
  storeRef,
  busyBySessionRef,
  mentionsRef,
  enqueueSteer,
  steerQ,
  respond,
  respondPropose,
  homeCreatingRef,
  homeModel,
  pendingMounts,
  resetPendingMounts,
  curSessionIdRef,
  connectSession,
  pendingDocsRef,
  pendingPathsRef,
  uploadOneDoc,
  attachOne,
  waitForSocketOpen,
  compactionRef,
  draftCacheRef,
  onRecap,
}: {
  g: ReturnType<typeof useGinno>;
  session: SessionMeta | null;
  pageRef?: string;
  diagram?: ReturnType<typeof import("../mcpApps/useDiagramCopy").useDiagramCopy>;
  trackAppTurn?: (turnId: string, replyId?: string) => void;
  delegatedQuotes?: readonly DelegatedQuote[];
  clearDelegatedQuotes?: () => void;
  input: string;
  setInput: Dispatch<SetStateAction<string>>;
  attachments: Attachment[];
  setAttachments: Dispatch<SetStateAction<Attachment[]>>;
  fileAttachments: FileAttachment[];
  setFileAttachments: Dispatch<SetStateAction<FileAttachment[]>>;
  target: string | null;
  setTarget: Dispatch<SetStateAction<string | null>>;
  setMenu: Dispatch<SetStateAction<{ items: MenuItem[]; active: number; trigger: Trigger } | null>>;
  parked: boolean;
  permission: PermissionPrompt | null;
  propose: VersionPropose | null;
  imagesReading: number;
  showComposerHint: (msg: string) => void;
  attemptSend: (sid: string, payload: SendPayload, userMsgId?: string, fromComposer?: boolean) => void;
  isReplacingSession: (sid: string) => boolean;
  pendingModelSave: (sid: string) => Promise<boolean> | undefined;
  onSubmit: (fromRecap?: boolean) => void;
  storeRef: { current: Record<string, ChatMsg[]> };
  busyBySessionRef: { current: Record<string, boolean> };
  mentionsRef: { current: Record<string, ResolvedMention[]> };
  enqueueSteer: ReturnType<typeof useChatStreamEngine>["enqueueSteer"];
  steerQ: ReturnType<typeof import("@/lib/steerQueue").useSteerQueue>;
  respond: ReturnType<typeof useChatStreamEngine>["respond"];
  respondPropose: ReturnType<typeof useChatStreamEngine>["respondPropose"];
  homeCreatingRef: { current: boolean };
  homeModel: ReturnType<typeof useModelPick>["homeModel"];
  pendingMounts: ReturnType<typeof useModelPick>["pendingMounts"];
  resetPendingMounts: ReturnType<typeof useModelPick>["resetPendingMounts"];
  curSessionIdRef: { current: string | null };
  connectSession: ReturnType<typeof useChatStreamEngine>["connectSession"];
  pendingDocsRef: { current: Array<{ file: File; tmpId: string }> };
  pendingPathsRef: { current: Array<{ path: string; tmpId: string }> };
  uploadOneDoc: ReturnType<typeof useComposerFiles>["uploadOneDoc"];
  attachOne: ReturnType<typeof useComposerFiles>["attachOne"];
  waitForSocketOpen: ReturnType<typeof useChatStreamEngine>["waitForSocketOpen"];
  draftCacheRef: ReturnType<typeof useChatStreamEngine>["draftCacheRef"];
  /** Read the session phase directly so a keypress cannot race a React render. */
  compactionRef: ReturnType<typeof useChatStreamEngine>["compactionRef"];
  /** Manual /recap command (client-side command: never sent to the model). */
  onRecap?: () => void;
}) {
  const tc = useTranslations("chat");
  const td = useTranslations("delegatedChat");
  // Composer ↑/↓ input history, per session (shell-style recall; the seed
  // comes from the session's already-loaded user messages, so a reload or
  // device switch still recalls the full history). See inputHistory.ts.
  const inputHistoryRef = useRef<Record<string, HistoryState>>({});
  const checking = useRef<symbol>();
  const queuedSave = useRef<Promise<boolean> | null>(null);
  // P02-02：创建进行中的可见状态（ref 只挡重复提交，不触发渲染）。幂等键的记忆
  // 放在 createKey 模块级（组件重挂载也不丢，见 takeCreateKey）。
  const [creating, setCreating] = useState(false);
  const latestDraft = useRef({ sid: session?.id, pageRef, input, attachments, fileAttachments, target, delegatedQuotes, sendDraft });
  latestDraft.current = { sid: session?.id, pageRef, input, attachments, fileAttachments, target, delegatedQuotes, sendDraft };
  useEffect(() => () => { queuedSave.current = null; checking.current = undefined; }, [session?.id, pageRef]);

  // Questions have a separate editor. Permissions and proposals retain the
  // original change-of-mind path (steering design §3.4).
  function handleParkedSend(sid: string, text: string, agentId: string | null) {
    if (permission) {
      // Change of mind: don't run this tool, do what I just said instead. The
      // steer is stashed FIRST (one socket is FIFO), so the resumed segment
      // absorbs it — the deny routes straight back to `agent` (graph.py), which
      // is why the parked case needs no second injection mechanism.
      enqueueSteer(sid, text, agentId);
      respond("deny", permission.target);
      return;
    }
    if (propose) {
      enqueueSteer(sid, text, agentId);
      respondPropose("deny");
      return;
    }
  }

  // ---- composer ↑/↓ input history (inputHistory.ts) ----------------------
  /** 懒构建该会话的输入历史(首次按 ↑/↓ 或首次发送时调用一次):种子 =
   *  store 已重建的 user 消息文本。payloadFromBlocks 对 subagent 注入/纯附件
   *  消息产出的 text 为空,seedEntries 滤空即天然排除,无需块类型黑名单。 */
  function historyFor(sid: string): HistoryState {
    const st = inputHistoryRef.current[sid];
    if (st) return st;
    const seeded = initHistory(
      seedEntries(
        (storeRef.current[sid] ?? [])
          .filter((m) => m.role === "user")
          .map((m) => withoutPageReference(splitDelegatedQuotes(m.sendPayload?.text ?? "").text)),
      ),
    );
    inputHistoryRef.current[sid] = seeded;
    return seeded;
  }

  function send() {
    sendDraft();
  }

  /** 会话回顾「下一步」按钮：把这一步的文字填进输入框并立即发送（走同一条
   *  sendDraft 管线：忙碌时入 steer 队列、被闸门挡住时文字留在输入框可编辑）。 */
  function runRecapStep(step: string) {
    const text = step.trim();
    if (!text || !session || session.id !== curSessionIdRef.current || parked) return;
    // A suggested action must never replace a draft or send its attachments.
    if (input || target || attachments.length || fileAttachments.length || imagesReading || delegatedQuotes.length || pageRef) return;
    setInput(text);
    sendDraft(false, text);
  }

  // A completed async check can only resume the unchanged draft in this session.
  function resumeDraft(sid: string, verified = false) {
    const draft = latestDraft.current;
    if (draft.sid === sid && curSessionIdRef.current === sid && draft.input === input && draft.pageRef === pageRef
        && draft.attachments === attachments && draft.fileAttachments === fileAttachments
        && draft.target === target && draft.delegatedQuotes === delegatedQuotes) draft.sendDraft(verified);
  }

  function sendDraft(verified = false, overrideText?: string) {
    // overrideText：绕过当前 state 的替换文本（会话回顾「下一步」按钮同帧
    // setInput 后立即发送用；React state 尚未刷新，不能从闭包的 input 读）。
    const rawInput = overrideText !== undefined ? overrideText : input;
    // 显示形态 → 协议 token 还原（mention 选中后输入框存的是 emoji+名）。
    const text = materializeMentions(rawInput.trim(), mentionDisplayMap);
    const readyFiles = fileAttachments.filter((f) => !f.uploading);
    // In-flight gate, image half (pre-existing bug, both plain sends and
    // steers): readImage is async, so `attachments` lags a just-dropped image.
    // Sending now would silently drop it. Visible hint instead of a no-op.
    if (imagesReading > 0) {
      showComposerHint(tc("composer.hintImagesProcessing"));
      return;
    }
    if (!session) {
      // Home: dropped-file chips are intentionally deferred until the session
      // exists (pendingDocsRef / pendingPathsRef) — they must NOT count as
      // "upload in flight", or send dead-locks on the very uploads it triggers
      // (2026-08-19: 新建会话拖入图片永远发不出去). createAndSend flushes them.
      if (!text && attachments.length === 0 && fileAttachments.length === 0) return;
      void createAndSend({ text, images: attachments, files: readyFiles });
      return;
    }
    const sid = session.id;
    if (isReplacingSession(sid)) {
      showComposerHint(tc("composer.replacingSession"));
      return;
    }
    const compacting = !!compactionRef.current[sid];
    if (compacting && (parked || /^\/recap\s*$/i.test(text))) {
      showComposerHint(tc("sendFailed.compacting"));
      return;
    }
    // /recap is a client-side command: it calls the recap endpoint and never
    // reaches the model or the turn stream (works while idle or parked).
    if (onRecap && /^\/recap\s*$/i.test(text)) {
      onSubmit();
      inputHistoryRef.current[sid] = appendEntry(historyFor(sid), text);
      setInput("");
      setAttachments([]);
      setFileAttachments([]);
      setTarget(null);
      setMenu(null);
      onRecap();
      return;
    }
    // peer:<slug> 前缀的 target 只可能来自首页执行方选择器（会话内不渲染
    // peer chips）；万一残留到这里，按「未暂选」处理——绝不把前缀串当
    // agent id 发出去（remote-session-design.md R3）。
    const localTarget = parsePeerTarget(target) ? null : target;
    if (delegatedQuotes.length && (parked || busyBySessionRef.current[sid])) {
      showComposerHint(td("quoteWaitForTurn"));
      return;
    }
    // Parked at a card: the user is answering or changing their mind, not
    // queueing (design §3.4). Checked BEFORE the busy gate because a parked
    // turn is still busy but must never receive a queue entry. (Answering is
    // deliberately not gated on attachments — it carries text only.)
    if (permission?.cuaWaitId) {
      showComposerHint(tc("browserAccess.pendingHint"));
      return;
    }
    if (parked) {
      // Never consume an ordinary draft as an answer while the editor is
      // mounting, reconnecting or waiting for an in-flight model switch.
      if (!permission && !propose) return;
      if (!text) return;
      onSubmit();
      inputHistoryRef.current[sid] = appendEntry(historyFor(sid), text);
      handleParkedSend(sid, text, localTarget ?? session.agent_id ?? null);
      setInput("");
      setMenu(null);
      return;
    }
    // In-flight gate, document half: a chip still uploading is not in
    // `readyFiles`, so this used to return SILENTLY — send appeared dead. Show
    // why instead (brief §3).
    if (readyFiles.length !== fileAttachments.length) {
      showComposerHint(tc("composer.hintFileUploading"));
      return;
    }
    if (!text && attachments.length === 0 && readyFiles.length === 0 && !delegatedQuotes.length) return;
    const saving = !busyBySessionRef.current[sid] ? pendingModelSave(sid) : undefined;
    if (saving) {
      if (queuedSave.current === saving) return;
      queuedSave.current = saving;
      showComposerHint(tc("serviceTier.saving"));
      void saving.then((saved) => {
        if (queuedSave.current !== saving) return;
        queuedSave.current = null;
        if (saved) resumeDraft(sid);
      });
      return;
    }
    if (diagram && !text.startsWith("/")) {
      if (diagram.blocked || !pageRef) return;
      if (!verified) {
        if (checking.current) return;
        const token = checking.current = Symbol();
        void diagram.check().then(file => {
          if (checking.current !== token) return;
          checking.current = undefined;
          if (!file) return;
          if (file.mtime !== diagram.file?.mtime) return showComposerHint(tc("mcpApp.copyChanged"));
          resumeDraft(sid, true);
        });
        return;
      }
    }
    onSubmit(overrideText !== undefined);
    // attemptSend appends the local turn synchronously, even when delivery fails.
    // A steer instead belongs to the current turn. Keep this local to the selected app.
    const track = () => {
      if (!trackAppTurn) return;
      const rows = storeRef.current[sid] ?? [];
      for (let i = rows.length - 1; i >= 0; i--) {
        const row = rows[i];
        if (row.role === "system") continue;
        if (row.turnId) trackAppTurn(row.turnId, row.role === "assistant" ? row.id : undefined);
        return;
      }
    };
    const referenced = appendPageReference(text, pageRef);
    const agentId = session.remote_peer ? null : (session.agent_id ?? null);
    const mentions = dedupeMentions(pruneMentions(mentionsRef.current[sid] ?? [], rawInput));
    if (compacting || steerQ.itemsFor(sid).some(item => item.deferred)) {
      // Manual /compact releases its command bubble early. Automatic compaction
      // can be inside a live turn. Never race either one with a wire send.
      steerQ.enqueue({
        sessionId: sid, turnId: "", deferred: true,
        text: appendDelegatedQuotes(referenced, delegatedQuotes),
        images: attachments, files: readyFiles, mentions,
        agentId,
      });
      inputHistoryRef.current[sid] = appendEntry(historyFor(sid), text);
      if (delegatedQuotes.length) clearDelegatedQuotes?.();
      mentionsRef.current[sid] = [];
      setInput("");
      setAttachments([]);
      setFileAttachments([]);
      setTarget(null);
      setMenu(null);
      return;
    }
    if (busyBySessionRef.current[sid]) {
      // A turn is running → this is steering, not a
      // new turn: queue it for the next superstep of the turn that is
      // already going (design §3.1). Text AND attachments ride the steer.
      inputHistoryRef.current[sid] = appendEntry(historyFor(sid), text);
      track();
      enqueueSteer(
        sid,
        referenced,
        localTarget ?? session.agent_id ?? null,
        attachments,
        readyFiles,
      );
      setInput("");
      setAttachments([]);
      setFileAttachments([]);
      setTarget(null);
      setMenu(null);
      return;
    }
    // 个人会话身份固定（agent 方案 P03）：只下发绑定身份（远端会话不带本地
    // agent）。没有 PATCH、没有默认人兜底——旧会话身份缺失时服务端按守卫落定。
    inputHistoryRef.current[sid] = appendEntry(historyFor(sid), text);
    // Not connected? No silent no-op — the bubble is still created and lands
    // in the failed state (red ❗) so the send attempt always has a visible
    // outcome and can be retried.
    const message = appendDelegatedQuotes(referenced, delegatedQuotes);
    attemptSend(sid, { text: message, images: attachments, files: readyFiles, mentions, agentId }, undefined, true);
    track();
    if (delegatedQuotes.length) clearDelegatedQuotes?.();
    setInput("");
    setAttachments([]);
    setFileAttachments([]);
    setTarget(null);
    setMenu(null);
    mentionsRef.current[sid] = [];
  }

  /** Lazy creation: home composer send creates the session, flushes buffered
   *  attachments, awaits the socket, then posts the turn. */
  async function createAndSend(payload: {
    text: string;
    images: Attachment[];
    files: FileAttachment[];
  }) {
    if (homeCreatingRef.current) return;
    homeCreatingRef.current = true;
    setCreating(true);
    // Fire 即清空 composer——必须赶在 g.newSession 之前(同步)。engine 的会话
    // 切换 effect([session?.id])在 home→会话时把「当次渲染的 input/附件」存进
    // HOME_SLOT 草稿槽；newSession 内部 setActiveSessionId 触发它时若 composer
    // 还没清(原实现清在 await 链末尾，effect 闭包里是旧值)，已发送的文本就被
    // 存成首页草稿——回到新建对话，发过的内容重新出现(用户报告 2026-10-15)。
    // 先清则 effect 存进槽的是空值；未发送文本的 ⌘N 往返保留草稿是特性，不受
    // 影响。创建失败/异常按原样恢复(保持「banner 报错、composer 留字」契约)。
    const prevInput = input;
    const prevImages = attachments;
    const prevFiles = fileAttachments;
    const restoreComposer = () => {
      setInput(prevInput);
      setAttachments(prevImages);
      setFileAttachments(prevFiles);
    };
    setInput("");
    setAttachments([]);
    setFileAttachments([]);
    try {
      // 执行方分流（remote-session-design.md R3 定案 #10）：target 带
      // peer:<slug> 前缀 = 用户选了远端节点 → 会话挂 remote_peer，本地
      // agent_id 不下发（执行方在远端，本地 persona 无意义）；否则维持
      // 原本地 agent 懒创建行为，逐字不变。
      // 目标优先级（P02）：本次显式选择 > 入口指定的草稿人 > 用户默认 > 首个。
      // 显式目标失效（已归档/删除）时服务端 422 AGENT_UNAVAILABLE，下方 s 为
      // null → 文本/附件/目录原样留在草稿，不回退默认人。
      const peerSlug = parsePeerTarget(target);
      const agentId = peerSlug
        ? null
        : resolveDraftAgentId({ target, draftAgentId: g.draftAgentId, agents: g.agents });
      // 创建请求的有效载荷（挂载、模型、远端）。重试**原样重放**这一份——服务端
      // 按规范化创建意图校验同键是否同一创建，载荷变了就是另一份草稿。
      const createOpts = {
        ...(homeModel ?? {}),
        // 出生即挂载：pending 目录随建会话请求提交(后端 create_session 原生支持)
        context_folders: pendingMounts.ids.length ? pendingMounts.ids : undefined,
        primary_folder: pendingMounts.primary ?? undefined,
        remote_peer: peerSlug ?? undefined,
      };
      // 创建幂等键按**草稿**记（createKey.ts）：同一份草稿（同槽、同目标、同
      // 创建载荷、同正文与附件）的重试复用上次的键——「服务端已建、响应丢失」时
      // 返回同一个会话（同一 sid）；同角色下换了正文/挂载的另一份草稿换新键，
      // 绝不把新草稿发进旧会话。默认人口径与 resolveDraftAgentId 一致（设置
      // 默认 → 列表首位）：首次发送时角色列表可能还没到（agentId=null），重试
      // 解析出默认人仍是同一份草稿，沿用首次的下发方式。
      const draft = {
        slot: g.draftAgentId ? draftSlotOf(g.draftAgentId) : HOME_SLOT,
        agentId,
        peer: peerSlug,
        defaultAgentId: resolveDraftAgentId({ target: null, draftAgentId: null, agents: g.agents }),
        request: createOpts,
        text: payload.text,
        files: [
          ...payload.images.map((im) => `image:${im.mediaType}:${im.name}`),
          ...payload.files.map((f) => `file:${f.name}`),
          ...pendingDocsRef.current.map((d) => `doc:${d.file.name}:${d.file.size}`),
          ...pendingPathsRef.current.map((n) => `path:${n.path}`),
        ],
      };
      const memo = takeCreateKey(draft);
      const s = await g.newSession(memo.agentId ?? undefined, {
        create_key: memo.key,
        ...createOpts,
      });
      if (!s) {
        restoreComposer(); // sessionError banner carries the reason
        // 服务端判「同键不同创建意图」（409）：这份草稿的键已对不上旧会话，作废
        // 后下次重试换新键另起创建，不会永远卡在同一个冲突上。
        if (createKeyConflict()) forgetCreateKey(draft);
        return;
      }
      forgetCreateKey(draft);
      // 草稿已消费：手选身份不留给下一份草稿（engine 的切槽 effect 在
      // newSession 触发时就已把 target 存进槽，这里清掉）。
      const consumed = draftCacheRef.current[draft.slot];
      if (consumed) delete consumed.target;
      curSessionIdRef.current = s.id;
      connectSession(s.id);
      const docs = pendingDocsRef.current;
      pendingDocsRef.current = [];
      const natives = pendingPathsRef.current;
      pendingPathsRef.current = [];
      // Collect the resolved entries so they ride in the turn payload — the
      // fileAttachments state update above hasn't rendered yet in this closure.
      const flushed: FileAttachment[] = [];
      for (const d of docs) {
        const e = await uploadOneDoc(s.id, d.file, d.tmpId);
        if (e) flushed.push(e);
      }
      for (const n of natives) {
        const e = await attachOne(s.id, n.path, n.tmpId);
        if (e) flushed.push(e);
      }
      // The socket race fix: await open instead of failing fast. Timeout
      // degrades to attemptSend's retryable failed bubble.
      await waitForSocketOpen(s.id);
      attemptSend(s.id, {
        ...payload,
        files: [...payload.files, ...flushed],
        mentions: [],
        agentId,
      });
      setTarget(null);
      setMenu(null);
      // 下一个新会话按库里的 auto_mount 条目重新预填(手动改动不跨会话残留)。
      void resetPendingMounts();
    } catch (e) {
      // 兜底：发送链上的任何异常都不吞用户文本——原实现清空在末尾，异常时
      // 文本天然保留；清空前移后在这里补齐同等保证。
      restoreComposer();
      throw e;
    } finally {
      homeCreatingRef.current = false;
      setCreating(false);
    }
  }

  return { send, historyFor, inputHistoryRef, creating, runRecapStep };
}
