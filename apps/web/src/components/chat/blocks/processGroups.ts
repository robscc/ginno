import { receipt } from "../actionEvidence";
import { parseShellOutput } from "@/lib/toolOutput";
import type { Block } from "./types";
import { isReportBlock, reportAttention, type ReportAttention } from "./reportFold";

/** Plan progress stamped on a plan note by reportFold.foldReportRows. */
export type PlanProgress = NonNullable<Extract<Block, { kind: "plan_update" }>["progress"]>;

type Tool = Extract<Block, { kind: "tool" }>;
const standaloneTools = new Set([
  "ask_user", "ask_users", "browser_handoff", "bg_run", "spawn_subagent", "delegate_agent",
]);

export function toolFailed(content: string, failed?: boolean): boolean {
  return failed === true || /^\[(?:error\]|blocked:)/i.test(content)
    || (/^\[(?:exit -?\d+|timeout after [^\]]+)\]\n/.test(content) && parseShellOutput(content)?.ok === false);
}

export function toolInterrupted(content: string): boolean {
  return content.trim() === "(interrupted)";
}

export function processFileName(tool: Tool): string | undefined {
  if (!/^(read_file|edit_file|write_file)$/.test(tool.name)) return undefined;
  const name = tool.argsPreview?.split(/[\\/]/).at(-1);
  // Incomplete previews and arbitrary tool arguments stay in the detail row.
  return name && /^[\p{L}\p{N}_. -]{1,64}\.[\p{L}\p{N}]{1,12}$/u.test(name) ? name : undefined;
}

function isProcess(block: Block, interactive: ReadonlySet<string>, attention?: ReportAttention): boolean {
  if (isReportBlock(block)) {
    // A report folds unless it needs the user (failed / stopped / waiting):
    // those break the group and stay visible as cards (design A, the one red line).
    return !(attention ? attention(block) : reportAttention(block));
  }
  if (block.kind === "thinking" || block.kind === "reasoning_summary") return true;
  if (block.kind === "tool") {
    const result = receipt(block.evidence);
    if (result && result.code !== "VERIFIED") return false;
    if (block.pending && block.name.startsWith("browser_")) return false;
  }
  return block.kind === "tool" && !block.backgroundTaskId && !standaloneTools.has(block.name) && !interactive.has(block.name)
    && !toolInterrupted(block.content);
}

/** True while a command is running in this group. The group then opens by
 *  itself so the command's "Run in background" button is on screen; the header
 *  keeps its counts and the user can still collapse it. */
export function showsRunningCommand(blocks: readonly Block[]): boolean {
  return blocks.some(block => block.kind === "tool" && block.name === "bash" && block.pending);
}

export function processGroups(
  blocks: readonly Block[],
  interactive: ReadonlySet<string>,
  attention?: ReportAttention,
): number[][] {
  const groups: number[][] = [];
  let group: number[] | undefined;
  blocks.forEach((block, index) => {
    if (block.kind === "llm_call" || block.kind === "turn_meta" || block.kind === "devswap_result") return;
    if (!isProcess(block, interactive, attention)) {
      group = undefined;
      return;
    }
    if (!group) groups.push(group = []);
    group.push(index);
  });
  return groups;
}

function toolCategory(name: string) {
  if (/^(read_file|glob_files|grep_files|list_files|parse_document)$/.test(name)) return "read";
  if (/^(edit_file|write_file)$/.test(name)) return "edit";
  if (name === "bash") return "command";
  if (name === "use_skill") return "skill";
  return "other";
}

