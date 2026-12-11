"use client";

import { createContext, useContext, useId, useState } from "react";
import { useRouter } from "next/navigation";
import { ChevronRight, ClipboardList } from "lucide-react";
import { Markdown } from "../Markdown";
import { PLAN_ITEM_STATUS, PlanItemStatusLabel } from "../planItemStatus";
import type { MarkdownFileTarget } from "@/lib/codePaths";
import type { SessionMeta } from "@/lib/types";
import { useGinno } from "@/lib/store";
import { isSubagentConfirmed, markSubagentConfirmed } from "@/lib/subagentConfirm";
import { t } from "@/i18n/provider";
import { useChatT } from "./i18n";
import { parseDelegation } from "./delegation";
import { reportPreview } from "./reportFold";
import { parsePlanUpdate } from "./planUpdateParse";
import {
  SUBAGENT_BUCKET_ORDER,
  subagentStatusBucket,
  subagentStatusMeta,
  useStatusLabel,
  type Block,
  type SubagentCardBlock,
  type WorkerAssignBlock,
} from "./types";
import { DuckStatusIcon } from "./duckStatus";

/** 子代理的 fork / 类型小徽标（P3 范围 3）：meta.subagent.mode === "fork" 时
 *  显示 fork 徽标；agent_type 仅在 runtime 侧确实把类型名记进了 meta 时渲染
 *  （防御性读取，不造字段——没记就什么都不显示）。发起卡片、结果卡片与侧栏
 *  子会话行共用同一份渲染。 */
export function SubagentKindBadges({
  sub,
}: { sub?: import("@/lib/types").SubagentMeta | null }) {
  const { tc } = useChatT();
  if (!sub) return null;
  const agentType = (sub as { agent_type?: unknown }).agent_type;
  return (
    <>
      {sub.mode === "fork" && (
        <span
          className="shrink-0 rounded-md border border-violet/40 bg-violet/10 px-1 py-px text-[10px] leading-4 text-violet"
          title={tc("subagent.forkTitle")}
        >
          {tc("subagent.forkBadge")}
        </span>
      )}
      {typeof agentType === "string" && agentType && (
        <span
          className="shrink-0 rounded-md border border-line2 bg-card2/60 px-1 py-px text-[10px] leading-4 text-muted"
          title={tc("subagent.typeTitle", { type: agentType })}
        >
          {agentType}
        </span>
      )}
    </>
  );
}

// ---- subagent 卡片（subagent-design.md §6.3）--------------------------------
// 主对话里的发起卡片 / 结果卡片。状态永远从 store 的会话元数据实时读——
// subagent.status 事件刷新 store，卡片随之换挡，无需自己的事件订阅。

/** 只读回放（定时任务影子会话等）的子代理入口改道：Provider 非空时，
 *  「查看对话 / 查看完整对话」不再跳活跃会话（影子子树本就整类隐藏，
 *  跳过去侧栏也无入口），改走回放视图内部的只读下钻——查看方式与
 *  影子会话同一套（ScheduleRunView 注入）。 */
export const SubagentOpenOverride = createContext<{ open(sessionId: string): void } | null>(null);
export function useSubagentOpenOverride() {
  return useContext(SubagentOpenOverride);
}

