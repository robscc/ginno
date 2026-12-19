// rememberMessage 纯逻辑单测（契约 docs/memory-p1/contract.md §4.3/§5/§6）。
// 断言尽量确定性：请求体字段、调用次数、去重结果、错误 key 映射。

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CaptureResult, FactStatus, Proposal } from "@/lib/api/memoryP1";
import * as memoryP1 from "@/lib/api/memoryP1";
import {
  addRememberedTurn,
  buildUserIdByTurn,
  canRememberMessage,
  derivePolicy,
  analyzeFeedbackOf,
  automaticReviewKey,
  buildAnalyzeSessionBody,
  errorKeyOf,
  feedbackFor,
  markForEvent,
  hindsightWriteAllowed,
  isOwnRequest,
  markOwnRequest,
  modeFromStatus,
  newRequestId,
  buildCaptureBody,
  needsTargetChoice,
  reduceRemember,
  rememberBlocker,
  rememberCommand,
  REMEMBER_IDLE,
  resolveRememberClient,
  selectedExcerpt,
  setRememberClientForTests,
  shouldMarkRemembered,
  turnKeyOf,
  SETTINGS_MEMORY_PATH,
} from "./rememberMessage";

const base = { hasClient: true, agentId: "alfred", sessionType: "main", memoryMode: "native", text: "你好" };

beforeEach(() => setRememberClientForTests(null));
afterEach(() => setRememberClientForTests(null));

describe("resolveRememberClient — 只认 panel 组的共享客户端，不自带实现", () => {
  it("共享客户端已合入：真实 memoryP1 解析出 capture / status / distill 三个函数；没有 window 级注入口", () => {
    const real = resolveRememberClient(memoryP1 as unknown as Record<string, unknown>);
    expect(real?.captureFromMessage).toBe(memoryP1.captureFromMessage);
    expect(typeof real?.getFactStatus).toBe("function");
    expect(typeof real?.distillHistory).toBe("function");
    expect((globalThis as { __ginnoRememberClient?: unknown }).__ginnoRememberClient).toBeUndefined();
    expect(rememberMessageSource().includes("__ginnoRememberClient")).toBe(false);
    expect(rememberMessageSource().includes("setRememberClientForTests(client: RememberClient | null)")).toBe(true);  // 仅测试缝保留
  });
  it("模块没有 captureFromMessage 时为 null（运行时缺路由）", () => {
    expect(resolveRememberClient({} as Record<string, unknown>)).toBeNull();
    expect(resolveRememberClient({ getFactStatus: vi.fn() })).toBeNull();
  });
  it("有 captureFromMessage 即可用；getFactStatus 可缺省", () => {
    const captureFromMessage = vi.fn();
    const client = resolveRememberClient({ captureFromMessage, unrelated: 1 });
    expect(client?.captureFromMessage).toBe(captureFromMessage);
    expect(client?.getFactStatus).toBeUndefined();
    const withStatus = resolveRememberClient({ captureFromMessage, getFactStatus: vi.fn() });
    expect(typeof withStatus?.getFactStatus).toBe("function");
  });
});

describe("rememberBlocker — 权限 / 禁用判定顺序", () => {
  it("可用", () => expect(rememberBlocker(base)).toBe(""));
  it("团队会话优先于其它原因（不泄露是否配置了客户端）", () => {
    expect(rememberBlocker({ ...base, sessionType: "team", hasClient: false, agentId: null })).toBe("not_personal");
    expect(rememberBlocker({ ...base, sessionType: "team-member" })).toBe("not_personal");
  });
  it("契约里的个人类型都可记", () => {
    for (const t of ["main", "subagent", "scheduled", "channel", "delegation"]) {
      expect(rememberBlocker({ ...base, sessionType: t })).toBe("");
    }
  });
  it("客户端未合入 / 未绑定 agent / 会话记忆关闭 / 无文本", () => {
    expect(rememberBlocker({ ...base, hasClient: false })).toBe("unavailable");
    expect(rememberBlocker({ ...base, agentId: null })).toBe("no_agent");
    expect(rememberBlocker({ ...base, memoryMode: "off" })).toBe("memory_off");
    expect(rememberBlocker({ ...base, text: "  " })).toBe("empty");
  });
  it("hindsight 模式不阻断（走落点选择）", () => expect(rememberBlocker({ ...base, memoryMode: "hindsight" })).toBe(""));
});

