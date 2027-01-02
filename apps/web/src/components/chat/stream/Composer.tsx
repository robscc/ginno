"use client";

// Composer — 输入框及其周边 UI（自 ChatStream.tsx 机械拆出，渲染逐字一致）。
// 所有状态仍归 ChatStream（composer 是单实例、home/session 两槽按 key 重挂，
// 状态必须留在父级），这里只接收状态 + 回调并渲染。

import type { Dispatch, MutableRefObject, ReactNode, SetStateAction } from "react";
import { useEffect, useRef, useState } from "react";
import { Boxes, Paperclip, Keyboard, ArrowUp, AlertCircle, Loader2, Server, Square, RotateCcw, Mic, MessageCircleQuestion, X, BookOpen } from "lucide-react";
import Link from "next/link";
import { useVoiceDictation, VOICE_SETTINGS_PATH } from "./useVoiceDictation";
import { useTranslations } from "next-intl";
import { t } from "@/i18n/provider";
import type { useGinno } from "@/lib/store";
import { ContextFoldersChip } from "@/components/shell/ContextFoldersChip";
import { ComposerMenu } from "@/components/chat/ComposerMenu";
import { pruneMentions, mentionAtomicDeleteStart, nextEnabledIndex } from "@/components/chat/commandMenu";
import { isRemoteSession, isSyncReadonly, syncReadonlyHolder } from "@/components/chat/remoteGuard";
import type { MenuItem, ResolvedMention, Trigger } from "@/components/chat/commandMenu";
import type { SessionMeta } from "@/lib/types";
import {
  caretOnFirstLine,
  caretOnLastLine,
  navDown,
  navUp,
  type HistoryState,
} from "../inputHistory";
import type { Attachment, FileAttachment } from "../streamCore";
import type { SteerItem } from "@/lib/steerQueue";
import { QueueBar } from "./QueueBar";
import { ModelChipMenu } from "./ModelChipMenu";
import { ThinkingButton } from "./ThinkingButton";
import { ServiceTierButton } from "./ServiceTierButton";
import { ToolPolicyPopover } from "./ToolPolicyPopover";
import { QuestionComposer, type QuestionEditor } from "./QuestionComposer";
import { ConnStatusChip } from "./ConnStatusChip";
import { ComposerAttachmentRows, ImagesReadingRow } from "./ComposerAttachmentRows";
import { ModBand, type ModBandGroup } from "../mod/ModBand";
import type { useModelPick } from "../useModelPick";
import { editBtwDraft, type BtwMode } from "./btwPrefix";

import { btwActive as btwActiveCard, useBtwCards } from "../btwStore";
import { ACTION_BTN, COMPOSER_NARROW_PX } from "./uiCompact";
import { ComposerOverflow, OverflowRow, useComposerNarrow } from "./ComposerOverflow";


type MenuState = { items: MenuItem[]; active: number; trigger: Trigger } | null;