function subagentElapsed(from?: number): string {
  if (!from) return "";
  const s = Math.max(0, Math.round(Date.now() / 1000 - from));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m ${s % 60}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

/** 发起卡片：goal / 约束 / 验收 / 状态脉搏 / 「查看对话」入口。 */
export function SubagentSpawnCard({
  block,
}: {
  block: Extract<Block, { kind: "subagent_spawn" }>;
}) {
  const g = useGinno();
  const router = useRouter();
  const { tc } = useChatT();
  const statusLabel = useStatusLabel();
  const live = g.sessions.find((s) => s.id === block.sessionId);
  const sub = live?.subagent;
  const status = sub?.status ?? "running";
  const meta = subagentStatusMeta(status);
  const active = status === "running" || status === "waiting";
  const override = useSubagentOpenOverride();
  const openChild = () => {
    // 只读回放语境：改道到回放视图内部的只读下钻，不切活跃会话。
    if (override) {
      override.open(block.sessionId);
      return;
    }
    // 与通知点击同一条路径：切会话 + 落到最新消息。
    g.setActiveSession(block.sessionId);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: block.sessionId }));
  };
  return (
    <div className="rounded-lg border border-line bg-base/50 px-3 py-2.5 text-xs">
      <div className="flex items-center gap-1.5">
        <span className="shrink-0">🤖</span>
        <span className="min-w-0 flex-1 truncate font-medium text-txt" title={sub?.goal || block.goal}>
          {block.title || sub?.goal || block.goal || tc("subagent.fallbackTitle")}
        </span>
        <SubagentKindBadges sub={sub} />
        {active && <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full" style={{ background: meta.color }} />}
        <span className="shrink-0" title={tc("status.tooltip", { status: statusLabel(status) })}>
          {meta.glyph} {statusLabel(status)}
        </span>
        <button
          onClick={openChild}
          className="shrink-0 rounded-md border border-line2 px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:border-violet/50 hover:text-violet"
        >
          {tc("subagent.viewConversation")}
        </button>
      </div>
      {(sub?.goal || block.goal) && (
        <div className="selectable mt-1.5 whitespace-pre-wrap break-words leading-relaxed text-muted">
          {tc("subagent.goalLabel")}{sub?.goal || block.goal}
        </div>
      )}
      {(sub?.constraints || block.constraints) && (
        <div className="selectable mt-1 whitespace-pre-wrap break-words leading-relaxed text-faint">
          {tc("subagent.constraintsLabel")}{sub?.constraints || block.constraints}
        </div>
      )}
      {(sub?.acceptance || block.acceptance) && (
        <div className="selectable mt-1 whitespace-pre-wrap break-words leading-relaxed text-faint">
          {tc("subagent.acceptanceLabel")}{sub?.acceptance || block.acceptance}
        </div>
      )}
      <div className="mt-1.5 flex items-center gap-2 text-[10px] text-faint">
        <span>{block.origin === "user" ? tc("subagent.startedByUser") : tc("subagent.startedByAgent")}</span>
        {typeof block.depth === "number" && <span>{tc("subagent.depth", { n: block.depth + 1 })}</span>}
        {block.spawnedAt && <span>{tc("subagent.runningFor", { time: subagentElapsed(block.spawnedAt) })}</span>}
      </div>
    </div>
  );
}

/** 结果卡片：摘要 + 状态 + 验收区 + 确认/纠偏操作（P2）。
 *
 * 确认 = 卡片定稿归档（本地态，localStorage 记忆，见 lib/subagentConfirm）；
 * 有问题 = 两个出口：去子会话纠偏（steering，设计 §5.4）或让主对话处理
 * （invoke/steer 一条引用该结果的消息，主 agent 决定重拆/追问/接手）。
 * 验收判定不在这里解析——runtime 会在注入消息里引导主 agent 逐条对照
 * acceptance 给出一行判定（P2 共享契约 5），卡片只展示 acceptance 原文。
 *
 * 2026-11-25（回报折叠方案 A）：正文默认收成两行预览，点标题行展开；展开后
 * 是渲染后的 Markdown（此前是 pre-wrap 原文 + 卡内滚动条，长汇报在会话底部
 * 堆成一面墙）。状态与错误行不收起——折叠与否都不影响「失败了」这个信号。 */

/** 清单状态卡（plan-orchestration §4/§8 P3）：去抖合流注入的 <ginno_plan_update>
 *  信封折成专用卡——区别于子代理结果卡（无单会话可跳，主体是多条目状态简报）。
 *  常驻 PlanBoard 是清单的第一展示面，这张卡是时序留痕（何时报了什么）。
 *  2026-11-25 起只显示条目状态变化：正文里的 detail 是子代理摘要的开头，结果卡
 *  已有全文，这里不再重复；给模型看的抬头在解析层丢掉。失败/停止条目保留
 *  detail——启动失败的条目没有结果卡，错误只在这一行。`row` 是折叠组内的单行。 */