describe("实际采集模式与 Hindsight 写入预判", () => {
  it("modeFromStatus 只认三个值", () => {
    expect(modeFromStatus({ policy: { capture_mode: "auto-save" } } as unknown as FactStatus)).toBe("auto-save");
    expect(modeFromStatus({ policy: { capture_mode: "review" } } as unknown as FactStatus)).toBe("review");
    expect(modeFromStatus(null)).toBe("unknown");
    expect(modeFromStatus({ policy: { capture_mode: "weird" } } as unknown as FactStatus)).toBe("unknown");
  });
  it("hindsight_write：面板状态优先，缺省退回 agent 策略，都没有为 null", () => {
    // FactStatus.policy = EffectivePolicy，hindsight_write 在 EffectivePolicy.policy 里（契约 §3.1）
    expect(hindsightWriteAllowed({ policy: { policy: { hindsight_write: false } } } as unknown as FactStatus, { hindsight_write: true })).toBe(false);
    expect(hindsightWriteAllowed({ policy: { capture_mode: "review" } } as unknown as FactStatus, { hindsight_write: true })).toBe(true);
    expect(hindsightWriteAllowed(null, { hindsight_write: true })).toBe(true);
    expect(hindsightWriteAllowed({}, {})).toBeNull();
  });
  it("derivePolicy 合并两者", () => {
    expect(derivePolicy({ policy: { capture_mode: "review", policy: { hindsight_write: false } } } as unknown as FactStatus, null))
      .toEqual({ mode: "review", hindsightWrite: false });
    expect(derivePolicy(null, { hindsight_write: true })).toEqual({ mode: "unknown", hindsightWrite: true });
  });
});

describe("selectedExcerpt / rememberCommand — 选区与 /remember 命令", () => {
  const nodeIn = {} as Node;
  const nodeOut = {} as Node;
  const row = { contains: (n: Node) => n === nodeIn } as unknown as ParentNode;
  it("选区必须两端都在行内且非折叠", () => {
    expect(selectedExcerpt(row, { toString: () => "x", anchorNode: nodeIn, focusNode: nodeIn, isCollapsed: true })).toBeUndefined();
    expect(selectedExcerpt(row, { toString: () => "x", anchorNode: nodeIn, focusNode: nodeOut, isCollapsed: false })).toBeUndefined();
    expect(selectedExcerpt(row, { toString: () => "  a \n b ", anchorNode: nodeIn, focusNode: nodeIn, isCollapsed: false })).toBe("a b");
    expect(selectedExcerpt(null, null)).toBeUndefined();
  });
  it("excerpt 截到 280 字", () => {
    const long = "字".repeat(400);
    expect(selectedExcerpt(row, { toString: () => long, anchorNode: nodeIn, focusNode: nodeIn, isCollapsed: false })?.length).toBe(280);
  });
  it("rememberCommand：选区优先，否则整条消息；空白折叠；空文本为 null", () => {
    expect(rememberCommand(" 用 Go ", "整条消息")).toBe("/remember 用 Go");
    expect(rememberCommand(undefined, "第一行\n第二行")).toBe("/remember 第一行 第二行");
    expect(rememberCommand(undefined, "x".repeat(500))?.length).toBe("/remember ".length + 280);
    expect(rememberCommand("  ", "")).toBeNull();
  });
});

describe("feedbackFor — toast 以 HTTP 结果为准", () => {
  const proposal = (kind: "new" | "duplicate" | "conflict" | "correction") => ({ kind, text: "" }) as unknown as Proposal;
  it("直写 → savedAgent，不带设置入口", () => {
    expect(feedbackFor({ result: { ok: true, target: "agent", entry: {} as never, request_id: "r" }, mode: "review" }))
      .toEqual({ key: "savedAgent", settings: false });
  });
  it("先审 → sentReview 带数量；fallback 标明是策略降级并给设置入口", () => {
    expect(feedbackFor({ result: { ok: true, target: "review", proposals: [proposal("new"), proposal("new")], fallback: false, request_id: "r" }, mode: "review" }))
      .toEqual({ key: "sentReview", count: 2, settings: false });
    expect(feedbackFor({ result: { ok: true, target: "review", proposals: [proposal("new")], fallback: true, request_id: "r" }, mode: "review" }))
      .toEqual({ key: "sentReviewFallback", count: 1, settings: true });
  });
  it("冲突/纠正 → needConfirm（必须人工审核），数量只数冲突类", () => {
    expect(feedbackFor({ result: { ok: true, target: "review", proposals: [proposal("new"), proposal("conflict"), proposal("correction")], fallback: false, request_id: "r" }, mode: "auto-save" }))
      .toEqual({ key: "needConfirm", count: 2, settings: true });
  });
  it("模型不可用时明确提示分析失败", () => {
    expect(feedbackFor({ result: { ok: true, target: "review", proposals: [], skipped: "model_unavailable",
      fallback: false, request_id: "r" }, mode: "review" }).key).toBe("analyzeFailed");
  });
  it("只有 duplicate → nothingNew；空 → nothingExtracted", () => {
    expect(feedbackFor({ result: { ok: true, target: "review", proposals: [proposal("duplicate")], fallback: false, request_id: "r" }, mode: "review" }).key).toBe("nothingNew");
    expect(feedbackFor({ result: { ok: true, target: "review", proposals: [], fallback: false, request_id: "r" }, mode: "auto-save" })).toEqual({ key: "nothingExtracted", settings: false });
    expect(feedbackFor({ result: { ok: true, target: "review", proposals: [], fallback: false, request_id: "r" }, mode: "review" }).settings).toBe(true);
  });
  it("反馈里绝不携带正文/摘录", () => {
    const fb = feedbackFor({ result: { ok: true, target: "review", proposals: [{ ...proposal("new"), text: "SECRET" }], fallback: false, request_id: "r" }, mode: "review" });
    expect(JSON.stringify(fb)).not.toContain("SECRET");
  });
});