export function Composer({
  appMode = false,
  question,
  g,
  session,
  isHome,
  delegatedQuotes,
  running,
  parked,
  compacting = false,
  wsStatus,
  onReconnect,
  composerHint,
  imagesReading,
  steerItems,
  dropSteer,
  recallSteers,
  composerBoxRef,
  textareaRef,
  fileRef,
  composerH,
  setComposerH,
  onResizeStart,
  dragOver,
  setDragOver,
  addFiles,
  input,
  setInput,
  attachments,
  setAttachments,
  fileAttachments,
  setFileAttachments,
  menu,
  setMenu,
  pickItem,
  recomputeMenu,
  mentionsRef,
  historyFor,
  inputHistoryRef,
  send,
  referenceBlocked,
  stopTurn,
  sendBtw,
  goalActive,
  modBands,
  onModUiPress,
  model,
  inputLockedReason,
  homeCreating,
  onRecap,
  recapBusy,
}: {
  appMode?: boolean;
  g: ReturnType<typeof useGinno>;
  session: SessionMeta | null;
  isHome: boolean;
  /** 首页首条消息的建会话请求进行中（P02-02）：显示稳定的忙碌状态。 */
  homeCreating: boolean;
  delegatedQuotes?: ReactNode;
  running: boolean;
  parked: boolean;
  question?: QuestionEditor;
  /** 压缩进行中（2026-11-12）：锁输入与发送——压缩期间的消息会落进
   * 旧历史被一并摘要，语义错误。 */
  compacting?: boolean;
  wsStatus: "connecting" | "live" | "reconnecting" | "offline";
  onReconnect: () => void;
  composerHint: string | null;
  imagesReading: number;
  steerItems: SteerItem[];
  dropSteer: (sid: string, steerId: string) => void;
  recallSteers: (sid: string) => void;
  composerBoxRef: MutableRefObject<HTMLDivElement | null>;
  textareaRef: MutableRefObject<HTMLTextAreaElement | null>;
  fileRef: MutableRefObject<HTMLInputElement | null>;
  composerH: number | undefined;
  setComposerH: Dispatch<SetStateAction<number | undefined>>;
  onResizeStart: (e: React.PointerEvent) => void;
  dragOver: boolean;
  setDragOver: Dispatch<SetStateAction<boolean>>;
  addFiles: (files: FileList | File[] | null) => Promise<void>;
  input: string;
  setInput: Dispatch<SetStateAction<string>>;
  attachments: Attachment[];
  setAttachments: Dispatch<SetStateAction<Attachment[]>>;
  fileAttachments: FileAttachment[];
  setFileAttachments: Dispatch<SetStateAction<FileAttachment[]>>;
  menu: MenuState;
  setMenu: Dispatch<SetStateAction<MenuState>>;
  pickItem: (item: MenuItem) => void;
  recomputeMenu: (text: string) => void;
  mentionsRef: { current: Record<string, ResolvedMention[]> };
  historyFor: (sid: string) => HistoryState;
  inputHistoryRef: { current: Record<string, HistoryState> };
  send: () => void;
  referenceBlocked?: boolean;
  stopTurn: () => void;
  /** 运行中侧问（side-question-design.md §1）：发独立 `btw` 帧，不走
   *  steering 队列。 */
  sendBtw: (text: string) => boolean;
  goalActive: boolean;
  modBands: ModBandGroup[] | undefined;
  onModUiPress: (sessionId: string, generation: number, actionId: string) => void;
  model: ReturnType<typeof useModelPick>;
  /** 外部硬锁（团队空间停止 / 暂停）：键盘、点击、程序提交全部不发请求；
   *  文案即原因（与可见的禁用提示同源）。查阅 / 恢复 / 切换由调用方另行保留。 */
  inputLockedReason?: string;
  /** Session recap entry (same action as the /recap command). */
  onRecap?: () => void;
  recapBusy?: boolean;
}) {
  // 外部硬锁优先于一切发送路径（Enter / 按钮 / 侧问 / 语音 / 程序 send()）。
  const hardLocked = !!inputLockedReason;
  const [policyOpen, setPolicyOpen] = useState(false);
  const ctp = useTranslations("composer.toolPolicy");
  const tc = useTranslations("chat");
  const tv = useTranslations("settings.voice");
  const voice = useVoiceDictation(session?.id, composerBoxRef, () => {
    const el = textareaRef.current;
    const begin = el?.selectionStart ?? input.length;
    const end = el?.selectionEnd ?? input.length;
    return (text) => {
      const left = input.slice(0, begin);
      const right = input.slice(end);
      const lead = /[A-Za-z0-9]$/.test(left) && /^[A-Za-z0-9]/.test(text) ? " " : "";
      const tail = /[A-Za-z0-9]$/.test(text) && /^[A-Za-z0-9]/.test(right) ? " " : "";
      const next = `${left}${lead}${text}${tail}${right}`;
      // If a separate draft action changed the document, append without replacing text.
      setInput((current) => current === input ? next : `${current}${current ? " " : ""}${text}`);
      requestAnimationFrame(() => {
        if (textareaRef.current !== el || !el) return;
        el.focus();
        const caret = el.value === next ? begin + lead.length + text.length : el.value.length;
        el.setSelectionRange(caret, caret);
      });
    };
  });
  const voiceBusy = voice.phase !== "idle" && voice.phase !== "failed";
  const sendDraft = () => {
    if (hardLocked) return;
    if (voice.blocked()) return;
    // A plain mirror: the server refuses the turn anyway; not sending at all
    // avoids a message bubble that only draws an error. (A handed-off
    // conversation DOES send — the holder runs it.)
    if (lockedMirror) return;
    if (voice.phase === "failed") voice.cancel();
    if (btwMode) {
      // 侧问：只发纯文本的独立帧——不是 steer、不建消息气泡、不动附件。
      const text = input.trim();
      if (!text || btwActive || !btwAvailable) return;
      if (!sendBtw(text)) return;
      setInput("");
      setBtwMode(false);
      return;
    }
    send();
  };

  // 远端会话（审计 C2）：remote turn 只转发 user_text，附件/@mention/slash
  // skill 都到不了对端——入口全部禁用并说明原因（发送纯文本不受影响；
  // 后端 fail-loud 由 C1 补）。范式同 ModelChipMenu：disabled + tooltip。
  // 跨设备会话同步——两种「在别的设备上执行」：
  // · 已交接（有持有方）：这里可以打字，由持有方执行，事件回放回来；
  // · 只读镜像（没有持有方）：没人替我们跑，服务端会拒，这里先关掉发送并说明原因。
  // 个人会话身份只读（agent 方案 v1.3 P03）：升级前没有身份的旧会话、绑定角色
  // 已被删除的会话——服务端一律拒绝写入，这里先关掉发送并说明原因。
  const agentReadonly = session?.agent_readonly ?? null;
  // 首页建会话失败（P02-02）：草稿与附件已原样恢复，失败提示与重试相邻。
  const createFailed = !!(
    isHome && !homeCreating && g.sessionError
    && (input.trim() || attachments.length > 0 || fileAttachments.length > 0)
  );
  const readonlyMirror = isSyncReadonly(session);
  const readonlyHolder = readonlyMirror ? syncReadonlyHolder(session) : "";
  const handedOff = readonlyMirror && !!readonlyHolder;
  const lockedMirror = readonlyMirror && !handedOff;
  // 交接与会话级远端归属一样：附件、@提及、斜杠技能都在本地解析，带不到对方，
  // 入口整体禁用（与远端会话共用同一套守卫）。
  const remoteSession = isRemoteSession(session) || handedOff;
  // 侧问（side-question-design.md §1）：入口常驻。只有压缩中 / 远程会话 /
  // 只读会话置灰禁用；空闲、等待确认（停车）时同样可用（快照取提问时刻已
  // 提交的历史）。切会话即退出侧问模式，避免把下一条普通消息误发成侧问。
  const [btwMode, setBtwMode] = useState<BtwMode>(false);
  const composingRef = useRef(false);
  const backspaceAt = useRef<number | null>(null);
  const suppressRepeat = useRef(false);
  // 空输入退格的两段式选中态（2026-12-30 用户定稿：按两下删一个）：
  // 第一下把最后一个附件标记为「已选中」（色块在背后），第二下才删除。
  // 只可能选中最后一行最后一个（文件行优先于图片行，见 onKeyDown）。
  const [armedAttachment, setArmedAttachment] = useState<"image" | "file" | null>(null);
  const queueKey = steerItems.map((item) => item.steerId).join(",");
  useEffect(() => { backspaceAt.current = null; }, [session?.id, queueKey, input]);
  useEffect(() => {
    // 输入变化 / 切会话 / 附件增删都会清掉选中态：避免选中守卫指向错位的
    // 条目，或用户打完字再按 Backspace 时误删没有高亮的附件。
    setArmedAttachment(null);
  }, [session?.id, input, attachments.length, fileAttachments.length]);
  const tb = useTranslations("chat.btw");
  // 本会话已有侧问在进行（每会话同时只允许一个）——订阅 store，实时更新。
  useBtwCards(session?.id);
  const btwActive = !!btwActiveCard(session?.id);
  const btwShown = !!session?.id && !isHome;
  const btwDisabledReason = !btwShown
    ? ""
    : compacting
      ? tb("disabledCompacting")
      : remoteSession
        ? tb("disabledRemote")
        : lockedMirror || !!agentReadonly || hardLocked
          ? tb("disabledReadonly")
          : "";
  const btwAvailable = btwShown && !btwDisabledReason;
  useEffect(() => {
    if (!btwAvailable) setBtwMode(false);
  }, [btwAvailable]);
  // 紧凑桌面（ui-style.md「聊天与输入」）：输入框自身变窄时把低频的入口型
  // 按钮（斜杠 / 工具策略）收进「更多」；带当前状态的项（挂载、模型、思考、
  // 服务档位）和附件 / 语音 / 侧问 / 发送或停止始终留在栏上——已开启的档位
  // 收起来就认不出了，既有 packaged UI 用例也钉着它们在 390 宽仍可见。
  const narrow = useComposerNarrow(composerBoxRef, COMPOSER_NARROW_PX);
  useEffect(() => { setBtwMode(false); }, [session?.id]);
  // 只处理用户编辑，避免草稿恢复、切会话或运行状态变化重新解释文本。
  function updateDraft(value: string) {
    const { text, mode } = editBtwDraft(value, btwMode, btwAvailable && !voiceBusy && !btwActive);
    setBtwMode(mode);
    setInput(text);
    // 不让同名技能或描述匹配劫持 Enter（包括首页和空闲会话）。
    if (mode || value === "/btw" || text !== value) setMenu(null);
    else recomputeMenu(text);
    if (session) {
      mentionsRef.current[session.id] = pruneMentions(mentionsRef.current[session.id] ?? [], text);
    }
  }
  const exitBtwMode = () => setBtwMode(false);
  const {
    pendingMounts, setPendingMounts, modelOpen, setModelOpen, pickModel,
    enabledProviders, targetAgent, homeEffective, homeModelSource, modelChipLabel,
    thinkingEffort, pickModelAndThinking,
    serviceTiers, serviceTier, serviceTierBinding, pickServiceTier, modelSaving,
  } = model;

  const showThinking = !remoteSession && !readonlyMirror && !model.remoteTarget
    && !!(session ? session.model : homeEffective.model);
  const thinkingButton = showThinking && (
    <ThinkingButton key={`thinking:${serviceTierBinding}`} value={model.persistent ? "persistent" : thinkingEffort}
      levels={model.effortLevels} persistentAvailable={model.persistentAvailable}
      saving={modelSaving} fallbackFocus={textareaRef} onPick={model.pickThinking} />
  );
  const serviceTierButton = serviceTiers.length > 0 && (
    <ServiceTierButton key={serviceTierBinding} tiers={serviceTiers} value={serviceTier}
      saving={modelSaving} fallbackFocus={textareaRef} onPick={(tier) => void pickServiceTier(tier)} />
  );
  const policySession = session;
  const policyDialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (!policyOpen || !narrow) return;
    const dialog = policyDialog.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, [policyOpen, narrow, policySession?.id]);
  const closePolicy = () => {
    policyDialog.current?.close();
    setPolicyOpen(false);
    if (narrow) composerBoxRef.current?.querySelector<HTMLButtonElement>('[data-testid="composer-more"]')?.focus();
  };
  const policyPanel = policySession && policyOpen && (
    <ToolPolicyPopover
      key={policySession.id}
      sessionId={policySession.id}
      agentId={policySession.agent_id || undefined}
      onMemoryChange={(memory_mode) => g.applySessionPatch(policySession.id, { memory_mode })}
      onSkillsChanged={() => void g.reloadSkills()}
      onClose={closePolicy}
    />
  );


  {/* 上下文管理（Tool Policy P1，2026-11-12 拍板入口在输入框）：
      黑名单勾选 MCP/skills，下一轮生效。仅 session 存在时显示。 */}
  const policyEntry = policySession && (
    <div className="relative">
      <button
        onClick={() => setPolicyOpen((v) => !v)}
        aria-label={ctp("title")}
        aria-expanded={policyOpen}
        className={
          ACTION_BTN + " transition-colors hover:bg-card2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet " +
          (policyOpen ? "text-txt" : "text-muted")
        }
        title={ctp("title")}
      >
        <Boxes className="h-4 w-4" />
      </button>
      {!narrow && policyPanel && (
        <>
          <div className="fixed inset-0 z-40" onClick={closePolicy} />
          {policyPanel}
        </>
      )}
    </div>
  );
  const slashButton = <button
    onClick={() => {
      // Start a slash command — only valid as the FIRST token, so
      // this only makes sense on an empty composer. With existing
      // text we just focus the textarea instead of mangling it.
      if (!input.trim()) {
        setInput("/");
        requestAnimationFrame(() => {
          const el = textareaRef.current;
          if (el) {
            el.focus();
            el.setSelectionRange(1, 1);
          }
          recomputeMenu("/");
        });
      } else {
        textareaRef.current?.focus();
      }
    }}
    disabled={remoteSession || hardLocked}
    data-testid={remoteSession ? "composer-slash-remote" : undefined}
    title={hardLocked ? inputLockedReason : remoteSession ? tc("composer.remoteSlashTitle") : tc("composer.slashTitle")}
    aria-label={tc("composer.slashAria")}
    className={`${ACTION_BTN} hover:bg-card2 hover:text-muted disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-faint`}
    >
    <Keyboard className="h-4 w-4" />
  </button>;

  // Keep the component (and the box observed by useComposerNarrow) mounted.
  // An already active side question or recording keeps its own input until exit.
  if (question && !btwMode && !voiceBusy) {
    return (
      <div ref={composerBoxRef} data-chat-composer
        className="relative rounded-xl border border-violet/50 bg-card px-3 py-2 focus-within:border-violet"
        onDragOver={e => e.preventDefault()} onDrop={e => e.preventDefault()}>
        <QuestionComposer key={JSON.stringify([question.sid, question.block.id, question.block.qid])} {...question}
          live={question.live && !hardLocked && !lockedMirror && !agentReadonly}
          online={wsStatus === "live"} original={input}
          hasFiles={!!(attachments.length || fileAttachments.length || imagesReading)}
          reconnect={<ConnStatusChip wsStatus={wsStatus} onReconnect={onReconnect} />}
          sendSide={sendBtw} sideDisabled={btwDisabledReason || (btwActive ? tb("activeTitle") : "")} />
      </div>
    );
  }

  // Home uploads start only after lazy creation. In a session the queue and
  // ordinary send must both wait for all attachments to finish uploading.
  const draftBlocked = referenceBlocked || !!agentReadonly || homeCreating || voiceBusy || modelSaving || parked ||
    (!!session && fileAttachments.some(f => f.uploading)) ||
    (!input.trim() && !attachments.length && !fileAttachments.length && !delegatedQuotes);

  return (
    <div
      ref={composerBoxRef}
      /* 树拖拽（pointer events）用 elementFromPoint 识别这里为放置目标 */
      data-composer="1"
      onDragOver={(e) => {
        e.preventDefault();
        setDragOver(true);
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={(e) => {
        e.preventDefault();
        setDragOver(false);
        // 远端会话不收文件：拖入即静默丢弃只会读作「传了没反应」——这里
        // 不调 addFiles，附件禁用的 tooltip（回形针按钮）解释原因。
        if (remoteSession) return;
        void addFiles(e.dataTransfer.files);
      }}
      data-chat-composer
      data-recording={voiceBusy || undefined}
      className={`relative rounded-[12px] border bg-card p-[length:var(--ui-panel-pad,12px)] transition-colors focus-within:border-line2 ${
        dragOver || g.composerDragOver ? "border-violet/70 ring-2 ring-violet/30" : "border-line"
      }`}
    >
      {narrow && policyPanel && (
        <dialog
          ref={policyDialog}
          aria-label={ctp("title")}
          className="m-auto max-w-[calc(100vw-24px)] rounded-xl bg-card p-0 text-txt backdrop:bg-black/40 [&>[data-tool-policy]]:static [&>[data-tool-policy]]:mb-0"
          onCancel={(event) => { event.preventDefault(); closePolicy(); }}
          onClick={(event) => { if (event.target === event.currentTarget) closePolicy(); }}
        >
          {policyPanel}
        </dialog>
      )}
      <div
        onPointerDown={onResizeStart}
        title={tc("composer.resizeTitle")}
        onDoubleClick={() => setComposerH(undefined)}
        className="absolute -top-1 left-1/2 z-10 flex h-2 w-12 -translate-x-1/2 cursor-ns-resize items-center justify-center rounded-full hover:bg-line2/60"
        aria-label={tc("composer.resizeAria")}
      >
        <span className="h-0.5 w-6 rounded-full bg-line2" />
      </div>
      {menu && (
        <ComposerMenu
          items={menu.items}
          active={menu.active}
          onPick={pickItem}
          onHover={(i) => setMenu((m) => (m ? { ...m, active: i } : m))}
        />
      )}
      {/* @ 投递 steering 提示（设计稿视图 1）：收件人 working 时，
          投递会在下个工具边界以 steering 注入，不打断当前 turn。 */}
      {(() => {
        if (session?.type !== "team") return null;
        const team = g.teams.find((t) => t.main_session_id === session.id);
        // P1-13：判据必须用**结构化 mentions**，不能字符串匹配 input。
        // 此前写 input.includes(`@agent:${r.agent_id}`) 恒假（死代码）：
        // ① 协议 token 用的是 display_name 而非 agent_id（commandMenu.push）；
        // ② 输入框里是显示形态「🤖 名字」，token 只在发送时才还原。
        const picked = new Set(
          (mentionsRef.current[session.id] ?? [])
            .filter((m) => m.kind === "agent")
            .map((m) => m.id),
        );
        const working = (team?.member_rows ?? []).filter(
          (r) => r.status === "working" && picked.has(r.agent_id),
        );
        if (!working.length) return null;
        return (
          <div className="mb-2 rounded-md border border-line bg-card/60 px-2.5 py-1.5 text-[11px] leading-relaxed text-faint">
            {tc("team.steerHint", { names: working.map((r) => r.display_name).join(t(", ", "、")) })}
          </div>
        );
      })()}
      {session && (modBands?.some((g) => g.tree.length > 0) ?? false) && (
        // Claude Code Mods band 插槽(claude-code-mods-design.md §7.1):
        // composerHint 之上、与 hint/steer 条同级;每 mod 一段。空树零渲染。
        <div className="mb-2">
          <ModBand
            groups={modBands!}
            onPress={(actionId, generation) => onModUiPress(session.id, generation, actionId)}
          />
        </div>
      )}
      {composerHint && (
        // Blocked send, made visible. A silent return here read as a
        // dead send button (the original bug report).
        <div className="mb-2 flex items-center gap-1.5 rounded-lg border border-yellow/40 bg-yellow/10 px-2.5 py-1.5 text-xs text-yellow">
          <AlertCircle className="h-3.5 w-3.5 shrink-0" />
          <span>{composerHint}</span>
        </div>
      )}
      {imagesReading > 0 && <ImagesReadingRow />}
      {btwMode && (
        <div
          data-testid="composer-btw-badge"
          className="mb-1 flex items-center gap-1.5 rounded-md border border-violet/30 bg-violet/10 px-2 py-1 text-[11px] text-violet"
        >
          <MessageCircleQuestion className="h-3.5 w-3.5 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1">{tb("badge")}</span>
          <button
            type="button"
            onClick={exitBtwMode}
            aria-label={tb("exitMode")}
            data-testid="composer-btw-exit"
            className="shrink-0 rounded p-0.5 hover:bg-violet/20"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}
      <ComposerAttachmentRows
        attachments={attachments}
        fileAttachments={fileAttachments}
        selectedImageIndex={armedAttachment === "image" ? attachments.length - 1 : null}
        selectedFileIndex={armedAttachment === "file" ? fileAttachments.length - 1 : null}
        uploadingLabel={session ? tc("composer.uploading") : tc("composer.uploadsOnSend")}
        onRemoveImage={(i) => setAttachments((l) => l.filter((_, j) => j !== i))}
        onRemoveFile={(i) => setFileAttachments((l) => l.filter((_, j) => j !== i))}
      />
      {session?.type === "subagent" && running && (
        // 子任务视图的输入语义（subagent-design.md §6.2）：running 时的输入
        // 走既有 steering 通道（useSteerQueue，同主对话），这里只把语义标出来。
        <div className="mb-1 flex items-center gap-1.5 px-0.5 text-[10px] text-faint">
          <RotateCcw className="h-3 w-3 shrink-0 animate-pulse" aria-hidden />
          <span>{tc("composer.subtaskSteerHint")}</span>
        </div>
      )}
      {readonlyMirror && (
        <div
          role="note"
          data-testid={handedOff ? "composer-handoff-hint" : "composer-readonly-hint"}
          className="mb-1 flex items-start gap-1.5 px-0.5 text-[11px] leading-snug text-amber"
        >
          <AlertCircle className="mt-px h-3 w-3 shrink-0" aria-hidden />
          <span>
            {handedOff
              ? tc("composer.handoffHint", { name: readonlyHolder })
              : tc("composer.readonlyMirrorHint")}
          </span>
        </div>
      )}
      {agentReadonly && (
        <div
          role="note"
          data-testid="composer-agent-readonly-hint"
          className="mb-1 flex items-start gap-1.5 px-0.5 text-[11px] leading-snug text-amber"
        >
          <AlertCircle className="mt-px h-3 w-3 shrink-0" aria-hidden />
          <span>
            {tc(agentReadonly === "SESSION_AGENT_UNBOUND"
              ? "composer.agentUnboundHint"
              : "composer.agentUnavailableHint")}
          </span>
        </div>
      )}
      {homeCreating && (
        <div
          role="status"
          aria-live="polite"
          data-testid="composer-creating"
          className="mb-1 flex items-center gap-1.5 px-0.5 text-[11px] leading-snug text-faint"
        >
          <Loader2 className="h-3 w-3 shrink-0 animate-spin" aria-hidden />
          <span>{tc("composer.creating")}</span>
        </div>
      )}
      {createFailed && (
        <div
          role="alert"
          data-testid="composer-create-failed"
          className="mb-1 flex flex-wrap items-start gap-1.5 px-0.5 text-[11px] leading-snug text-red"
        >
          <AlertCircle className="mt-px h-3 w-3 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1 select-text">{g.sessionError}</span>
          <button
            type="button"
            data-testid="composer-create-retry"
            onClick={send}
            className="shrink-0 rounded-md border border-line px-1.5 py-0.5 text-[11px] text-txt transition-colors hover:bg-card"
          >
            {tc("composer.createRetry")}
          </button>
        </div>
      )}
      {remoteSession && running && (
        // 远端会话的运行中输入（审计 C2 顺带项）：remote turn 无本地
        // superstep 边界，steer 队列不会在工具间隙注入——输入在本轮
        // 结束后作为新消息送达远端节点。把语义标出来，避免「发了没反应」。
        <div className="mb-1 flex items-center gap-1.5 px-0.5 text-[10px] text-faint">
          <Server className="h-3 w-3 shrink-0 animate-pulse" aria-hidden />
          <span>{tc("composer.remoteSteerHint")}</span>
        </div>
      )}
      {session && steerItems.length > 0 && (
        <QueueBar items={steerItems} sessionId={session.id} onDrop={dropSteer} />
      )}
      {(voice.phase !== "idle" || voice.error) && <div className="mx-2 mb-2 rounded-lg border border-line bg-card px-3 py-2 text-sm">
        <div className="flex flex-wrap items-center gap-2">
          <span role="status" className="mr-auto">{voice.error ? tv(`errors.${voice.error}` as "errors.connection") : tv(voice.phase)}</span>
          {voice.phase === "recording" && <button className="text-violet" onClick={voice.stop}>{tv("stop")}</button>}
          {voice.error === "configuration" && <Link className="text-violet" href={VOICE_SETTINGS_PATH}>{tv("title")}</Link>}
          {voice.phase === "failed" && voice.confirmed && <button className="text-violet" onClick={voice.keep}>{tv("keep")}</button>}
          <button className="text-muted" onClick={voice.cancel}>{tv("cancel")}</button>
        </div>
        {(voice.confirmed || voice.preview) && <p className="mt-1 break-words whitespace-pre-wrap">{voice.confirmed}<span className="text-muted">{voice.preview}</span></p>}
      </div>}
      {delegatedQuotes}
      <textarea
        ref={textareaRef}
        value={input}
        onBlur={() => { backspaceAt.current = null; suppressRepeat.current = false; setArmedAttachment(null); }}
        onPointerDown={() => { backspaceAt.current = null; setArmedAttachment(null); }}
        onCompositionStart={() => { backspaceAt.current = null; composingRef.current = true; }}
        onCompositionEnd={(e) => {
          composingRef.current = false;
          updateDraft(e.currentTarget.value);
        }}
        onChange={(e) => {
          if (composingRef.current || (e.nativeEvent as InputEvent).isComposing) {
            setInput(e.currentTarget.value);
            return;
          }
          updateDraft(e.currentTarget.value);
        }}
        onPaste={(e) => {
          if (e.clipboardData?.files?.length) {
            // 远端会话：文件不入列（同 onDrop），且不 preventDefault——
            // 剪贴板里的文本部分照常贴入，纯文本输入路径不受影响。
            if (remoteSession) return;
            e.preventDefault();
            void addFiles(e.clipboardData.files);
          }
        }}
        onKeyDown={(e) => {
          // Guard IME composition: without this, pressing Enter to commit a
          // CJK candidate (e.g. Chinese) fires send() mid-composition and
          // posts partial/garbled text. isComposing + keyCode 229 cover it.
          const composing = composingRef.current || e.nativeEvent.isComposing || e.keyCode === 229;
          const firstPress = backspaceAt.current;
          backspaceAt.current = null;
          if (!e.repeat) suppressRepeat.current = false;
          if (e.key === "Backspace" && !composing) {
            // Holding the second press must not delete the restored draft.
            if (e.repeat && suppressRepeat.current) {
              e.preventDefault();
              return;
            }
            // 空输入退格 = 两段式删附件（2026-12-30 用户定稿：按两下删一个，
            // 第一下附件要有被选中的状态——色块垫在背后）。第一下只选中最后
            // 一个附件（文件行在图片行下方、离光标更近，先选最后一个文件，
            // 再选最后一张图片），第二下才真正删除它并清掉选中态；然后下一
            // 个附件重复同样两段。按住连发不算第二次（e.repeat 只清浏览器
            // 默认行为），必须抬起再按才会删。有文字时绝不抢——Backspace
            // 照常退格文本；带修饰键也不抢。比 steer 召回优先：可见附件更
            // 靠近输入框，附件清空后再按两下才召回排队 steer。
            if (
              !input && !e.currentTarget.value &&
              (fileAttachments.length > 0 || attachments.length > 0) &&
              !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey
            ) {
              e.preventDefault();
              if (e.repeat) return;
              const target: "image" | "file" = fileAttachments.length > 0 ? "file" : "image";
              if (armedAttachment === target) {
                if (target === "file") {
                  setFileAttachments((l) => l.slice(0, -1));
                } else {
                  setAttachments((l) => l.slice(0, -1));
                }
                setArmedAttachment(null);
              } else {
                setArmedAttachment(target);
              }
              return;
            }
            if (!input && !e.currentTarget.value && session && steerItems.length &&
                !hardLocked && !btwMode && !menu && !e.repeat &&
                !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey) {
              e.preventDefault();
              const now = performance.now();
              if (firstPress !== null && now - firstPress <= 500) {
                suppressRepeat.current = true;
                recallSteers(session.id);
              } else {
                backspaceAt.current = now;
              }
              return;
            }
          }
          // Mention 原子删除（2026-11-10 用户定稿）：光标左侧紧贴一个完整
          // mention（显示形态 emoji+名 或裸 token）时，一次 Backspace 整块
          // 删掉，替代逐字符退格——与气泡 chip 的整块观感一致。
          if (e.key === "Backspace" && !composing) {
            const el = textareaRef.current;
            const caret = el?.selectionStart ?? input.length;
            const selLen = el ? Math.abs((el.selectionEnd ?? 0) - (el.selectionStart ?? 0)) : 0;
            if (el && selLen === 0) {
              const start = mentionAtomicDeleteStart(input, caret);
              if (start !== null) {
                e.preventDefault();
                const next = input.slice(0, start) + input.slice(caret);
                setInput(next);
                requestAnimationFrame(() => {
                  el.focus();
                  el.setSelectionRange(start, start);
                });
                return;
              }
            }
          }
          // While the autocomplete menu is open, navigate/confirm it
          // instead of sending. (IME guard first — same as send.)
          if (menu && !composing) {
            // P1-12：键盘必须与鼠标同样尊重 disabled（@ 投递的 blocked 成员）。
            // 此前 ↑↓/Enter/Tab 都不检查，且 active 初始 0 —— blocked 排首位时
            // 一击即中，绕过禁选把消息投给卡住的成员。
            const step = (dir: 1 | -1) => {
              setMenu((m) =>
                m ? { ...m, active: nextEnabledIndex(m.items, m.active, dir) } : m,
              );
            };
            if (e.key === "ArrowDown") {
              e.preventDefault();
              step(1);
              return;
            }
            if (e.key === "ArrowUp") {
              e.preventDefault();
              step(-1);
              return;
            }
            if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
              e.preventDefault();
              const it = menu.items[menu.active];
              if (it && !it.disabled) pickItem(it);
              return;
            }
            if (e.key === "Escape") {
              e.preventDefault();
              setMenu(null);
              return;
            }
          }
          // Esc while a turn runs = stop it (same as the ⏹ button);
          // only when the composer is focused and nothing is parked —
          // a parked prompt's own card (Deny / 跳过) is the deliberate
          // exit, a stray Escape must not cancel the whole turn.
          // ↑ on an EMPTY composer takes the queued steer entries back for editing —
          // one per line, in order (Claude Code's "take back what you
          // queued"). Guarded on empty input so it never steals the caret
          // when there is text to navigate.
          if (e.key === "ArrowUp" && !composing && !input && session && steerItems.length > 0) {
            e.preventDefault();
            recallSteers(session.id);
            return;
          }
          // ↑/↓ input history recall (shell-style): only when the caret
          // sits on the first (↑) / last (↓) line — multi-line editing
          // keeps native caret moves. Priority: IME > command menu >
          // steer recall (above) > this. Nothing to navigate → fall
          // through to native behavior (no preventDefault).
          if (!composing && session && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
            const el = textareaRef.current;
            const caret = el?.selectionStart ?? input.length;
            const base = historyFor(session.id);
            const r =
              e.key === "ArrowUp"
                ? caretOnFirstLine(input, caret)
                  ? navUp(base, input)
                  : null
                : caretOnLastLine(input, caret)
                  ? navDown(base, input)
                  : null;
            if (r) {
              e.preventDefault();
              inputHistoryRef.current[session.id] = r.state;
              setInput(r.text);
              setMenu(null); // 程序化回填后菜单必须关(与 pickItem 一致)
              requestAnimationFrame(() => {
                const el2 = textareaRef.current;
                if (el2) {
                  el2.focus();
                  el2.setSelectionRange(r.text.length, r.text.length);
                }
              });
              return;
            }
          }
          if (e.key === "Escape" && !composing && btwMode) {
            // 侧问模式下的 Esc 只退出侧问模式——绝不能顺势停掉主回合。
            e.preventDefault();
            exitBtwMode();
            return;
          }
          if (e.key === "Escape" && !composing && running && !parked) {
            e.preventDefault();
            stopTurn();
            return;
          }
          if (e.key === "Enter" && !e.shiftKey && !composing) {
            e.preventDefault();
            if (hardLocked) return; // 硬锁：Enter 零请求（不是依赖 sendDraft 的兜底）
            sendDraft();
          }
        }}
        rows={appMode ? Math.min(5, input.split("\n", 5).length) : 2}
        readOnly={hardLocked}
        aria-disabled={hardLocked || undefined}
        data-testid={hardLocked ? "composer-input-locked" : undefined}
        data-lock-reason={hardLocked ? inputLockedReason : undefined}
        placeholder={
          btwMode
            ? tb("placeholder")
            : compacting
              ? tc("composer.compactingPlaceholder")
              : appMode ? tc("mcpApp.askPage") : tc("composer.placeholder")
        }
        data-btw-mode={btwMode ? "1" : undefined}
        style={
          composerH != null
            ? { height: composerH - 56, minHeight: 44, overflowY: "auto" }
            : appMode ? undefined : { maxHeight: 240 }
        }
        className="w-full resize-none bg-transparent px-1.5 py-1 text-sm text-txt outline-none placeholder:text-faint"
      />
      <div
        onKeyDown={(e) => {
          // 侧问模式的 Esc 兜底：焦点可能还停在切换按钮 / 徽标上（textarea 的
          // onKeyDown 收不到）。只退出侧问模式，绝不冒泡成「停止主回合」。
          if (e.key === "Escape" && btwMode && !e.defaultPrevented) {
            e.preventDefault();
            e.stopPropagation();
            exitBtwMode();
          }
        }}
        className="flex flex-wrap items-center justify-between gap-1 px-1 pt-1"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-1 text-faint">
          <input
            ref={fileRef}
            type="file"
            accept="image/*,.xlsx,.xls,.xlsm,.csv,.tsv,.docx,.pptx,.pdf,.json,.xml,.txt,.md"
            multiple
            className="hidden"
            onChange={(e) => {
              void addFiles(e.target.files);
              e.target.value = "";
            }}
          />
          <button
            onClick={() => fileRef.current?.click()}
            disabled={remoteSession || hardLocked}
            data-testid={remoteSession ? "composer-attach-remote" : undefined}
            title={
              remoteSession
                ? tc("composer.remoteAttachTitle")
                : tc("composer.addAttachmentsTitle")
            }
            className={`${ACTION_BTN} transition-colors hover:bg-card2 hover:text-muted disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-faint`}
          >
            <Paperclip className="h-4 w-4" />
          </button>
          {narrow ? null : slashButton}
          {session && onRecap && session.type !== "delegation" && session.type !== "channel" && (
            <button
              type="button"
              onClick={onRecap}
              disabled={remoteSession || hardLocked || recapBusy}
              title={tc("recap.entryTitle")}
              aria-label={tc("recap.entryAria")}
              data-testid="recap-entry"
              className={`${ACTION_BTN} transition-colors hover:bg-card2 hover:text-muted disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-faint`}
            >
              <BookOpen className={recapBusy ? "h-4 w-4 animate-pulse" : "h-4 w-4"} />
            </button>
          )}
          {!isHome && (
            <ConnStatusChip
              wsStatus={wsStatus}
              onReconnect={onReconnect}
            />
          )}
          {narrow && (
            <ComposerOverflow label={tc("composer.moreAria")} hint={tc("composer.moreHint")}>
              <OverflowRow label={tc("composer.slashAria")}>{slashButton}</OverflowRow>
              {policyEntry && <OverflowRow label={ctp("title")}>{policyEntry}</OverflowRow>}
            </ComposerOverflow>
          )}
        </div>
        <div className="ml-auto flex min-w-0 max-w-full flex-nowrap items-center justify-end gap-1.5">
        {/* 首页挂载 chip(home-mount-picker-design.md §2.1)：操作的是「首条
            消息将生效」的 pending 列表；会话内由 TopBar 的 live chip 负责。 */}
        {!session && (
          <ContextFoldersChip
            ids={pendingMounts.ids}
            primary={pendingMounts.primary}
            onChange={(ids, primary) => setPendingMounts({ ids, primary })}
          />
        )}
        {running && goalActive && session?.type !== "delegation" && (
          <button
            onClick={() => void g.setGoalStatus(session!.id, "paused")}
            title={tc("goal.pauseTitle")}
            aria-label={tc("goal.pauseAria")}
            className={`${ACTION_BTN} border border-line2 text-muted hover:text-txt`}
          >
            <Square className="h-3.5 w-3.5" />
          </button>
        )}
        {session && !narrow && policyEntry}
        {/* model chip: per-session provider/model switch (home: pick for
            the session that first send will create). Enabled while a
            turn runs — the switch is in-place server-side and takes
            effect at the next LLM call (model-assignment-design.md
            §3.2). */}
        <ModelChipMenu
          session={session}
          label={modelChipLabel}
          persistent={model.persistent}
          remoteTarget={model.remoteTarget}
          homeModelSource={homeModelSource}
          targetAgent={targetAgent}
          homeEffective={homeEffective}
          enabledProviders={enabledProviders}
          thinkingEffort={thinkingEffort}
          saving={modelSaving}
          open={modelOpen}
          onToggle={() => setModelOpen((v) => !v)}
          onClose={() => setModelOpen(false)}
          onPick={(pid, m) => void pickModel(pid, m)}
          onPickModelEffort={(pid, m, e) => void pickModelAndThinking(pid, m, e)}
        />
        {showThinking && thinkingButton}
        {serviceTiers.length > 0 && serviceTierButton}
        <button type="button" aria-label={tv("start")} title={tv("start")}
          disabled={voiceBusy || hardLocked} onClick={() => { if (voice.phase === "failed") voice.cancel(); void voice.start(); }}
          className={`${ACTION_BTN} text-muted hover:bg-card hover:text-violet disabled:opacity-50`}>
          <Mic className="h-4 w-4" />
        </button>
        {btwShown && !(compacting && running) && (
          <button
            type="button"
            disabled={!btwAvailable}
            onClick={() => {
              if (!btwAvailable) return;
              const next = !btwMode;
              setBtwMode(next);
              if (next) {
                // 焦点回到输入框：Esc（退出侧问模式）与 Enter（发送）都挂在
                // textarea 上，留在按钮上会让两个键都没反应。
                requestAnimationFrame(() => textareaRef.current?.focus());
              }
            }}
            aria-pressed={!!btwMode}
            aria-label={tb("toggleAria")}
            title={btwDisabledReason || tb("toggleTitle")}
            data-testid="composer-btw-toggle"
            data-btw-disabled-reason={btwDisabledReason || undefined}
            className={
              ACTION_BTN + " border transition-colors disabled:cursor-not-allowed disabled:opacity-40 " +
              (btwMode
                ? "border-violet bg-violet text-white"
                : "border-line2 text-muted hover:text-txt disabled:hover:text-muted")
            }
          >
            <MessageCircleQuestion className="h-4 w-4" />
          </button>
        )}
        {btwMode && (
          <button
            type="button"
            onClick={sendDraft}
            aria-label={tb("sendAria")}
            title={btwActive ? tb("activeTitle") : tb("sendAria")}
            data-testid="composer-btw-send"
            disabled={voiceBusy || btwActive || !input.trim()}
            className={`${ACTION_BTN} bg-violet text-white transition-opacity hover:opacity-90 disabled:opacity-40`}
          >
            <ArrowUp className="h-4 w-4" />
          </button>
        )}
        {/* Keep Stop at the right edge. During automatic compaction the
            queue action takes the otherwise unavailable side-question slot. */}
        {compacting && !btwMode && (
          <button
            type="button"
            aria-label={tc("composer.queueAria")}
            title={hardLocked ? inputLockedReason : lockedMirror ? tc("composer.readonlyMirrorHint") : tc("composer.queueAria")}
            disabled={hardLocked || lockedMirror || draftBlocked}
            onClick={sendDraft}
            className={`${ACTION_BTN} bg-violet text-white transition-opacity hover:opacity-90 disabled:opacity-40`}
          >
            <ArrowUp className="h-4 w-4" />
          </button>
        )}
        {running && session && !parked ? (
          <button
            onClick={stopTurn}
            title={tc("composer.stopTitle")}
            aria-label={tc("composer.stopAria")}
            className={`${ACTION_BTN} bg-red text-white transition-opacity hover:opacity-90`}
          >
            <Square className="h-3.5 w-3.5" fill="currentColor" />
          </button>
        ) : (
        // 侧问模式开着时发送键是侧问发送键（composer-btw-send），普通发送让位，
        // 避免空闲时出现两个箭头按钮。
        !btwMode && !compacting && (
        <button
          onClick={sendDraft}
          aria-label={tc("composer.sendAria")}
          data-testid={hardLocked ? "composer-send-locked" : lockedMirror ? "composer-send-readonly" : undefined}
          title={hardLocked ? inputLockedReason : lockedMirror ? tc("composer.readonlyMirrorHint") : undefined}
          disabled={
            hardLocked ||
            lockedMirror ||
            running || draftBlocked
          }
          className={`${ACTION_BTN} bg-violet text-white transition-opacity hover:opacity-90 disabled:opacity-40`}
        >
          <ArrowUp className="h-4 w-4" />
        </button>
        )
        )}
        </div>
      </div>
    </div>
  );
}