export function planUpdatePresentation(
  block: Extract<Block, { kind: "plan_update" }>,
  row: boolean,
  { tc, tr }: ReturnType<typeof useChatT>,
) {
  const parsed = parsePlanUpdate(block.text);
  const title = tc(row ? "planBoard.updateRowTitle" : "planBoard.updateTitle");
  const progress = block.progress
    ? block.progress.total != null
      ? tc("planBoard.planProgress", { done: block.progress.done, total: block.progress.total })
      : tc("planBoard.planProgressOpen", { done: block.progress.done })
    : "";
  const items = parsed.items.map((item) => {
    const meta = PLAN_ITEM_STATUS[item.status as keyof typeof PLAN_ITEM_STATUS] ?? PLAN_ITEM_STATUS.pending;
    return {
      ...item,
      label: tr(meta.label),
      snippet: item.status === "failed" || item.status === "stopped" ? firstLine(item.detail) : "",
    };
  });
  const settled = !row && parsed.completed
    ? tc("planBoard.planSettled", { done: parsed.completed.done, failed: parsed.completed.failed }) : "";
  const notes = row && items.length > 0 ? "" : parsed.notes.join(row ? " · " : "\n");
  const id = row ? "" : block.planId;
  return { title, progress, items, settled, notes, id };
}

export function PlanUpdateCard({
  block,
  row = false,
  blockIndex,
}: {
  block: Extract<Block, { kind: "plan_update" }>;
  row?: boolean;
  blockIndex?: number;
}) {
  const { title, progress, items, notes, settled, id } = planUpdatePresentation(block, row, useChatT());
  const itemNodes = items.map((item) => (
    <span key={item.id} className="inline-flex max-w-full items-center gap-1.5 align-middle">
      <span className="shrink-0 rounded bg-violet/10 px-1 py-px font-mono text-[10px] font-medium text-violet">
        {item.id}
      </span>
      <PlanItemStatusLabel status={item.status} />
      {item.snippet && (
        <span className="min-w-0 max-w-[28rem] truncate text-muted" title={item.detail}>
          {item.snippet}
        </span>
      )}
    </span>
  ));
  if (row) {
    return (
      <div className="flex min-w-0 items-center gap-1.5 py-0.5 text-[11px]" data-testid="plan-update-row" data-block-idx={blockIndex}>
        <ClipboardList className="h-3 w-3 shrink-0 text-violet" aria-hidden />
        <span className="shrink-0 text-muted">{title}</span>
        {progress && <span className="shrink-0 text-faint">{progress}</span>}
        {items.length > 0 ? (
          <span className="min-w-0 flex-1 truncate">{itemNodes}</span>
        ) : notes ? (
          <span className="min-w-0 flex-1 truncate text-muted" title={block.text}>
            {notes}
          </span>
        ) : null}
      </div>
    );
  }
  return (
    <div
      className="rounded-lg border border-violet/30 bg-violet/[0.04] px-3 py-2 text-xs"
      data-testid="plan-update-card"
      data-block-idx={blockIndex}
    >
      <div className="flex items-center gap-1.5">
        <ClipboardList className="h-3.5 w-3.5 shrink-0 text-violet" />
        <span className="min-w-0 flex-1 font-medium text-txt">{title}</span>
        {progress && <span className="shrink-0 text-faint">{progress}</span>}
        {id && (
          <span className="shrink-0 rounded bg-violet/15 px-1 py-px font-mono text-[10px] text-violet">
            {id}
          </span>
        )}
      </div>
      {items.length > 0 && (
        <div className="mt-1.5 flex flex-col gap-1">
          {items.map((item) => (
            <div key={item.id} className="flex min-w-0 flex-wrap items-center gap-1.5">
              <span className="shrink-0 rounded bg-violet/10 px-1 py-px font-mono text-[10px] font-medium text-violet">
                {item.id}
              </span>
              <PlanItemStatusLabel status={item.status} />
              {item.snippet && (
                <span className="min-w-0 flex-1 basis-48 truncate text-muted" title={item.detail}>
                  {item.snippet}
                </span>
              )}
            </div>
          ))}
        </div>
      )}
      {settled && <div className="mt-1.5 text-[11px] text-muted">{settled}</div>}
      {notes && (
        <div className="selectable mt-1.5 whitespace-pre-wrap break-words leading-relaxed text-muted">
          {notes}
        </div>
      )}
    </div>
  );
}

function firstLine(text: string): string {
  return text.split("\n", 1)[0].trim();
}

