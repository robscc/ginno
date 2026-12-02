import { parseDelegation } from "./delegation";
import type { Block, WorkerAssignBlock } from "./types";

/** 解析契约 3 的注入消息文本（整个 text 块恰为一个结果标签时才算命中）。
 *  属性名容忍乱序；正文是 result_summary 原文。属性值经 runtime 侧
 *  _xml_attr 转义（goal 是模型自由文本，引号不转义会截断属性），在此还原。 */
function parseEnvelope(text: string): Document | null {
  if (typeof DOMParser === "undefined") return null;
  try {
    return new DOMParser().parseFromString(text, "text/html");
  } catch {
    return null;
  }
}

/** HTML 实体解码（服务端 html.unescape 的镜像）：正则路径不再过 DOM，
 *  属性/正文里的 &amp;/&lt;/&gt;/&quot;/&#39;/&#x…;/&#…; 在此还原。 */
function decodeEntities(s: string): string {
  const NAMED: Record<string, string> = {
    amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ",
  };
  return s.replace(/&(#x?[0-9a-fA-F]+|[a-zA-Z]+);/g, (whole, body: string) => {
    if (body[0] === "#") {
      const code = body[1] === "x" || body[1] === "X"
        ? parseInt(body.slice(2), 16)
        : parseInt(body.slice(1), 10);
      return code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : whole;
    }
    return NAMED[body] ?? whole;
  });
}

/** 服务端同款信封正则（messages_ui.py `_RESULT_ENV_RE` 的 JS 镜像）。 */
const RESULT_ENV_RE = /<ginno_subagent_result\b([^>]*)>([\s\S]*?)<\/ginno_subagent_result>/g;

/** 契约 3：注入消息里的全部 <ginno_subagent_result>（合并注入时一条消息可能带
 *  多个——前缀说明文本 + 多信封混合，2026-11-21 turn 75320061 实机形状）。
 *  2026-11-22 起 DOMParser 改为服务端同款正则：text/html 解析器对正文里的
 *  富 markdown（表格竖线、<think> 尖括号行、未闭合标签）会构建出意外 DOM，
 *  合并注入场景漏抓信封 → live echo 把整段 XML 原文插成 user 气泡，渲染
 *  层不认识协议标签 → 空泡 + 裸 turnId chip。正则与 server 完全同构
 *  （属性抓取、非贪婪正文、实体解码），前后端行为对齐且不再依赖 DOM。 */
export function parseSubagentResults(
  text: string,
): Array<{ sessionId: string; goal: string; summary: string }> {
  const out: Array<{ sessionId: string; goal: string; summary: string }> = [];
  RESULT_ENV_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = RESULT_ENV_RE.exec(text)) !== null) {
    const attrs = m[1];
    const attr = (name: string): string => {
      const am = new RegExp(`${name}="([^"]*)"`).exec(attrs);
      return am ? decodeEntities(am[1]) : "";
    };
    out.push({
      sessionId: attr("session"),
      goal: attr("goal"),
      summary: decodeEntities(m[2].trim()),
    });
  }
  return out;
}

const RETURN_ENV_RE = /<(ginno_subagent_result|ginno_plan_update|ginno_worker_result)\b([^>]*)>([\s\S]*?)<\/\1>/g;

function parseReturnCards(text: string): Block[] {
  const cards: Block[] = [];
  for (const match of text.matchAll(RETURN_ENV_RE)) {
    const [raw, tag, attrs, body] = match;
    if (tag === "ginno_plan_update") {
      const status = decodeEntities(body).trim();
      cards.push({
        kind: "plan_update",
        planId: decodeEntities(/plan="([^"]*)"/.exec(attrs)?.[1] ?? ""),
        text: status.split("You can:", 1)[0].trim() || status,
      });
    } else if (tag === "ginno_worker_result") {
      for (const result of parseWorkerResults(raw)) {
        cards.push({ kind: "worker_result", ...result });
      }
    } else {
      for (const result of parseSubagentResults(raw)) {
        cards.push({ kind: "subagent_result", ...result, goal: result.goal || undefined });
      }
    }
  }
  return cards;
}

/** 单条结果标签（非合并场景）。 */
export function parseSubagentResult(
  text: string,
): { sessionId: string; goal: string; summary: string } | null {
  const all = parseSubagentResults(text);
  return all.length ? all[0] : null;
}

