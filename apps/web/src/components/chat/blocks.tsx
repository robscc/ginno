"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { RotateCw, Link2, FileText, Workflow, Server } from "lucide-react";
import { FileTypeIcon } from "./blocks/FileTypeIcon";
import { useTranslations } from "next-intl";
import { Markdown } from "./Markdown";
import { MarkdownImageScope } from "./MarkdownImage";
import { cn } from "@/lib/utils";
import type { MarkdownFileTarget } from "@/lib/codePaths";
import { fmtTokens } from "@/lib/format";
import { turnDuration, turnMetaStats } from "@/components/chat/turnMetaStats";
import { AskUserCard } from "./AskUserCard";
import { useGinno } from "@/lib/store";
import { registerFileForPreview } from "@/lib/fileRefOpen";
import { useMcpToolsWithUi } from "./mcpApps/useMcpToolsWithUi";
import { openLinkExternal } from "@/lib/api/knowledge";
import { delegatedHref, openDelegatedLink, splitDelegatedQuotes } from "@/lib/delegatedReferences";
import { pushNotice } from "@/lib/notice";
import { useChatT } from "./blocks/i18n";
import { McpAppCard } from "./McpAppCard";
import { splitPageReference } from "./mcpApps/pageReference";
import { PageReferenceChip } from "./mcpApps/PageReferenceChip";
import type { Block, SteerBandFile, SteerBandImage } from "./blocks/types";
import { MentionText } from "./MentionText";
import { WorkerQuestionCard } from "./blocks/WorkerQuestionCard";
import { parseWorkerQuestions } from "./blocks/workerQuestion";
import {
  SubagentSpawnCard,
  SubagentResultCard,
  SubagentBriefCard,
  PlanUpdateCard,
  WorkerResultCard,
  WorkerAssignCard,
} from "./blocks/subagentCards";
import {
  parseSources,
  stripSources,
  webRefMap,
  resolveSourceRefs,
  maskPartialSources,
  SourcesBlock,
} from "./blocks/sources";
import { FileChips, SkillChips } from "./blocks/chips";
import { WidgetBlock, WorkflowBlock } from "./blocks/widgets";
import { CodeModeBlock } from "./blocks/CodeModeBlock";
import { ToolBlock, ThinkingBlock } from "./blocks/toolBlocks";
import { ReasoningSummary } from "./blocks/ReasoningSummary";
import { ProcessFold } from "./blocks/ProcessFold";
import { attentionAfter } from "./blocks/processGroups";
import { reportAttention, type ReportAttention } from "./blocks/reportFold";
import { useReportAttention } from "./blocks/reportAttention";
import { cleanAgentText, splitInlineWidgets } from "./blocks/inlineWidgets";
import { processGroups } from "./blocks/processGroups";
import { LlmCallLine } from "./blocks/llmCallLine";
import { TaskEventBand } from "./TaskCard";
import { chatImageSource, ImageGallery, Lightbox } from "./blocks/media";
import type { ChatImageSource } from "@/lib/desktopImageSave";
import { ContextBlocks } from "./blocks/sources";
import { fmtClock } from "@/lib/devswap/stats";

// ---- 原有导出整体保留：各内聚主题拆到 blocks/ 子模块，这里统一 re-export，
// 保证所有现有 import 路径（@/components/chat/blocks）不变。 ----
export { useEventI18nText } from "./blocks/i18n";
export {
  SUBAGENT_BUCKET_ORDER,
  SUBAGENT_STATUS_META,
  subagentSessionBucket,
  subagentSessionLive,
  subagentStatusBucket,
  subagentStatusMeta,
  useStatusLabel,
} from "./blocks/types";
export { DuckStatusIcon } from "./blocks/duckStatus";
export type {
  SourceItem,
  Block,
  SubagentCardBlock,
  SteerBandImage,
  SteerBandFile,
  QuestionBlock,
  QuestionSub,
} from "./blocks/types";
export {
  parseSubagentResults,
  parseSubagentResult,
  parseSubagentBrief,
  foldSubagentResultBlocks,
  parseWorkerResults,
  parseWorkerAssign,
} from "./blocks/subagentParse";
export { foldTaskEventBlocks } from "./blocks/taskEventParse";
export {
  SubagentKindBadges,
  SubagentSpawnCard,
  SubagentResultCard,
  SubagentBlocks,
  SubagentBriefCard,
  WorkerResultCard,
  WorkerAssignCard,
} from "./blocks/subagentCards";
export {
  parseSources,
  stripSources,
  webRefMap,
  resolveSourceRefs,
  maskPartialSources,
  ContextBlocks,
  normWikiRef,
  matchWikiPages,
  SourcesBlock,
} from "./blocks/sources";
export { FileChips, SkillChips } from "./blocks/chips";
export { WidgetBlock, WorkflowBlock } from "./blocks/widgets";
export { ToolBlock, ThinkingBlock } from "./blocks/toolBlocks";
export { imageUrl, ImageGallery } from "./blocks/media";