function reportPresentation(
  block: Extract<Block, { kind: "subagent_result" }>,
  live: SessionMeta | undefined,
  tc: ReturnType<typeof useChatT>["tc"],
) {
  const summaryText = block.summary || live?.subagent?.result_summary || "";
  const del = parseDelegation(summaryText);
  const isDelegation = live?.type === "delegation" || !!del;
  const goal = live?.subagent?.goal || block.goal || "Subtask";
  const title = isDelegation
    ? tc("subagent.delegationResultTitle", { backend: live?.backend ?? del?.backend ?? "?" })
    : tc("subagent.resultTitle", { goal });
  const bodyText = del
    ? summaryText.split("\n").filter((line, index) => index > 0 && !/^delegation=/.test(line)).join("\n").trim()
    : summaryText;
  const errorText = block.error ? tc("subagent.errorPrefix") + block.error : "";
  return { summaryText, del, isDelegation, goal, title, bodyText, errorText };
}

export function searchableReportText(
  block: Extract<Block, { kind: "subagent_result" }>,
  live: SessionMeta | undefined,
  tc: ReturnType<typeof useChatT>["tc"],
): string {
  const { title, isDelegation, bodyText, errorText } = reportPresentation(block, live, tc);
  return [title, isDelegation && block.goal, errorText, reportPreview(bodyText, true)].filter(Boolean).join("\n");
}