/** 子会话首条消息的 <ginno_subagent_brief>：段标签取内容（段名与 spawn_subagent
 *  的参数面一一对应），persona（agent_type 的正文）在标签外，报告格式与输出纪律
 *  在标签内的对应段。解析一律 DOMParser，不再用正则切文本（2026-10-01）。 */
export function parseSubagentBrief(
  text: string,
): {
  goal: string;
  constraints?: string;
  acceptance?: string;
  fork?: boolean;
  extra?: string;
  persona?: string;
  notes?: string;
} | null {
  const doc = parseEnvelope(text);
  if (!doc) return null;
  const brief = doc.getElementsByTagName("ginno_subagent_brief")[0];
  if (!brief) return null;
  const section = (tag: string) =>
    (brief.getElementsByTagName(tag)[0]?.textContent ?? "").trim();
  const goal = section("goal");
  if (!goal) return null;
  const extra = section("other");
  const notes = [section("report_format"), section("output_discipline")]
    .filter(Boolean)
    .join("\n\n");
  // 标签外的前置文本：命中 agent_type 时是类型 persona 正文
  let before = "";
  for (const node of Array.from(brief.parentNode?.childNodes ?? [])) {
    if (node === brief) break;
    before += node.textContent ?? "";
  }
  before = before.trim();
  return {
    goal,
    constraints: section("constraints") || undefined,
    acceptance: section("acceptance") || undefined,
    // "(fork)" is the runtime-side ASCII marker (lang-independent); the
    // Chinese phrase matches checkpoints persisted before English prompts.
    fork: /\(fork\)|并行分支（fork）/.test(`${extra}\n${before}`),
    extra: extra || undefined,
    persona: before || undefined,
    notes: notes || undefined,
  };
}

function workerAttribute(attrs: string, name: string): string {
  const match = new RegExp(String.raw`(?:^|\s)${name}\s*=\s*(?:"([^"]*)"|'([^']*)')`).exec(attrs);
  return decodeEntities(match?.[1] ?? match?.[2] ?? "");
}

/** Worker 协议（worker-protocol-design.md §7）：注入消息里的全部
 *  <ginno_worker_result>（watch 终态回传 / digest）。属性 from=worker 标题、
 *  status=协议状态、kind=digest 标识进度节选；正文是摘要/节选原文。 */
export function parseWorkerResults(
  text: string,
): Array<{
  sessionId: string;
  msgId: string;
  from: string;
  status: string;
  goal: string;
  summary: string;
  digest: boolean;
  viaFile: boolean;
  filePath: string;
}> {
  return Array.from(text.matchAll(/<ginno_worker_result\b([^>]*)>([\s\S]*?)<\/ginno_worker_result>/g),
    ([, attrs, body]) => {
      const attr = (name: string) => workerAttribute(attrs, name);
      return {
        sessionId: attr("session"),
        msgId: attr("msg_id"),
        from: attr("from"),
        status: attr("status"),
        goal: attr("goal"),
        summary: decodeEntities(body).trim(),
        digest: attr("kind") === "digest",
        viaFile: attr("via_file") === "1",
        filePath: attr("file"),
      };
    },
  );
}

/** assign_worker 注入的 <ginno_worker_assign>：worker 会话侧的任务简报
 *  （from=派发方标题、session=派发方 id，段名与工具参数一一对应）。 */