/** 附件型 ref（file/doc）：点击时把 ref_id 登记进文件注册表（老会话的历史
 *  ref 从未注册过；live 转向在 ref.emit 时已注册，这里幂等命中）再走和
 *  FileChips 一致的预览。link 型 ref 直接交系统浏览器；无 ref_id 的维持纯展示。
 *
 *  远端会话（remote-session）降级（2026-11-18）：远端 turn 转发回来的
 *  file/doc ref 的 ref_id 是**对端机器上的路径**，本机 ensure-registered
 *  必然 "File not found"，旧版 `r.ok && r.file` 不成立就静默返回——点击装死。
 *  现在远端 chip 明确标注（Server 图标 + tooltip）并点击弹远端路径提示；
 *  「远端」判定双保险：转发帧带的 remote 标记（live）+ 会话自身挂
 *  remote_peer（历史投影的 ref 块没有 remote 标记，靠会话归属兜底——
 *  远端会话本地工具不注入，file/doc 引用必来自对端）。 */
function RefChip({
  refKind: kind,
  name,
  refId,
  remote,
  peer,
}: {
  refKind: string;
  name: string;
  refId?: string;
  remote?: boolean;
  peer?: string;
}) {
  const g = useGinno();
  const { tc } = useChatT();
  const isUrl = /^https?:\/\//i.test(refId ?? "");
  // Older messages can label a web URL as a document or file. Resolve it before path handling.
  const refKind = isUrl && (kind === "doc" || kind === "file") ? "link" : kind;
  const sess = g.sessions.find((s) => s.id === g.activeSessionId);
  const isRemote = remote || !!sess?.remote_peer;
  const peerName = peer || sess?.remote_peer_name || sess?.remote_peer || "";
  const openable =
    !!refId && (refKind === "link" ? isUrl : refKind === "file" || refKind === "doc");
  const onOpen = async () => {
    if (!refId) return;
    if (refKind === "link") {
      // Match Markdown links: the desktop opener needs explicit intent for loopback previews.
      const localPreview = /^https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\]):\d+(?:[/?#]|$)/i.test(refId);
      openLinkExternal(refId, localPreview);
      return;
    }
    if (isRemote) {
      pushNotice("info", tc("refChip.remoteNotice", { name, path: refId, peer: peerName }), {
        dedupeKey: `remote-ref:${refId}`,
        inbox: false,
      });
      return;
    }
    const sid = g.activeSessionId;
    const reportFailure = (reason: "fileMissing" | "sessionUnavailable" | "connectionFailed" | "openFailed") => {
      pushNotice("error", tc(`refChip.${reason}`, { name, path: refId }), {
        dedupeKey: `file-ref-open:${sid}:${refId}`,
        inbox: false,
      });
    };
    if (!sid) {
      reportFailure("sessionUnavailable");
      return;
    }
    const opened = await registerFileForPreview(sid, refId, name);
    if (opened.ok) g.openPreview(opened.file);
    else reportFailure(opened.reason);
  };
  return (
    <button
      type="button"
      disabled={!openable}
      onClick={() => void onOpen()}
      title={
        openable
          ? isRemote && refKind !== "link"
            ? tc("refChip.remoteTitle", { peer: peerName, path: refId })
            : `${tc("refChip.clickOpen")}\n${refId}`
          : undefined
      }
      data-testid={isRemote ? "remote-ref-chip" : undefined}
      className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs ${
        isRemote && refKind !== "link"
          ? "border-violet/40 bg-violet/5 text-violet"
          : "border-line bg-card text-muted"
      } ${openable ? "cursor-pointer hover:border-violet/50 hover:text-txt" : "cursor-default"}`}
    >
      {refKind === "workflow" ? (
        <Workflow className="h-3.5 w-3.5 text-violet" />
      ) : refKind === "link" ? (
        <Link2 className="h-3.5 w-3.5 text-violet" />
      ) : (
        <FileTypeIcon name={name} className="h-3.5 w-3.5 shrink-0" />
      )}
      {refKind === "workflow" ? tc("refChip.workflowPrefix") : ""}
      {name}
      {isRemote && refKind !== "link" && (
        <span className="inline-flex items-center gap-0.5 border-l border-violet/30 pl-1.5 text-[10px] text-violet/80">
          <Server className="h-3 w-3" />
          {tc("refChip.remoteBadge")}
        </span>
      )}
    </button>
  );
}

/** turn 级耗时+token 小字（turn 右下角）。live 版带 t0Ms → 每秒自跳；
 * 定格版（message.end 权威值 / history 投影）只有 elapsedS。 */
export function TurnMetaLine({ block }: { block: Extract<Block, { kind: "turn_meta" }> }) {
  const tm = useTranslations("chat.turnMeta");
  const [, tick] = React.useState(0);
  const live = typeof block.t0Ms === "number";
  React.useEffect(() => {
    if (!live) return;
    const h = setInterval(() => tick((n: number) => n + 1), 1000);
    return () => clearInterval(h);
  }, [live]);
  const elapsed = live
    ? Math.max(0, Math.round((Date.now() - (block.t0Ms ?? Date.now())) / 1000))
    : block.elapsedS;
  const s = turnMetaStats(block);
  const hasTok = typeof block.inputTokens === "number" || typeof block.outputTokens === "number";
  const [open, setOpen] = React.useState(false);
  const inputLabel = tm(s.fresh === undefined ? "detailTotalIn" : "detailFreshIn");
  const input = s.fresh ?? s.totalInput;
  const duration = typeof elapsed === "number" ? turnDuration(elapsed) : undefined;
  const calls = s.calls === undefined ? undefined : tm("detailCalls", { n: s.calls });
  const details = [
    duration && `${tm("detailElapsed")} ${duration}`,
    calls,
    hasTok && `${tm("detailTotalIn")} ${s.totalInput.toLocaleString()}`,
    s.cacheRead !== undefined && `${tm("detailRead")} ${s.cacheRead.toLocaleString()}`,
    s.cachePct !== undefined && tm("detailCacheHit", { p: s.cachePct }),
    s.fresh !== undefined && `${inputLabel} ${input.toLocaleString()}`,
    !!block.cacheCreationTokens && `${tm("detailWrite")} ${block.cacheCreationTokens.toLocaleString()}`,
    typeof block.outputTokens === "number" && `${tm("detailOut")} ${block.outputTokens.toLocaleString()}`,
    !!block.reasoningTokens && `${tm("detailThink")} ${block.reasoningTokens.toLocaleString()}`,
    !s.legacyOnly && `${tm("detailContext")} ${s.context.toLocaleString()}`,
    typeof block.outputTokens === "number" && !!elapsed && `${(block.outputTokens / Math.max(1, elapsed)).toFixed(1)} tok/s`,
  ].filter((v): v is string => typeof v === "string");
  const chip = "rounded-md bg-card2/60 px-1.5 py-px transition-colors hover:bg-card2";
  return (
    <div className="pt-0.5 font-mono text-[11px] leading-4" data-testid="turn-stats">
      <button type="button" className="ml-auto flex flex-nowrap justify-end gap-1 overflow-hidden" aria-expanded={open}
        aria-label={details.join(" · ")} title={open ? undefined : details.join(" · ")}
        onClick={() => setOpen(value => !value)}>
        {duration && <span className={`${chip} text-muted/90`}>{duration}</span>}
        {block.completion && (
          <span
            data-testid="turn-completion"
            className={`${chip} ${
              block.completion.status === "done"
                ? "text-emerald-600 dark:text-emerald-400"
                : block.completion.status === "failed"
                  ? "text-red-600 dark:text-red-400"
                  : "text-amber-600 dark:text-amber-400"
            }`}
            title={[block.completion.summary, ...(block.completion.conflicts ?? [])].filter(Boolean).join(" · ")}
          >
            {tm(block.completion.status === "done" ? "completionDone" : block.completion.status === "failed" ? "completionFailed" : "completionUnknown")}
          </span>
        )}
        {typeof block.inputTokens === "number" && (
          <span className={`${chip} text-sky-600 dark:text-sky-400`}>
            {s.fresh === undefined ? `${inputLabel} ` : "↑"}{fmtTokens(input)}
          </span>
        )}
        {typeof block.outputTokens === "number" && (
          <span className={`${chip} text-emerald-600 dark:text-emerald-400`}>↓{fmtTokens(block.outputTokens)}</span>
        )}
        {s.calls !== undefined && <span className={`${chip} text-muted`}>⚡{tm("shortCalls", { n: s.calls })}</span>}
      </button>
      {open && (
        <div className="mt-1 ml-auto grid w-fit max-w-full grid-cols-1 gap-x-4 gap-y-1 rounded-md border border-line bg-card2/40 px-3 py-2 text-muted sm:grid-cols-2">
          {details.map(text => <span key={text}>{text}</span>)}
        </div>
      )}
    </div>
  );
}

/** Successful swap receipt in the initiating session. */
export function DevSwapResultLine({ block }: { block: Extract<Block, { kind: "devswap_result" }> }) {
  const t = useTranslations("devswap.result");
  const elapsed = typeof block.elapsedS === "number" ? fmtClock(block.elapsedS) : "";
  const fp = block.runId.startsWith("ginno-runtime.")
    ? (block.runId.split(".")[1] ?? block.runId)
    : block.runId;
  return (
    <div className="mt-1 flex select-none justify-end gap-1.5 font-mono text-[11px] leading-4 text-emerald-600 dark:text-emerald-400"
      data-testid="devswap-result">
      <span aria-hidden>✔</span>
      <span>{t("ok", { fp, elapsed })}</span>
    </div>
  );
}

/** Blocks rendered INSIDE the assistant card (everything except refs).
 * onAnswerQuestion/questionLive thread ChatStream's ask_user resume channel
 * down to a pending question card; without them the card renders read-only. */
type InnerBlocksProps = {
  /** Already rendered before the assistant header. Keep original block indexes. */
  leadingReceipts?: number;
  blocks: Block[];
  streaming?: boolean;
  imageSessionId?: string | null;
  onFileLink?: (target: MarkdownFileTarget) => void;
  fileLinkMode?: "code" | "preview";
  offline?: boolean;
  parked?: boolean;
  /** 本 turn 是否为列表最新（决定历史编辑 diff 的默认收起，2026-11-21） */
  isLatestTurn?: boolean;
  onAnswerQuestion?: (id: string, answer: string, optionIndex: number | null, skip: boolean) => void;
  questionLive?: boolean;
  foldProcess?: boolean;
  onInspectProcess?: () => void;
};

// Store updates only affect grouping when a child session can change its status.
// Keep the same content component mounted if reports arrive mid-stream.
export function InnerBlocks(props: InnerBlocksProps) {
  const resolve = useReportAttention();
  const needsStatus = useMemo(() => props.foldProcess && props.blocks.some(b => b.kind === "subagent_result"),
    [props.foldProcess, props.blocks]);
  return <BlockContent {...props} attention={needsStatus ? resolve : reportAttention} />;
}

const BlockContent = React.memo(function BlockContent({
  attention,
  blocks,
  streaming,
  imageSessionId,
  onFileLink,
  fileLinkMode = "code",
  offline = false,
  parked = false,
  isLatestTurn,
  onAnswerQuestion,
  questionLive,
  leadingReceipts = 0,
  foldProcess = false,
  onInspectProcess,
}: InnerBlocksProps & { attention: ReportAttention }) {
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; }, []);
  const [inlineImages, setInlineImages] = useState<ReadonlyMap<string, number>>(() => new Map());
  const trackLoaded = useCallback((fileId: string) => {
    setInlineImages(previous => new Map(previous).set(fileId, (previous.get(fileId) ?? 0) + 1));
    return () => setInlineImages(previous => {
      const next = new Map(previous);
      const count = (previous.get(fileId) ?? 0) - 1;
      if (count > 0) next.set(fileId, count);
      else next.delete(fileId);
      return next;
    });
  }, []);
  const imageScope = useMemo(() => imageSessionId ? {
    sessionId: imageSessionId, streaming: !!streaming, trackLoaded,
  } : null, [imageSessionId, streaming, trackLoaded]);
  const result: React.ReactNode[] = [];
  const galleryCounts = new Map<string, number>();
  let i = leadingReceipts;
  let key = 0;
  const mcpUiMap = useMcpToolsWithUi();
  // 回报折叠（方案 A）：并入本消息尾部的子代理结果/清单更新按「是否需要用户
  // 处理」划界——失败、停止、等待回答的不进折叠组，张数记到组标题上。
  // Resolve `web|sN` citation ids against this bubble's web_search results.
  const refMap = webRefMap(blocks);
  // turn_meta（耗时+token 小字）是「卡片角落 chrome」而非内容：live 期插入
  // 位置不定（ensureLive 建%、turn.start 补插在首、usage 追加在尾、history
  // 投影在尾），若按数组位置内联渲染会漂到内容上方/中间——统一提取到所有
  // 内容之后渲染，「turn 右下角」语义恒成立。
  const tmBlock = blocks.find(
    (b): b is Extract<Block, { kind: "turn_meta" }> => b.kind === "turn_meta",
  );
  // devswap_result 同为角落 chrome：循环里不占位，统一提到内容之后渲染。
  const dsResult = blocks.find(
    (b): b is Extract<Block, { kind: "devswap_result" }> => b.kind === "devswap_result",
  );
  // 流式光标/尾部判定的「最后一个内容块」：turn_meta 不占位（它在数组尾时，
  // 不能让真正的末尾 text 块失去光标与 partial-citation 掩码）。
  let contentEnd = blocks.length - 1;
  while (contentEnd >= 0 && blocks[contentEnd].kind === "turn_meta") contentEnd--;
  // Group indexes refer to the original message (including invisible metadata).
  // The detail renderer must not mutate the outer loop's cursor or key counter.
  function record(index: number, node: React.ReactNode) {
    const b = blocks[index];
    const rowKey = b.kind === "tool" && b.codeMode ? b.codeMode.runId : "id" in b && b.id ? b.id : index;
    return <div key={`record-${rowKey}`} data-block-idx={index}>{node}</div>;
  }
  function renderStep(index: number, folded: boolean) {
    const b = blocks[index];
    switch (b.kind) {
      case "tool":
        return record(index, b.executionMode === "code_mode"
          ? <CodeModeBlock key={`${imageSessionId ?? ""}/${b.codeMode?.runId ?? b.id}`} block={b} sessionId={imageSessionId} />
          : <ToolBlock snapshot={b.snapshot} evidence={b.evidence} name={b.name} sessionId={imageSessionId ?? undefined} callId={b.id} backgroundTaskId={b.backgroundTaskId} failed={b.failed} content={b.content} pending={b.pending} argsPreview={b.argsPreview} argsStream={b.argsStream} diff={b.diff} detail={b.detail} isLatestTurn={isLatestTurn} />);
      case "reasoning_summary":
        return record(index, <ReasoningSummary block={b} live={!!streaming} offline={offline} />);
      case "thinking":
        return record(index, <ThinkingBlock text={b.text} live={!!streaming && index === contentEnd} />);
      case "subagent_result":
        return <SubagentResultCard key={`sa-result-${b.sessionId}-${index}`} block={b} onFileLink={onFileLink} fileLinkMode={fileLinkMode} blockIndex={index} />;
      case "plan_update":
        return <PlanUpdateCard key={`plan-upd-${b.planId}-${index}`} block={b} row={folded} blockIndex={index} />;
    }
  }
  const grouped = new Set<number>();
  const starts = new Map<number, React.ReactNode>();
  if (foldProcess) {
    for (const indexes of processGroups(blocks, new Set(Object.keys(mcpUiMap)), attention)) {
      const first = blocks[indexes[0]];
      const key = first.kind === "tool" && first.id ? `tool-${first.id}`
        : first.kind === "reasoning_summary" && first.requestId ? `request-${first.requestId}` : `index-${indexes[0]}`;
      for (const index of indexes) grouped.add(index);
      starts.set(indexes[0], (
        <ProcessFold key={`process-${key}`} blocks={indexes.map(index => blocks[index])}
          indexes={indexes} streaming={!!streaming} tail={indexes.at(-1) === contentEnd}
          offline={offline} parked={parked} onInspect={onInspectProcess}
          attention={attentionAfter(blocks, indexes.at(-1)! + 1, attention)}>
          {() => indexes.map(index => renderStep(index, true))}
        </ProcessFold>
      ));
    }
  }
  while (i < blocks.length) {
    const b = blocks[i];
    const group = starts.get(i);
    if (group) result.push(group);
    if (grouped.has(i)) {
      i++;
      continue;
    }
    const out = result;
    const blockIndex = i;
    const appendRecord = (node: React.ReactNode) => out.push(record(blockIndex, node));
    if (b.kind === "turn_meta") {
      i++;
      continue;
    }
    const last = i === contentEnd;
    if (b.kind === "image") {
      // Keep the automatic gallery until any matching inline image decodes.
      const images: ChatImageSource[] = [];
      while (i < blocks.length && blocks[i].kind === "image") {
        const image = blocks[i] as Extract<Block, { kind: "image" }>;
        if (!image.fileId || !inlineImages.has(image.fileId)) images.push(chatImageSource(image));
        i++;
      }
      // History places generated images after the prose. Key a registered
      // gallery by its files and versions so moving it keeps an open menu,
      // but changing the target cannot transfer a save action to a new file.
      if (images.length && images.every(image => image.fileId)) {
        const id = JSON.stringify(images.map(image => [image.fileId, image.url]));
        const occurrence = galleryCounts.get(id) ?? 0;
        galleryCounts.set(id, occurrence + 1);
        out.push(<ImageGallery key={`gallery-${occurrence}-${id}`} images={images} />);
      } else {
        out.push(<ImageGallery key={key++} images={images} />);
      }
      continue;
    }
    if (b.kind === "text") {
      // Citation framework: fold a trailing <ginno_citations> block into a
      // SourcesBlock; while streaming, mask the in-flight (unclosed) block.
      const cited = parseSources(b.text);
      // Strip UNCONDITIONALLY: an empty block (or one whose entries all fail
      // validation) parses to zero items but is still machine metadata — with
      // a conditional strip the raw tags leak into the bubble
      // (2026-08-21: turn b1463216 emitted an empty block).
      let text = stripSources(b.text);
      if (streaming && last && !cited.length) text = maskPartialSources(text);
      const live = !!(streaming && last);
      const parts = splitInlineWidgets(cleanAgentText(text), live);
      const prose = parts.flatMap(part => "text" in part ? [part.text] : []).join(" ");
      const hasWidgets = parts.some(part => "widget" in part);
      out.push(
        <div key={key++} data-block-idx={blockIndex}>
          {parts.map((part, index) => "widget" in part ? (
            <React.Fragment key={index}>
              <WidgetBlock kind={part.widget.kind} data={part.widget.data} />
              {part.widget.summary && !prose.includes(part.widget.summary) && (
                <Markdown text={part.widget.summary} onFileLink={onFileLink} fileLinkMode={fileLinkMode} />
              )}
            </React.Fragment>
          ) : (!hasWidgets || part.text.trim()) && (
            <Markdown key={`${imageSessionId ?? ""}:${index}`} text={part.text} streaming={live && index === parts.length - 1}
              typing={live && index === parts.length - 1 && !parked && !offline && !cited.length
                ? (mounted.current ? "fresh" : "snapshot") : undefined}
              onFileLink={onFileLink} fileLinkMode={fileLinkMode} />
          ))}
          {!streaming && cited.length > 0 && !blocks.some(block => block.kind === "sources")
            && <SourcesBlock sessionId={imageSessionId} items={resolveSourceRefs(cited, refMap)} />}
        </div>,
      );
    } else if (b.kind === "sources") {
      out.push(<SourcesBlock key={key++} sessionId={imageSessionId} items={resolveSourceRefs(b.items, refMap)} />);
    } else if (b.kind === "widget") {
      out.push(
        <WidgetBlock key={b.renderId || `w${key++}`} kind={b.widgetKind} data={b.data} />,
      );
    } else if (b.kind === "workflow") {
      out.push(<WorkflowBlock key={key++} run={b.run} />);
    } else if (b.kind === "tool") {
      if (b.executionMode !== "code_mode") {
        // MCP Apps：工具命中 ui 清单时，普通气泡上方附加交互 app 卡（保守
        // 附加而非替换——无 UI/清单未达/拉取失败都回退现有渲染，见
        // docs/mcp-apps-design.md §2 呈现容器 P0）。
        const mcpUi = mcpUiMap[b.name];
        if (mcpUi && !b.pending && !b.failed) {
          out.push(<McpAppCard key={`mcpapp-${imageSessionId ?? ""}-${b.id ?? key++}`}
            app={mcpUi} sessionId={imageSessionId} callId={b.id} data={b.content} result={b.mcpApp} />);
        }
      }
      out.push(renderStep(i, false));
    } else if (b.kind === "question") {
      appendRecord(<AskUserCard block={b} live={questionLive} onAnswer={onAnswerQuestion} />);
    } else if (b.kind === "reasoning_summary" || b.kind === "thinking") {
      out.push(renderStep(i, false));
    } else if (b.kind === "file") {
      out.push(<FileChips key={key++} files={[b]} blockIndexes={[i]} />);
    } else if (b.kind === "steer") {
      appendRecord(<SteerBand block={b} sessionId={imageSessionId} />);
    } else if (b.kind === "task_event") {
      // Mid-turn results stay at the step that received them.
      appendRecord(<TaskEventBand key={b.taskId} block={b} embedded />);
    } else if (b.kind === "llm_call") {
      // LLM 请求级可观测（T3）：**按用户要求默认不渲染**（2026-11-17）。
      // 用户看到实际效果后反馈「不需要这个」——每次大模型请求一行，长 turn
      // 里刷屏且对日常使用无价值。数据链路完整保留：后端仍发
      // llm.request/llm.response，reducer 仍按 (reqId, attempt) 合并成
      // llm_call block，closePendingBlocks / hasPendingLlmCall 闸门照常
      // 工作（只是不可见）。要恢复显示，把下面这行取消注释即可。
      // out.push(<LlmCallLine key={`llm-${b.reqId}-${b.attempt}`} block={b} />);
      void b;
    } else if (b.kind === "subagent_spawn") {
      out.push(<SubagentSpawnCard key={`sa-spawn-${b.sessionId}-${key++}`} block={b} />);
    } else if (b.kind === "subagent_result" || b.kind === "plan_update") {
      out.push(renderStep(i, false));
    } else if (b.kind === "subagent_brief") {
      out.push(<SubagentBriefCard key={`sa-brief-${key++}`} block={b} />);
    } else if (b.kind === "worker_result") {
      appendRecord(<WorkerResultCard block={b} />);
    } else if (b.kind === "worker_assign") {
      appendRecord(<WorkerAssignCard block={b} embedded />);
    } else if (b.kind === "context") {
      // context 事件（如 microcompact 清理提示）live 时挂在**当前 assistant
      // 消息**上；这里不渲染就会让 hasInner 为真但卡片体为空——一条只有
      // context 的消息于是显示成一张空白卡片（2026-10-26 联同底部空白一起
      // 排查）。历史重放会把它折成 system 行，两条路径现在都看得见。
      out.push(<ContextBlocks key={`ctx-${key++}`} blocks={[b]} blockOffset={i} />);
    } else if (b.kind === "devswap_result") {
      // 角落 chrome：不占流推进位（同 turn_meta），由 DevSwapResultLine 统一渲染。
      i++;
      continue;
    }
    // refs rendered outside
    i++;
  }
  return (
    <MarkdownImageScope.Provider value={imageScope}>
      {result}
      {tmBlock && <TurnMetaLine key="tm" block={tmBlock} />}
      {dsResult && <DevSwapResultLine key="dsr" block={dsResult} />}
    </MarkdownImageScope.Provider>
  );
});

/** User bubble content: attached images as a gallery, text kept verbatim. */
/** 遗言信封卡（2026-11-19）：auto 续跑注入的 [lastwords] 用户消息是机器
 * 信封，不是人话——右对齐普通气泡把它伪装成了用户输入。折成全宽系统卡：
 * 🔄 徽标 + 头行说明 + 「原始请求/最后进展」分节。文本判定宽松（前缀
 * [lastwords]），渲染失败回退原文行，绝不丢内容。 */
export function LastwordsCard({ text }: { text: string }) {
  const t = useTranslations("chat.lastwords");
  const raw = text.replace(/^\s*\[lastwords\]\s*/, "");
  const lines = raw.split("\n");
  const header = lines[0] ?? "";
  const bodyLines = lines.slice(1);
  const isLabel = (ln: string, k: "original" | "progress") =>
    ln.trimStart().startsWith(t(`${k}Prefix`));
  const labelOf = (ln: string) =>
    isLabel(ln, "original") ? t("original") : isLabel(ln, "progress") ? t("progress") : null;
  return (
    <div className="selectable w-full max-w-[85%] rounded-lg border border-violet/25 bg-card px-3.5 py-2.5 text-[13px] leading-relaxed">
      <div className="mb-1.5 flex items-center gap-2 text-[11px] text-muted">
        <span className="flex h-4 w-4 shrink-0 items-center justify-center rounded bg-violet/15 text-[10px]">🔄</span>
        <span className="shrink-0 whitespace-nowrap rounded bg-violet/15 px-1.5 py-px font-semibold text-violet">{t("badge")}</span>
        <span className="min-w-0 flex-1 truncate" title={header}>{header}</span>
      </div>
      {bodyLines.map((ln, i) => {
        const lab = labelOf(ln);
        if (!lab) {
          const trimmed = ln.trim();
          if (!trimmed) return <div key={i} className="h-1" />;
          return (
            <div key={i} className="whitespace-pre-wrap break-words text-muted">
              {trimmed.replace(/^(原始请求|最后进展)：\s*/, "")}
            </div>
          );
        }
        return (
          <div key={i} className="mt-1 flex items-baseline gap-2">
            <span className="shrink-0 rounded bg-card2 px-1.5 py-px text-[10px] font-medium text-faint">{lab}</span>
            <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-txt">
              {ln.trimStart().replace(/^[^：]*：\s*/, "")}
            </span>
          </div>
        );
      })}
    </div>
  );
}

export const UserBlocks = React.memo(function UserBlocks({ blocks, sessionId }: { blocks: Block[]; sessionId?: string }) {
  const td = useTranslations("delegatedChat");
  const files = blocks.flatMap((block, index) => block.kind === "file" ? [{ block, index }] : []);
  const skills = blocks.flatMap((block, index) => block.kind === "skill" ? [{ block, index }] : []);
  const imgs = blocks
    .filter((b): b is Extract<Block, { kind: "image" }> => b.kind === "image")
    .map(chatImageSource);
  const texts = blocks.flatMap((block, index) => block.kind === "text" ? [{ text: block.text, index }] : []);
  // The user's own request rides the skill block on slash-skill turns.
  const skillTexts = skills.flatMap(({ block, index }) => block.text ? [{ text: block.text, index }] : []);
  return (
    <>
      <FileChips files={files.map(({ block }) => block)} blockIndexes={files.map(({ index }) => index)} />
      <SkillChips skills={skills.map(({ block }) => block)} blockIndexes={skills.map(({ index }) => index)} />
      {imgs.length > 0 && <ImageGallery images={imgs} />}
      {[...texts, ...skillTexts].map(({ text: t, index }) => {
        const source = blocks[index];
        const resolutions = source.kind === "text" ? source.relay_resolutions : undefined;
        // worker 代答信封（2026-11-21 中断透传）：整段折卡片，信封外的
        // 普通文本照旧 MentionText。解析失败（未知变体）时 items 为空，
        // 走原路径——永不吞文本。
        const { rest, items } = parseWorkerQuestions(t);
        const { text: body, references } = splitDelegatedQuotes(rest);
        const { text, page } = splitPageReference(body);
        return (
          <div key={index} data-block-idx={index}>
            {items.length > 0 && <WorkerQuestionCard items={items} resolutions={resolutions} />}
            {page && <PageReferenceChip page={page} sessionId={sessionId} />}
            {text.trim() && (
              // break-words: pasted terminal output carries long unbroken paths —
              // without it the transcript overflows the page into horizontal scroll
              <div className="selectable min-w-0 whitespace-pre-wrap break-words">
                <MentionText text={text} />
              </div>
            )}
            {!!references.length && <ul className="mt-1 grid gap-1" aria-label={td("messageQuotes")}>
              {references.map((address) => <li key={delegatedHref(address)}>
                <button type="button" className="rounded bg-violet/10 px-2 py-0.5 text-xs text-violet hover:bg-violet/20"
                  onClick={() => openDelegatedLink(address)}>{td(address.source === "result" ? "resultSource" : "messageSource")}</button>
              </li>)}
            </ul>}
          </div>
        );
      })}
    </>
  );
});

/** Ref chips rendered BELOW the card, matching the mock layout. */
export function RefBlocks({ blocks }: { blocks: Block[] }) {
  const refs = blocks.flatMap((block, index) => block.kind === "ref" ? [{ block, index }] : []);
  if (!refs.length) return null;
  return (
    <div className="mt-2 flex flex-wrap gap-2">
      {refs.map(({ block: r, index }) => (
        <div key={index} className="contents" data-block-idx={index}>
          <RefChip
            refKind={r.refKind}
            name={r.name}
            refId={r.refId}
            remote={r.remote}
            peer={r.peer}
          />
        </div>
      ))}
    </div>
  );
}

export function hasPendingTool(blocks: Block[]): boolean {
  // A pending question card counts too: it REPLACED the ask_user tool bubble,
  // so without this the working indicator would die the moment the card lands.
  return blocks.some(
    (b) => (b.kind === "tool" && b.pending) || (b.kind === "question" && b.status === "pending"),
  );
}

/** 是否有仍在「请求中…」的 llm_call 行（T3）。**不并入 hasPendingTool**——
 *  后者驱动 running 指示器，模型请求 pending 是流式常态，不该改变其语义。
 *  只用于 turn.stopped / error 的收口闸门：没有 pending 工具但有 pending
 *  LLM 行的气泡（停在模型调用中途、工具还没起跑）也要走 closePendingBlocks，
 *  否则「请求中…」脉冲永远转下去（同 turn_meta 秒表停跳的教训）。 */
export function hasPendingLlmCall(blocks: Block[]): boolean {
  return blocks.some((b) => b.kind === "llm_call" && b.pending);
}

/** "09:41" from the server's epoch-seconds stamp ("" when absent). */
function steerClock(at?: number): string {
  if (!at) return "";
  const d = new Date(at * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/** Resolve a band image to a displayable URL (direct `url`, or a data: URL
 *  rebuilt from a base64 summary). "" when the summary carries no payload. */
function steerImgUrl(img: SteerBandImage): string {
  if (img.url) return img.url;
  if (img.data) return `data:${img.mediaType || img.media_type || "image/png"};base64,${img.data}`;
  return "";
}

/** A mid-turn steered message (docs/steering-design.md §4.2).
 *
 * Full-width band, not a right-aligned bubble: the user typed this INTO a
 * running turn, so it reads as the injection point — sitting between the tool
 * step that was running and the model's continuation — rather than as a turn
 * of its own. Used both inside the assistant bubble (history replay and live
 * absorption) and, on its own, in the "queue bar" above the composer.
 */
export function SteerBand({ block, sessionId }: { block: Extract<Block, { kind: "steer" }>; sessionId?: string | null }) {
  const clock = steerClock(block.injectedAt);
  const { tc } = useChatT();
  // 注入的图片/附件可点击（2026-11-04 用户反馈）：图片走 Lightbox（与普通
  // 消息图集同一查看器），文件 chip 走 openInCode 打开代码面板（同 chips.tsx
  // 既有惯例——session 根相对路径）。
  const [lb, setLb] = React.useState<number | null>(null);
  // 注入长文本折叠态（2026-11-12：[world state update]/[turn context] 等
  // 上下文注入数千字全量内联成文字墙；>240 字符折叠为预览+展开）。
  const [foldOpen, setFoldOpen] = React.useState(false);
  const g = useGinno();
  // 忙时 worker 代答信封经 steer 边界注入（relay._inject_result）：信封抽出
  // 折卡片（与 UserBlocks 同一组件），剩余文本走 IIFE 内原有 fold 逻辑。
  const parsed = parseWorkerQuestions(block.text ?? "");
  const { text, page } = splitPageReference(parsed.rest);
  const steerImages = (block.images ?? []).map(img => ({ url: steerImgUrl(img), name: img.name })).filter(img => img.url);
  // Deliberately NOT the thinking block's shape or colour: that block is violet
  // with a header ROW of its own (blocks.tsx ThinkingBlock), and an early
  // version of this band copied both — it read as a second thinking panel and
  // as two lines of chrome for one line of text. Here the label is an inline
  // chip on the same row as the words, and the accent is orange: unused
  // elsewhere in the chat chrome, so it collides with nothing (violet =
  // thinking/agent, blue = web citations, green = success, yellow = needs your
  // attention, red = stop/error).
  // Attachment chips are capped at MAX_VISIBLE with a "+N" tail: the band is a
  // narrow single-line layout (design §4.2), so a long attachment list must
  // truncate gracefully rather than blow the row out.
  const imgs = block.images ?? [];
  const files = block.files ?? [];
  const total = imgs.length + files.length;
  const MAX_VISIBLE = 3;
  const shownImgs = imgs.slice(0, MAX_VISIBLE);
  const shownFiles = files.slice(0, Math.max(0, MAX_VISIBLE - shownImgs.length));
  const overflow = total - shownImgs.length - shownFiles.length;
  return (
    <div className="my-1 flex items-start gap-2 rounded-r-md border-l-2 border-orange/70 bg-orange/[0.07] py-1 pl-2 pr-2">
      <span className="mt-[3px] flex shrink-0 items-center gap-1 rounded bg-orange/15 px-1 py-[1px] text-[10px] font-medium leading-none text-orange">
        <RotateCw className="h-2.5 w-2.5" aria-hidden />
        {tc("steer.injected")}{clock ? ` · ${clock}` : ""}
      </span>
      <div className="min-w-0 flex-1 text-[13px] leading-snug text-txt">
        {page && <PageReferenceChip page={page} sessionId={sessionId} />}
        {(() => {
          const t = text;
          const FOLD_AT = 240;
          if (t.length <= FOLD_AT) {
            return (
              <div className="selectable whitespace-pre-wrap break-words">
                <MentionText text={t} />
              </div>
            );
          }
          const head = t.slice(0, FOLD_AT).replace(/\s+$/, "");
          return (
            <div className="whitespace-pre-wrap break-words">
              <div className={foldOpen ? "" : "selectable text-muted/85"}>
                {foldOpen ? (
                  <MentionText text={t} />
                ) : (
                  <>
                    <MentionText text={`${head}…`} />
                    <button
                      type="button" data-reveal-record aria-expanded={false}
                      onClick={() => setFoldOpen(true)}
                      className="ml-1 rounded bg-card2/70 px-1.5 py-px text-[10px] text-muted hover:text-txt"
                    >
                      {tc("steer.foldExpand", { n: t.length.toLocaleString() })}
                    </button>
                  </>
                )}
              </div>
              {foldOpen && (
                <button
                  onClick={() => setFoldOpen(false)}
                  className="mt-1 rounded bg-card2/70 px-1.5 py-px text-[10px] text-muted hover:text-txt"
                >
                  {tc("steer.foldCollapse")}
                </button>
              )}
            </div>
          );
        })()}
        {parsed.items.length > 0 && <WorkerQuestionCard items={parsed.items} resolutions={block.relay_resolutions} />}
      </div>
      {total > 0 && (
        <span className="mt-[2px] flex shrink-0 items-center gap-1">
          {shownImgs.map((img, i) => {
            const url = steerImgUrl(img);
            return url ? (
              <img
                key={`i${i}`}
                src={url}
                alt={img.name ?? tc("steer.imageAlt")}
                title={img.name}
                onClick={(e) => {
                  e.stopPropagation();
                  setLb(steerImages.findIndex(img => img.url === url));
                }}
                className="h-4 w-4 shrink-0 cursor-zoom-in rounded border border-orange/40 object-cover transition-transform hover:scale-125"
              />
            ) : (
              <span key={`i${i}`} title={img.name} className="text-[11px] leading-none">
                🖼️
              </span>
            );
          })}
          {shownFiles.map((f, i) => (
            <button
              type="button"
              key={`f${i}`}
              title={f.path ?? f.name}
              onClick={(e) => {
                e.stopPropagation();
                const p = f.path;
                if (p) g.openInCode({ rootId: g.codeRootId ?? "session", path: p });
              }}
              className={cn(
                "flex max-w-[96px] cursor-pointer items-center gap-0.5 rounded bg-orange/10 px-1 py-px",
                "text-[10px] leading-none text-orange hover:bg-orange/25",
              )}
            >
              <span aria-hidden>
                <FileTypeIcon name={f.name} kind={f.kind} className="h-3 w-3" />
              </span>
              <span className="truncate">{f.name}</span>
            </button>
          ))}
          {overflow > 0 && (
            <span
              title={tc("steer.moreAttachments", { count: overflow })}
              className="shrink-0 rounded bg-orange/15 px-1 py-px text-[10px] leading-none text-orange"
            >
              +{overflow}
            </span>
          )}
        </span>
      )}
      {lb !== null && steerImages.length > 0 && (
        <Lightbox
          images={steerImages}
          index={lb}
          onClose={() => setLb(null)}
          onNav={(i: number) => setLb(i)}
        />
      )}
    </div>
  );
}