export function SubagentResultCard({
  block,
  onFileLink,
  fileLinkMode = "code",
  blockIndex,
}: {
  block: Extract<Block, { kind: "subagent_result" }>;
  blockIndex?: number;
  /** 汇报里的本地文件引用走聊天同一条打开路径（代码面板或预览弹层）。 */
  onFileLink?: (target: MarkdownFileTarget) => void;
  fileLinkMode?: "code" | "preview";
}) {
  const g = useGinno();
  const router = useRouter();
  const { tc } = useChatT();
  const statusLabel = useStatusLabel();
  const live = g.sessions.find((s) => s.id === block.sessionId);
  const sub = live?.subagent;
  const { del, isDelegation, goal, title, bodyText, errorText } = reportPresentation(block, live, tc);
  // 终态优先级：机器头（本次运行真实 verdict）> meta.stop_reason。
  const stop = del?.stop ?? live?.stop_reason ?? "";
  // An error text is a failure even when the child session is not in the store
  // (live status frame for a session this client has not listed yet).
  const status = isDelegation
    ? stop === "error" || stop === "timeout"
      ? "failed"
      : "done"
    : block.error
      ? "failed"
      : sub?.status ?? "done";
  const meta = subagentStatusMeta(status);
  const [confirmed, setConfirmed] = useState(() => isSubagentConfirmed(block.sessionId));
  const [problemOpen, setProblemOpen] = useState(false);
  // 正文默认收起（两行预览）；标题行整行是开关。失败/出错的卡也只多常驻一行
  // 错误——「出事了」在收起态就看得见，全文仍然按需展开。
  const [open, setOpen] = useState(false);
  const failed = !!block.error || status === "failed" || status === "stopped";
  const override = useSubagentOpenOverride();
  const openChild = () => {
    // 只读回放语境：改道到回放视图内部的只读下钻，不切活跃会话。
    if (override) {
      override.open(block.sessionId);
      return;
    }
    g.setActiveSession(block.sessionId);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: block.sessionId }));
  };
  const confirm = () => {
    markSubagentConfirmed(block.sessionId);
    setConfirmed(true);
  };
  // 出口一：跳进子会话，输入框预填纠偏 steering 提示（运行中走注入，idle 时
  // 是普通消息——预填的只是文本，发送语义由 ChatStream 的既有管线决定）。
  const goToChild = () => {
    openChild();
    window.dispatchEvent(
      new CustomEvent("ginno:prefill-input", {
        detail: {
          sessionId: block.sessionId,
          text: t(
            `[Course-correct] Regarding this subtask's goal "${goal}", its results have the following problems:`,
            `【纠偏】关于本子任务的目标「${goal}」，结果存在以下问题：`,
          ),
        },
      }),
    );
  };
  // 出口二：以一条引用该结果的消息回到当前（主）会话——ChatStream 侧按
  // 会话忙闲决定 invoke 还是 steer（ginno:subagent-escalate 监听）。
  const escalate = () => {
    window.dispatchEvent(
      new CustomEvent("ginno:subagent-escalate", {
        detail: {
          sessionId: block.sessionId,
          goal,
          summary: block.summary || sub?.result_summary || "",
        },
      }),
    );
    setProblemOpen(false);
  };
  return (
    <div
      className={`rounded-lg border bg-card/60 px-3 py-2.5 text-xs ${failed ? "border-red/30" : "border-line"}`}
      data-testid="subagent-result-card"
      data-block-idx={blockIndex}
      data-result-open={open ? "" : undefined}
    >
      <button
        type="button"
        data-reveal-record
        aria-expanded={open}
        title={open ? tc("subagent.collapseReport") : tc("subagent.expandReport")}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full min-w-0 items-center gap-1.5 text-left"
      >
        <span className="shrink-0">{isDelegation ? "🧭" : "🤖"}</span>
        <span
          className="min-w-0 flex-1 truncate font-medium text-txt"
          title={isDelegation ? block.goal || live?.backend || "" : goal}
        >
          {title}
        </span>
        <SubagentKindBadges sub={sub} />
        <span className="shrink-0" title={tc("status.tooltip", { status: statusLabel(status) })}>
          {meta.glyph} {statusLabel(status)}
        </span>
        <ChevronRight
          aria-hidden
          className={`h-3 w-3 shrink-0 text-faint motion-safe:transition-transform ${open ? "rotate-90" : ""}`}
        />
      </button>
      {isDelegation && block.goal && (
        <div className="mt-0.5 truncate text-faint" title={block.goal}>
          {block.goal}
        </div>
      )}
      {/* delegation 徽标行：机器头的 kv 折成等宽小胶囊（与 ToolBlock 委托徽标
          同款配色）；turns/duration/tokens 只有终态回执携带。 */}
      {isDelegation && (
        <div className="mt-1.5 flex flex-wrap items-center gap-1 font-mono text-[10px] text-faint">
          <span className="rounded-full border border-violet/40 bg-violet/10 px-1.5 leading-4 text-violet">
            {live?.backend ?? del?.backend ?? "?"}
          </span>
          <span className="rounded-full border border-line px-1.5 leading-4 text-muted">
            {live?.mode ?? del?.mode ?? "?"}
          </span>
          <span
            className={`rounded-full border px-1.5 leading-4 ${
              stop === "success"
                ? "border-green/40 bg-green/10 text-green"
                : stop === "error" || stop === "timeout"
                  ? "border-red/40 bg-red/10 text-red"
                  : "border-line text-faint"
            }`}
          >
            {stop || "?"}
          </span>
          {del?.turns && <span>turns={del.turns}</span>}
          {del?.duration && <span>duration={del.duration}</span>}
          {del?.tokens && <span>tokens={del.tokens}</span>}
        </div>
      )}
      {block.error && (
        <div className="selectable mt-1.5 whitespace-pre-wrap break-words text-red/90">{errorText}</div>
      )}
      {bodyText &&
        (open ? (
          <div data-report-body className="selectable mt-1.5 leading-relaxed text-muted">
            <Markdown text={bodyText} onFileLink={onFileLink} fileLinkMode={fileLinkMode} />
          </div>
        ) : (
          <div className="selectable mt-1.5 line-clamp-2 break-words leading-relaxed text-muted">
            {reportPreview(bodyText)}
          </div>
        ))}
      {open && (
        <>
          {/* 验收区（P2 共享契约 5）：acceptance 非空时展示原文；逐条判定由主 agent
              在汇报里给出（runtime 注入消息已引导），卡片不重复解析。 */}
          {sub?.acceptance && (
            <div className="mt-2 rounded-md border border-violet/25 bg-violet/[0.05] px-2 py-1.5">
              <div className="text-[10px] font-medium text-violet">{tc("subagent.acceptanceCriteria")}</div>
              <div className="selectable mt-0.5 whitespace-pre-wrap break-words leading-relaxed text-muted">
                {sub.acceptance}
              </div>
              <div className="mt-1 text-[10px] text-faint">{tc("subagent.acceptanceHint")}</div>
            </div>
          )}
          <div className="mt-2 flex flex-wrap items-center gap-1.5 border-t border-line/60 pt-1.5">
            <button
              onClick={openChild}
              className="rounded-md border border-line2 px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:border-violet/50 hover:text-violet"
            >
              {tc("subagent.viewFullConversation")}
            </button>
            {/* delegation：外部 CLI 跑完即终态，回放会话只读——确认/纠偏/升级
                这套子代理结果评审流程对它没有意义，整个不渲染（2026-10-05
                用户反馈），只留「查看完整对话」。 */}
            {!isDelegation && confirmed && (
              <span
                className="rounded-md border border-green/40 bg-green/10 px-1.5 py-0.5 text-[10px] text-green"
                title={tc("subagent.confirmedTitle")}
              >
                ✅ {tc("subagent.confirmed")}
              </span>
            )}
            {!isDelegation && !confirmed && (
              <>
                <button
                  onClick={confirm}
                  title={tc("subagent.confirmTitle")}
                  className="rounded-md border border-line2 px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:border-green/50 hover:text-green"
                >
                  ✅ {tc("subagent.confirm")}
                </button>
                <button
                  onClick={() => setProblemOpen((v) => !v)}
                  className={`rounded-md border px-1.5 py-0.5 text-[10px] transition-colors ${
                    problemOpen
                      ? "border-yellow/50 bg-yellow/10 text-yellow"
                      : "border-line2 text-muted hover:border-yellow/50 hover:text-yellow"
                  }`}
                >
                  {tc("subagent.problem")}
                </button>
              </>
            )}
            {!isDelegation && problemOpen && !confirmed && (
              <>
                <button
                  onClick={goToChild}
                  title={tc("subagent.correctInChildTitle")}
                  className="rounded-md border border-yellow/40 bg-yellow/10 px-1.5 py-0.5 text-[10px] text-yellow transition-colors hover:bg-yellow/20"
                >
                  {tc("subagent.correctInChild")}
                </button>
                <button
                  onClick={escalate}
                  title={tc("subagent.escalateTitle")}
                  className="rounded-md border border-yellow/40 bg-yellow/10 px-1.5 py-0.5 text-[10px] text-yellow transition-colors hover:bg-yellow/20"
                >
                  {tc("subagent.escalate")}
                </button>
              </>
            )}
            {sub?.acceptance && (
              <span className="ml-auto text-[10px] text-faint">{tc("subagent.verdictsInReport")}</span>
            )}
          </div>
        </>
      )}
    </div>
  );
}