export function parseWorkerAssign(text: string): Omit<WorkerAssignBlock, "kind" | "steerId"> | null {
  const match = /<ginno_worker_assign\b([^>]*)>([\s\S]*?)<\/ginno_worker_assign>/.exec(text);
  if (!match) return null;
  const [, attrs, body] = match;
  const section = (tag: string) => decodeEntities(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`).exec(body)?.[1] ?? "").trim();
  const goal = section("goal");
  if (!goal) return null;
  return {
    fromSessionId: workerAttribute(attrs, "session"),
    from: workerAttribute(attrs, "from"),
    goal,
    constraints: section("constraints") || undefined,
    acceptance: section("acceptance") || undefined,
  };
}

/** Preserve the injection identity when a worker assignment rode a steer. */
export function foldWorkerAssignment(block: Block): Block {
  if (block.kind !== "text" && block.kind !== "steer") return block;
  const task = parseWorkerAssign(block.text);
  if (!task) return block;
  return block.kind === "steer"
    ? { kind: "worker_assign", ...task, steerId: block.steerId ?? null }
    : { kind: "worker_assign", ...task };
}

export function isWorkerAssignment(block: Block): block is WorkerAssignBlock {
  return block.kind === "worker_assign";
}

/** 历史重放用：把持久化的注入消息（HumanMessage 原文）折成结果卡片块，避免原始
 *  XML 标签以用户气泡形式出现；子会话首条 <ginno_subagent_brief> 同样折成简报卡。
 *  合并注入（同一 wake turn 携带多个子代理回传）时一条消息里有多个结果标签——
 *  每个标签一张卡片，标签之间的合并头文字丢弃。解析一律走 DOMParser。 */
export function foldSubagentResultBlocks(blocks: Block[]): Block[] {
  const out: Block[] = [];
  for (const b of blocks) {
    if (b.kind === "steer") {
      // 运行中注入（steer.absorbed 吸收落库）的重放对齐：注入带若携带协议
      // 信封（服务端直接 steer_enqueue 的机器注入——worker digest/result/
      // assign、子代理回传、清单状态），折成卡片与 wake/简报路径一致；
      // 系统递归预警（steer_id 前缀，模型侧指令）整段隐藏，不以用户注入带
      // 外显（与 live steer.absorbed 分支同判据）。普通用户/渠道/团队
      // steer 原样保留（含附件）。
      if (typeof b.steerId === "string" && b.steerId.startsWith("recursion-warn-")) {
        continue;
      }
      const assignment = foldWorkerAssignment(b);
      if (assignment !== b) {
        out.push(assignment);
        continue;
      }
      const inner = foldSubagentResultBlocks([
        { kind: "text", text: b.text || "" },
      ]).filter((fb) => fb.kind !== "text");
      if (inner.length) {
        out.push(...inner);
        continue;
      }
      out.push(b);
      continue;
    }
    if (b.kind !== "text") {
      out.push(b);
      continue;
    }
    const returns = parseReturnCards(b.text);
    if (returns.length) {
      out.push(...returns);
      continue;
    }
    const brief = parseSubagentBrief(b.text);
    if (brief) {
      out.push({ kind: "subagent_brief", ...brief });
      continue;
    }
    // worker 协议信封（worker-protocol-design §7）：员工任务简报。
    const assignment = foldWorkerAssignment(b);
    if (assignment !== b) {
      out.push(assignment);
      continue;
    }
    // 旧版委托注入（2026-10-05 信封化之前落库的）：裸机器头 + delegation=
    // 溯源行的 HumanMessage——同样折成结果卡（sessionId 取溯源行），重载后
    // 不再以原始文本气泡出现。goal 无从恢复，卡片标题退回 backend。
    const rawDel = parseDelegation(b.text);
    if (rawDel?.sid) {
      // 展示层去掉机器头/delegation= 行/--- output --- 分隔线;错误态把
      // [diagnostic] 提为首行警示(原始 b.text 保留给解析,不进卡片)。
      let summary = b.text
        .replace(/^\[delegate[^\]]*\]\n?/, "")
        .replace(/^delegation=[0-9a-f]+\n?/m, "")
        .replace(/^--- output ---\n?/m, "")
        .replace(/^\[diagnostic\] (.+)$/m, "⚠️ $1")
        .trim();
      if (rawDel.stop === "error" && !summary.startsWith("⚠️")) {
        summary = "⚠️ " + (summary || "delegation failed");
      }
      out.push({
        kind: "subagent_result",
        sessionId: rawDel.sid,
        summary: summary || b.text,
      });
      continue;
    }
    out.push(b);
  }
  return out;
}

// A worker session can send a series of digests and a separate terminal result.
// Older envelopes lack a message ID; only identical legacy reports are replays.
function resultKey(block: Block): string | undefined {
  if (block.kind === "worker_assign" && block.steerId) return JSON.stringify([block.kind, block.steerId]);
  if (block.kind === "worker_result") {
    if (block.msgId) return JSON.stringify([block.kind, block.sessionId, block.msgId]);
    if (block.sessionId) {
      return JSON.stringify([
        block.kind, block.sessionId, block.digest, block.status, block.summary, block.filePath,
      ]);
    }
  }
  if (block.kind === "subagent_result" && block.sessionId) {
    return JSON.stringify([block.kind, block.sessionId]);
  }
}

export function omitRepeatedCollaborationBlocks(blocks: Block[], existing: Block[]): Block[] {
  const seen = new Set(existing.map(resultKey));
  return blocks.filter((block) => {
    const key = resultKey(block);
    if (!key) return true;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