describe("errorKeyOf — 错误码映射", () => {
  it("MemoryP1Error{code} / FastAPI detail 包裹 / ApiError 都归一到同一 key", () => {
    expect(errorKeyOf({ code: "capture_off" })).toBe("capture_off");
    expect(errorKeyOf({ status: 409, body: { detail: { code: "hindsight_choose_target" } } })).toBe("hindsight_choose_target");
    expect(errorKeyOf({ detail: { code: "excerpt_mismatch" } })).toBe("excerpt_mismatch");
  });
  it("扁平错误体 {body:{code}}（runtime 把 dict detail 原样展开）与未知码并存时只认已知码", () => {
    expect(errorKeyOf({ status: 403, code: "http_error", body: { code: "capture_off", message: "off" } })).toBe("capture_off");
    expect(errorKeyOf({ body: { code: "not_a_code", detail: "x" } })).toBe("other");
    expect(errorKeyOf({ body: { detail: { code: "invalid_action" } } })).toBe("other");  // 不在聊天错误表里 → other
    expect(errorKeyOf({ code: 500, body: { code: "empty_selection" } })).toBe("empty_selection");
  });
  it("网络异常与未知 → network / other；不把任意字符串当错误码", () => {
    expect(errorKeyOf(new TypeError("fetch failed"))).toBe("network");
    expect(errorKeyOf({ code: "not_a_code" })).toBe("other");
    expect(errorKeyOf(null)).toBe("other");
  });
});

describe("needsTargetChoice / buildCaptureBody — 请求契约", () => {
  it("hindsight 会话首次点击先选落点；显式选原生后直接发", () => {
    expect(needsTargetChoice("hindsight", false)).toBe(true);
    expect(needsTargetChoice("hindsight", true)).toBe(false);
    expect(needsTargetChoice("native", false)).toBe(false);
    expect(needsTargetChoice(undefined, false)).toBe(false);
  });
  it("请求体只含定位参数：无选区不带 excerpt，非原生确认不带 native_confirm，不带正文", () => {
    const plain = buildCaptureBody({ sessionId: "s1", turnId: "u1", role: "user", nativeConfirm: false, requestId: "rc_1" });
    expect(plain).toEqual({ session_id: "s1", turn_id: "u1", role: "user", request_id: "rc_1" });
    expect("text" in plain).toBe(false);
    const full = buildCaptureBody({ sessionId: "s1", turnId: "u1", role: "assistant", excerpt: "片段", nativeConfirm: true, requestId: "rc_2" });
    expect(full).toEqual({ session_id: "s1", turn_id: "u1", role: "assistant", excerpt: "片段", native_confirm: true, request_id: "rc_2" });
  });
});

describe("reduceRemember — 状态机", () => {
  it("start → succeeded 保留 requestId / turnId；cancelChoose 回 idle", () => {
    const busy = reduceRemember(REMEMBER_IDLE, { type: "start", requestId: "r1", turnId: "t1" });
    expect(busy).toEqual({ phase: "busy", requestId: "r1", turnId: "t1", feedback: null, error: null });
    const done = reduceRemember(busy, { type: "succeeded", feedback: { key: "savedAgent", settings: false } });
    expect(done.phase).toBe("done");
    expect(done.turnId).toBe("t1");
    const choose = reduceRemember(REMEMBER_IDLE, { type: "choose", requestId: "r2", turnId: "t2" });
    expect(choose.phase).toBe("choose");
    expect(reduceRemember(choose, { type: "cancelChoose" })).toEqual(REMEMBER_IDLE);
  });
  it("失败态带稳定错误 key", () => {
    const failed = reduceRemember(REMEMBER_IDLE, { type: "failed", error: "capture_off" });
    expect(failed).toMatchObject({ phase: "error", error: "capture_off" });
  });
});