/** 子代卡片行集（系统行渲染入口）。 */
export function SubagentBlocks({
  blocks,
  session,
  sourceBlocks,
}: {
  blocks: SubagentCardBlock[];
  sourceBlocks?: Block[];
  /** 子会话视图传入：简报卡据此读 spawn_subagent 的实际参数（以它为准） */
  session?: SessionMeta;
}) {
  if (!blocks.length) return null;
  return (
    <div className="flex flex-col gap-2">
      {blocks.map((b, i) =>
        b.kind === "subagent_spawn" ? (
          <SubagentSpawnCard key={`${b.sessionId}-${i}`} block={b} />
        ) : b.kind === "subagent_result" ? (
          <SubagentResultCard key={`${b.sessionId}-${i}`} block={b} blockIndex={sourceBlocks?.indexOf(b)} />
        ) : b.kind === "worker_result" ? (
          <div key={`wr-row-${b.sessionId}-${i}`} className="contents" data-block-idx={sourceBlocks?.indexOf(b)}><WorkerResultCard block={b} /></div>
        ) : b.kind === "worker_assign" ? (
          <WorkerAssignCard key={b.steerId || `wa-row-${b.fromSessionId}-${i}`} block={b} blockIndex={sourceBlocks?.indexOf(b)} />
        ) : (
          <SubagentBriefCard key={`sa-brief-row-${i}`} block={b} session={session} />
        ),
      )}
    </div>
  );
}

// ---- worker 协议卡片（worker-protocol-design.md §7，P1）--------------------

/** 员工回传卡：watch 终态 / digest 注入的 <ginno_worker_result> 折卡。
 *  与子代理结果卡的区别：带 from（worker 标题）与 digest 标识；确认/纠偏
 *  评审流程不适用（订阅方与 worker 无血缘评审关系），只留查看入口。 */