export function processStatus(blocks: readonly Block[], streaming: boolean, tail: boolean) {
  const categoryCounts = { read: 0, edit: 0, command: 0, skill: 0, other: 0 };
  const pending: Tool[] = [];
  let receiving = false;
  let succeeded = 0;
  let failed = 0;
  let reports = 0;
  let planUpdates = 0;
  let plan: PlanProgress | null = null;
  let codeModeRuns = 0;
  for (const block of blocks) {
    if (block.kind === "tool") {
      const codeMode = block.executionMode === "code_mode";
      if (codeMode) codeModeRuns++;
      if (block.pending) {
        pending.push(block);
        continue;
      }
      if (!codeMode) categoryCounts[toolCategory(block.name)]++;
      if (toolFailed(block.content, block.failed)) failed++;
      else succeeded++;
    } else if (block.kind === "reasoning_summary" && block.receiving) receiving = true;
    else if (block.kind === "subagent_result") reports++;
    else if (block.kind === "plan_update") {
      planUpdates++;
      plan = block.progress ?? plan;
    }
  }
  const thinking = streaming && (receiving || (tail && blocks.at(-1)?.kind === "thinking"));
  // A single report folds too: the pile-up this group exists for is one card
  // per finished item, so "only one so far" must not render as a full card.
  return {
    categoryCounts, pending, succeeded, failed, thinking,
    compact: failed > 0 || blocks.length >= 3 || succeeded + pending.length >= 2 || reports + planUpdates > 0,
    reports, planUpdates, plan, codeModeRuns,
  };
}

/** 直播过程卡的预览行数：气泡里只显示最后几条，达到上限后高度保持稳定
 *  （2026-12-26 用户反馈：实时渲染时整个气泡反复上下晃动）。 */
export const PREVIEW_ROWS = 3;

export type ProcessPreviewRow = {
  key: string;
  kind: "tool" | "thinking" | "reasoning_summary" | "subagent_result" | "plan_update";
  state: "running" | "success" | "failed";
  /** 工具名（kind=tool）；标签由渲染层用 toolLabel 翻译。 */
  name?: string;
  /** 文件短名 / 命令参数预览（与工具行同一套「· preview」）。 */
  preview?: string;
  /** 工具仍在运行：标签带省略号，与 ToolBlock pending 行一致。 */
  pending?: boolean;
};

/** 直播过程卡「最后几条」：按时间顺序取组里最后 `limit` 条记录，供气泡内
 *  固定高度预览渲染；完整明细走点击后的滚动弹窗。
 *
 *  `tail` = 本组最后一条是否就是整条消息的最后一个内容块（ProcessFold 的
 *  `tail` prop）。`thinking` 只有在「本组末尾 + 消息末尾 + 仍在流式」三条
 *  同时成立时才算 running —— 否则思考已结束、正文已经开始流式输出后，
 *  预览行仍会挂着转圈（2026-12-26 用户反馈：其实已经结束思考了）。 */
export function processPreview(
  blocks: readonly Block[],
  limit = PREVIEW_ROWS,
  streaming = false,
  tail = true,
): ProcessPreviewRow[] {
  const rows: ProcessPreviewRow[] = [];
  blocks.forEach((block, index) => {
    if (block.kind === "tool") {
      const failed = !block.pending && toolFailed(block.content, block.failed);
      const preview = block.pending
        ? (block.argsPreview ?? block.argsStream)
        : (processFileName(block) ?? block.argsPreview);
      rows.push({
        key: block.id ?? `tool-${index}`,
        kind: "tool",
        state: block.pending ? "running" : failed ? "failed" : "success",
        name: block.name,
        preview: preview || undefined,
        pending: block.pending,
      });
    } else if (
      block.kind === "thinking" || block.kind === "reasoning_summary"
      || block.kind === "subagent_result" || block.kind === "plan_update"
    ) {
      const running = (block.kind === "reasoning_summary" && !!block.receiving && streaming)
        || (block.kind === "thinking" && streaming && tail && index === blocks.length - 1);
      rows.push({
        key: `${block.kind}-${index}`,
        kind: block.kind,
        state: running ? "running" : "success",
      });
    }
  });
  return limit > 0 ? rows.slice(-limit) : [];
}

/** Reports that must stay visible and sit right after a fold group (the group
 *  ends at `start` - 1). They are rendered as cards below it; their counts go
 *  into the group's header so nothing hides behind the chevron. */
export function attentionAfter(
  blocks: readonly Block[], start: number, attention: ReportAttention,
): { failed: number; waiting: number } {
  const counts = { failed: 0, waiting: 0 };
  for (let i = start; i < blocks.length; i++) {
    const block = blocks[i];
    if (block.kind === "turn_meta") continue;
    if (!isReportBlock(block)) break;
    const kind = attention(block);
    if (!kind) break;
    counts[kind]++;
  }
  return counts;
}