function rememberMessageSource(): string {
  // 源码级守卫：临时注入口已移除（e2e 一律走真实共享客户端）
  return readSource();
}

import { readFileSync } from "node:fs";
import { join } from "node:path";
function readSource(): string {
  return readFileSync(join(process.cwd(), "src/components/chat/stream/rememberMessage.ts"), "utf8");
}

describe("markForEvent — 自动变更通知同时处理 capture 与 propose", () => {
  const saved = { action: "capture", draft: false, entry_id: "e1", proposal_id: null, session_id: "s1", turn_id: "t1", request_id: "r1" };
  it("capture 已落条目 → saved；capture 进待审（draft + proposal）→ pending", () => {
    expect(markForEvent(saved, "s1", null)).toEqual({ turnId: "t1", kind: "saved" });
    expect(markForEvent({ ...saved, draft: true, entry_id: null, proposal_id: "p1" }, "s1", null)).toEqual({ turnId: "t1", kind: "pending" });
  });
  it("propose（自动提炼 / 别的窗口）能定位到本会话回合 → pending；定位不到 → null", () => {
    expect(markForEvent({ ...saved, action: "propose", entry_id: null, proposal_id: "p9" }, "s1", null)).toEqual({ turnId: "t1", kind: "pending" });
    expect(markForEvent({ ...saved, action: "propose", entry_id: null, proposal_id: "p9", turn_id: null }, "s1", null)).toBeNull();
    expect(markForEvent({ ...saved, action: "propose", entry_id: null, proposal_id: null }, "s1", null)).toBeNull();
    expect(markForEvent({ ...saved, action: "propose" }, "s2", null)).toBeNull();
  });
  it("review / reject / accept 等不涉及具体回合语义的动作不标记", () => {
    for (const action of ["accept", "reject", "merge", "supersede", "archive", "restore"]) {
      expect(markForEvent({ ...saved, action, proposal_id: "p1" }, "s1", null)).toBeNull();
    }
  });
  it("自己发的请求不重复标记", () => {
    markOwnRequest("mine-2");
    expect(markForEvent({ ...saved, request_id: "mine-2" }, "s1", null)).toBeNull();
    expect(markForEvent({ ...saved, request_id: "x" }, "s1", "x")).toBeNull();
  });
});

describe("立即分析当前会话 — 请求体与结果提示", () => {
  it("请求体：trigger=history、只含当前会话、带 request_id", () => {
    expect(buildAnalyzeSessionBody("s 1", "rc_abc")).toEqual({ trigger: "history", session_ids: ["s 1"], request_id: "rc_abc" });
  });
  it("结果提示：进待审条数 / 没有提炼出内容 / 模型不可用不算完成", () => {
    expect(analyzeFeedbackOf({ proposals: [{ kind: "new" }, { kind: "conflict" }, { kind: "duplicate" }], skipped: "" }))
      .toEqual({ key: "analyzeDone", count: 2, skippedSessions: 0 });
    expect(analyzeFeedbackOf({ proposals: [], skipped: "nothing_extracted" })).toMatchObject({ key: "analyzeNothing", count: 0 });
    expect(analyzeFeedbackOf({ proposals: [], skipped: "model_unavailable" })).toMatchObject({ key: "analyzeFailed", count: 0 });
    expect(analyzeFeedbackOf({ proposals: [], skipped: "too_few_samples" }).key).toBe("analyzeFailed");
    expect(analyzeFeedbackOf({ proposals: [{ kind: "new" }], skipped: "", skipped_session_ids: ["s2"] }).skippedSessions).toBe(1);
  });
});