export function WorkerResultCard({
  block,
}: {
  block: Extract<Block, { kind: "worker_result" }>;
}) {
  const g = useGinno();
  const router = useRouter();
  const { tc } = useChatT();
  const status = block.status || "done";
  const meta = subagentStatusMeta(status);
  const failed = status === "failed";
  const live = g.sessions.find((s) => s.id === block.sessionId);
  const from = block.from || live?.title || block.sessionId.slice(0, 8);
  const openWorker = () => {
    g.setActiveSession(block.sessionId);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: block.sessionId }));
  };
  return (
    <div className="rounded-lg border border-line bg-card/60 px-3 py-2.5 text-xs">
      <div className="flex items-center gap-1.5">
        <span className="shrink-0">{block.digest ? "📡" : "📬"}</span>
        <span
          className="min-w-0 flex-1 truncate font-medium text-txt"
          title={block.goal || from}
        >
          {tc(failed ? "worker.failureTitle" : block.digest ? "worker.digestTitle" : "worker.resultTitle", { from })}
        </span>
        <span className="shrink-0" title={status}>
          {meta.glyph} {failed ? tc("status.failed") : status}
        </span>
      </div>
      {block.goal && (
        <div className="mt-0.5 truncate text-faint" title={block.goal}>
          {block.goal}
        </div>
      )}
      {block.summary && (
        <div className="selectable mt-1.5 max-h-60 overflow-y-auto whitespace-pre-wrap break-words leading-relaxed text-muted">
          {block.summary}
        </div>
      )}
      {block.viaFile && block.filePath && (
        <div
          className="mt-1.5 flex items-center gap-1.5 rounded-md border border-violet/30 bg-violet/[0.06] px-2 py-1 text-[10px]"
          data-testid="digest-via-file-tip"
        >
          <span className="shrink-0">📄</span>
          <span className="shrink-0 font-medium text-violet">{tc("worker.viaFileTip")}</span>
          <span
            className="min-w-0 flex-1 truncate font-mono text-faint"
            title={block.filePath}
          >
            {block.filePath}
          </span>
          <button
            onClick={() => {
              void navigator.clipboard?.writeText(block.filePath ?? "");
            }}
            className="shrink-0 rounded border border-line2 px-1 py-0.5 text-[9px] text-muted transition-colors hover:border-violet/50 hover:text-violet"
          >
            {tc("worker.copyPath")}
          </button>
        </div>
      )}
      <div className="mt-2 flex items-center gap-1.5 border-t border-line/60 pt-1.5">
        <button
          onClick={openWorker}
          className="rounded-md border border-line2 px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:border-violet/50 hover:text-violet"
        >
          {tc("worker.viewWorker")}
        </button>
      </div>
    </div>
  );
}

/** An assignment can be a turn's input or a disclosure at its steering point. */
export function WorkerAssignCard({ block, embedded = false, blockIndex }: {
  block: WorkerAssignBlock;
  embedded?: boolean;
  blockIndex?: number;
}) {
  const { tc } = useChatT();
  const [open, setOpen] = useState(false);
  const id = useId();
  const from = block.from || block.fromSessionId.slice(0, 8) || tc("worker.assignUnknownSource");
  const sections = [
    [tc("worker.assignGoal"), block.goal],
    [tc("worker.assignConstraints"), block.constraints],
    [tc("worker.assignAcceptance"), block.acceptance],
  ];
  return (
    <div data-worker-assignment={embedded ? "steering" : "bubble"} data-block-idx={blockIndex}
      className={`min-w-0 border border-violet/30 bg-violet/[0.06] text-sm leading-relaxed ${
        embedded ? "my-2 rounded-lg border-l-[3px] border-l-violet/70" : "rounded-2xl rounded-tr-md"
      }`}>
      <button type="button" data-reveal-record aria-controls={`${id}-details`} aria-expanded={open}
        aria-labelledby={`${id}-kind ${id}-source ${id}-action`} onClick={() => setOpen((value) => !value)}
        className="block min-h-11 w-full min-w-0 rounded-[inherit] px-3 py-2 text-left hover:bg-violet/[0.06] focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-violet">
        <span className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
          <span className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2">
            <span className="font-semibold text-txt" id={`${id}-kind`}>
              {tc(block.steerId !== undefined ? "worker.assignAbsorbed" : "worker.assignKind")}
            </span>
            <span className="min-w-0 break-words text-xs text-muted" id={`${id}-source`}>
              {tc("worker.assignSource", { from })}
            </span>
          </span>
          <span className="ml-auto inline-flex shrink-0 items-center gap-1 whitespace-nowrap text-xs text-muted" id={`${id}-action`}>
            {tc(open ? "worker.assignCollapse" : "worker.assignExpand")}
            <ChevronRight aria-hidden className={`size-3 shrink-0 motion-safe:transition-transform ${open ? "-rotate-90" : "rotate-90"}`} />
          </span>
        </span>
        {!open && (
          <span aria-hidden className="mt-0.5 line-clamp-2 whitespace-normal break-words text-txt">{block.goal}</span>
        )}
      </button>
      <dl id={`${id}-details`} hidden={!open} className="space-y-2 border-t border-violet/20 px-3 py-2">
        {sections.map(([label, value]) => value && (
          <div key={label}>
            <dt className="text-xs font-medium text-muted">{label}</dt>
            <dd className="selectable whitespace-pre-wrap break-words text-txt">{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

export function WorkerAssignBubbles({ blocks }: { blocks: WorkerAssignBlock[] }) {
  return (
    <div className="flex w-full min-w-0 flex-col items-end gap-2">
      {blocks.map((block, index) => (
        <div key={block.steerId || index} className="w-[92%] min-w-0 max-w-2xl sm:w-[78%]">
          <WorkerAssignCard block={block} blockIndex={index} />
        </div>
      ))}
    </div>
  );
}

/** 子会话首条 <ginno_subagent_brief> 消息折出的任务简报卡：goal/约束/验收
 *  一屏可读，报告格式与输出纪律两段附录（notes）收进折叠区。 */
export function SubagentBriefCard({
  block,
  session,
}: {
  block: Extract<Block, { kind: "subagent_brief" }>;
  /** 子会话的会话元数据：goal/constraints/acceptance/agent_type/mode 是
   *  spawn_subagent 创建时写入的**实际参数**——以它为准（文本只补「其他」），
   *  这样子会话里的简报与主对话的发起卡不会出现两套说法。 */
  session?: SessionMeta;
}) {
  const [notesOpen, setNotesOpen] = useState(false);
  const { tc } = useChatT();
  const meta = session?.subagent;
  const type = String(
    (meta as { agent_type?: string } | undefined)?.agent_type ?? "",
  ).trim();
  const isFork = meta ? meta.mode === "fork" : !!block.fork;
  // 参数为准：meta 有值就用 meta（与发起卡同源），没有才退回简报文本。
  const goal = meta?.goal || block.goal;
  const constraints = meta?.constraints || block.constraints;
  const acceptance = meta?.acceptance || block.acceptance;
  const sections: Array<[string, string | undefined, string]> = [
    [tc("subagent.goalSection"), goal, "text-txt"],
    [tc("subagent.constraintsSection"), constraints, "text-muted"],
    [tc("subagent.acceptanceSection"), acceptance, "text-muted"],
    [tc("subagent.otherSection"), block.extra, "text-muted"],
  ];
  return (
    <div className="rounded-lg border border-violet/30 bg-violet/[0.04] px-3 py-2.5 text-xs">
      <div className="flex items-center gap-1.5">
        <span className="shrink-0">🧭</span>
        <span className="shrink-0 font-medium text-violet">{tc("subagent.briefTitle")}</span>
        {type && (
          <span
            className="rounded-full border border-violet/40 bg-violet/10 px-1.5 text-[10px] leading-4 text-violet"
            title={tc("subagent.typeTitle", { type })}
          >
            {type}
          </span>
        )}
        {isFork && (
          <span
            className="rounded-md border border-violet/40 bg-violet/10 px-1.5 py-0.5 text-[10px] text-violet"
            title={tc("subagent.forkInheritedTitle")}
          >
            {tc("subagent.forkBadge")}
          </span>
        )}
      </div>
      {sections.map(([label, value, cls]) =>
        value ? (
          <div key={label} className="mt-1.5">
            <span className="text-[10px] font-medium text-muted">{label}</span>
            <div className={`selectable whitespace-pre-wrap break-words leading-relaxed ${cls}`}>
              {value}
            </div>
          </div>
        ) : null,
      )}
      {(block.persona || block.notes) && (
        <div className="mt-2 border-t border-line/60 pt-1.5">
          <button
            onClick={() => setNotesOpen((v) => !v)}
            className="text-[10px] text-faint transition-colors hover:text-muted"
          >
            {notesOpen ? "▾" : "▸"} {tc("subagent.notesToggle")}
          </button>
          {notesOpen && (
            <div className="selectable mt-1 max-h-48 overflow-y-auto whitespace-pre-wrap break-words leading-relaxed text-faint">
              {block.persona && (
                <>
                  <div className="mb-1 text-[10px] text-violet">{tc("subagent.personaLabel")}</div>
                  {block.persona}
                </>
              )}
              {block.persona && block.notes && <div className="my-1.5 border-t border-line/60" />}
              {block.notes}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