describe("shouldMarkRemembered — 事件只打内联标记，自己的请求不重复", () => {
  const ev = { action: "capture", draft: false, entry_id: "e1", session_id: "s1", turn_id: "t1", request_id: "r1" };
  it("满足 action/会话/非自己 → 返回回合键", () => {
    expect(shouldMarkRemembered(ev, "s1", null)).toBe("t1");
  });
  it("待审和无落库条目的事件不能标记已记住", () => {
    expect(shouldMarkRemembered({ ...ev, draft: true, entry_id: null, proposal_id: "p1" }, "s1", null)).toBeNull();
    expect(shouldMarkRemembered({ ...ev, entry_id: null }, "s1", null)).toBeNull();
  });
  it("非 capture 动作 / 别的会话 / 无 turn_id → 不标记", () => {
    expect(shouldMarkRemembered({ ...ev, action: "propose" }, "s1", null)).toBeNull();
    expect(shouldMarkRemembered(ev, "s2", null)).toBeNull();
    expect(shouldMarkRemembered(ev, null, null)).toBeNull();
    expect(shouldMarkRemembered({ ...ev, turn_id: null }, "s1", null)).toBeNull();
  });
  it("request_id 是自己发的 → 不重复（toast 已以 HTTP 结果弹过）", () => {
    markOwnRequest("mine");
    expect(shouldMarkRemembered({ ...ev, request_id: "mine" }, "s1", null)).toBeNull();
    expect(shouldMarkRemembered(ev, "s1", "r1")).toBeNull();
    expect(isOwnRequest("mine")).toBe(true);
    expect(isOwnRequest("other")).toBe(false);
  });
  it("addRememberedTurn 幂等：已有回合返回同一引用（不触发重渲染）", () => {
    const a = new Set<string>();
    const b = addRememberedTurn(a, "t1");
    expect([...b]).toEqual(["t1"]);
    expect(addRememberedTurn(b, "t1")).toBe(b);
    expect(a.size).toBe(0);
  });
});

describe("turnKeyOf / buildUserIdByTurn — 回源到用户行 id", () => {
  const messages = [
    { id: "u1", turnId: "u1", role: "user" },
    { id: "a1", turnId: "u1", role: "assistant" },
    { id: "a2", turnId: "u1", role: "assistant" },
    { id: "a3", turnId: "u2", role: "assistant" },
  ];
  const map = buildUserIdByTurn(messages);
  it("助手行映射到所属回合的用户行 id；找不到用户行时退回 turnId", () => {
    expect(turnKeyOf(messages[1], map)).toBe("u1");
    expect(turnKeyOf(messages[2], map)).toBe("u1");
    expect(turnKeyOf(messages[3], map)).toBe("u2");
    expect(turnKeyOf({ id: "a9", role: "assistant" }, map)).toBeNull();
  });
  it("用户行 = turnId ?? id", () => {
    expect(turnKeyOf({ id: "live", turnId: "turn-x", role: "user" }, map)).toBe("turn-x");
    expect(turnKeyOf({ id: "only-id", role: "user" }, map)).toBe("only-id");
  });
});

describe("canRememberMessage", () => {
  it("系统行 / 发送中 / 失败 / 直播中不出按钮", () => {
    expect(canRememberMessage({ id: "1", role: "system" }, null)).toBe(false);
    expect(canRememberMessage({ id: "1", role: "user", status: "sending" }, null)).toBe(false);
    expect(canRememberMessage({ id: "1", role: "assistant", failed: true }, null)).toBe(false);
    expect(canRememberMessage({ id: "live", role: "assistant" }, "live")).toBe(false);
    expect(canRememberMessage({ id: "a", role: "assistant" }, "live")).toBe(true);
    expect(canRememberMessage({ id: "u", role: "user" }, null)).toBe(true);
  });
});

describe("newRequestId / SETTINGS_MEMORY_PATH", () => {
  it("request_id 带 rc_ 前缀且唯一（服务端原样回显到事件）", () => {
    const a = newRequestId();
    expect(a.startsWith("rc_")).toBe(true);
    expect(newRequestId()).not.toBe(a);
  });
  it("设置深链按 agent 编码", () => {
    expect(SETTINGS_MEMORY_PATH("dev")).toBe("/settings/agents/memory?agent=dev");
    expect(SETTINGS_MEMORY_PATH("a b")).toBe("/settings/agents/memory?agent=a%20b");
  });
});


it("自动提炼只通知对应智能体，排除手动请求和已定位事件", () => {
  const ev = { action: "propose", draft: true, proposal_id: "p1", agent_id: "dev" };
  expect(automaticReviewKey(ev, "dev")).toBe("memory-review:dev:p1");
  expect(automaticReviewKey(ev, "other")).toBeNull();
  expect(automaticReviewKey({ ...ev, request_id: "own" }, "dev")).toBeNull();
  expect(automaticReviewKey({ ...ev, turn_id: "visible" }, "dev")).toBeNull();
  expect(automaticReviewKey({ ...ev, draft: false }, "dev")).toBeNull();
});
