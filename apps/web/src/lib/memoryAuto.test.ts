/**
 * 全自动记忆（2026-12-19）前端纯逻辑：
 * - 一个开关 = 一次 PUT 两字段（capture / write_target），其余策略键不随请求走；
 * - 撤销请求体只有 request_id，错误体解包为 MemoryP1Error；
 * - 「显示真实模式」：开关状态 vs 服务端 effective_policy；
 * - 变更记录：后台自动 vs 手动、是否可撤销；
 * - 聊天通知：简短（只有条数）、跨会话按 (agent, run) 去重、别的智能体隔离。
 * fetch 全程打桩。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const fetchMock = vi.fn();
beforeEach(() => { fetchMock.mockReset(); vi.stubGlobal("fetch", fetchMock); });
afterEach(() => { vi.unstubAllGlobals(); });

import type { MemoryPolicy } from "./api/agentMemory";
import { saveMemoryPolicyFields } from "./api/agentMemory";
import { MemoryP1Error, undoAutoSaved, type ChangeRecord, type FactStatus } from "./api/memoryP1";
import {
  AUTO_MEMORY_OFF, AUTO_MEMORY_ON, autoEffective, autoMemoryFields, autoSavedNoticeKey, autoSavedNoticeKeyText,
  canUndoAutoSaved, changeAutoSavedText, changeOriginLabel, claimAutoSavedNotice, isAutoMemoryOn, isAutoTrigger,
  newUndoRequestId, triggerLabel,
} from "./memoryP1Panel";

const ok = <T>(body: T) => ({ ok: true, status: 200, json: async () => body }) as unknown as Response;
const fail = (status: number, body: unknown) => ({ ok: false, status, json: async () => body }) as unknown as Response;
const lastCall = () => fetchMock.mock.calls.at(-1) as [string, RequestInit];
const bodyOf = (init: RequestInit) => JSON.parse(String(init.body));

const legacy: MemoryPolicy = {
  read_private: true, read_global: false, capture: "auto", write_target: "review", team_private: true, hindsight_write: true,
};

const statusWith = (over: Partial<FactStatus["policy"]>): FactStatus => ({
  ok: true, agent_id: "dev", revision: 1,
  counts: { effective: 0, by_kind: { fact: 0, preference: 0, constraint: 0, decision: 0, correction: 0 }, superseded: 0, conflict: 0, archived: 0, pending_proposals: 0, pool_entries: 0 },
  reasons: [], last_distilled_at: null, last_distill_trigger: null,
  idle: { enabled: false, minutes: 30, due: false, last_activity_at: null, due_at: null, blocked: "disabled" },
  hindsight: { auto_write: false, state: "missing", bank: null },
  policy: {
    capture_mode: "auto-save", blocker: "", reason: "", policy: { capture: "auto-save", write_target: "agent", hindsight_write: false },
    global_capture: true, auto_distill_pool: true, pool_threshold: 30, ...over,
  },
  contract: { version: 1, fact_kinds: [], fact_states: [], proposal_kinds: [], proposal_actions: [], triggers: [], auto_triggers: [], ineffective_reasons: [], change_actions: [],
    limits: { max_sources_per_entry: 4, max_history_sessions_per_run: 20, max_history_turns_per_session: 200, min_auto_samples: 3 } },
});

const change = (over: Partial<ChangeRecord>): ChangeRecord => ({
  id: "chg1", agent_id: "dev", at: 1, action: "auto_saved", entry_id: "e1", proposal_id: null, session_id: null, detail: "", request_id: null,
  trigger: "automatic", run_id: "run1", entry_ids: ["e1", "e2"], saved_count: 2, pending_count: 1, undo_of: null, ...over,
});

describe("开关 = 一次 PUT 两字段", () => {
  it("autoMemoryFields 只含 capture / write_target；开 = auto-save × agent，关 = auto × review", () => {
    expect(autoMemoryFields(true)).toEqual({ capture: "auto-save", write_target: "agent" });
    expect(autoMemoryFields(false)).toEqual({ capture: "auto", write_target: "review" });
    expect(Object.keys(autoMemoryFields(true)).sort()).toEqual(["capture", "write_target"]);
    expect(AUTO_MEMORY_ON.write_target).toBe("agent");
    expect(AUTO_MEMORY_OFF.write_target).toBe("review");
  });
  it("isAutoMemoryOn：两字段同时满足才算开；auto-save × review（老用户被降级）与 off / review 都是关", () => {
    expect(isAutoMemoryOn(legacy)).toBe(false);
    expect(isAutoMemoryOn({ ...legacy, capture: "auto-save", write_target: "agent" })).toBe(true);
    expect(isAutoMemoryOn({ ...legacy, capture: "auto-save" })).toBe(false);
    expect(isAutoMemoryOn({ ...legacy, capture: "off", write_target: "agent" })).toBe(false);
    expect(isAutoMemoryOn({ ...legacy, capture: "review" })).toBe(false);
    expect(isAutoMemoryOn(null)).toBe(false);
  });
  it("记忆边界沿用读取时的智能体版本，冲突不重试也不改写草稿", async () => {
    const fields = Object.freeze({read_global:true});
    fetchMock.mockResolvedValueOnce(fail(409, {code:"AGENT_REVISION_CONFLICT", current_revision:10}));
    await expect(saveMemoryPolicyFields("dev", fields, 0)).rejects.toMatchObject({status:409, currentRevision:10});
    expect(bodyOf(lastCall()[1])).toEqual({memory_policy:fields, expected_revision:0});
    await expect(saveMemoryPolicyFields("dev", fields, NaN)).rejects.toThrow("Missing agent revision");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
  it("saveMemoryPolicyFields：PUT /api/agents/{id}，带智能体版本和两个策略字段；ok:false → ApiError(422)", async () => {
    fetchMock.mockResolvedValueOnce(ok({ ok: true, agent: { id: "dev" } }));
    expect(await saveMemoryPolicyFields("dev", autoMemoryFields(true), 7)).toEqual({ id: "dev" });
    const [url, init] = lastCall();
    expect([url, init.method]).toEqual(["http://127.0.0.1:8787/api/agents/dev", "PUT"]);
    expect(bodyOf(init)).toEqual({ expected_revision: 7, memory_policy: { capture: "auto-save", write_target: "agent" } });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    fetchMock.mockResolvedValueOnce(fail(422, { ok: false, error: "memory_policy.capture must be one of ..." }));
    await expect(saveMemoryPolicyFields("dev", autoMemoryFields(false), 8)).rejects.toMatchObject({ status: 422 });
    expect(bodyOf(lastCall()[1])).toEqual({ expected_revision: 8, memory_policy: { capture: "auto", write_target: "review" } });
  });
});

describe("显示真实模式与生效限制", () => {
  it("开关开着且真实模式是 auto-save → 一致，无阻断文案", () => {
    const e = autoEffective(statusWith({}), "zh");
    expect(e).toMatchObject({ mode: "auto-save", blocker: "", mismatch: false, modeText: "自动保存" });
    expect(autoEffective(statusWith({}), "en").modeText).toBe("Auto-save");
  });
  it("开关开着但被全局开关 / 归档压低 → mismatch，给出阻断原因（开关 ≠ 实际）", () => {
    const e = autoEffective(statusWith({ capture_mode: "off", blocker: "global_capture_off" }), "zh");
    expect(e.mismatch).toBe(true);
    expect(e.blockerText).toBe("全局记忆设置里的总开关已关闭");
    expect(autoEffective(statusWith({ capture_mode: "off", blocker: "agent_archived" }), "en").blockerText).toBe("This agent is archived");
  });
  it("write_target=review 把 auto-save 降为先审 → mismatch + 降级原因", () => {
    const e = autoEffective(statusWith({ capture_mode: "review", blocker: "write_target_review", policy: { capture: "auto-save", write_target: "review", hindsight_write: false } }), "zh");
    expect(e).toMatchObject({ mode: "review", mismatch: true, blocker: "write_target_review" });
    expect(e.modeText).toBe("先审后存");
  });
  it("老用户的先审 / 仅显式 / 关闭：开关为关，真实模式照实显示（仅显式有专门文案）", () => {
    const review = statusWith({ capture_mode: "review", policy: { capture: "review", write_target: "review", hindsight_write: false } });
    expect(autoEffective(review, "zh")).toMatchObject({ mode: "review", mismatch: true, modeText: "仅显式记住" });
    expect(autoEffective(review, "en").modeText).toBe("Explicit requests only");
    const off = statusWith({ capture_mode: "off", blocker: "policy_capture_off", policy: { capture: "off", write_target: "agent", hindsight_write: false } });
    expect(autoEffective(off, "zh")).toMatchObject({ mode: "off", mismatch: true, blockerText: "记忆边界里「自动采集对话」设为不采集" });
  });
  it("没有状态（未加载）→ 不崩，mode off + mismatch", () => {
    expect(autoEffective(null, "zh")).toMatchObject({ mode: "off", mismatch: true, modeText: "", blockerText: "" });
    expect(autoEffective(undefined, "en").mode).toBe("off");
  });
});

describe("变更记录：后台自动 vs 手动，可撤销", () => {
  it("changeOriginLabel：只给全自动落库 / 撤销记录贴「后台自动」；手动与其它记录不贴、不猜", () => {
    expect(changeOriginLabel(change({}), "zh")).toBe("后台自动");
    expect(changeOriginLabel(change({ action: "undo_auto_saved" }), "en")).toBe("Background automatic");
    expect(changeOriginLabel(change({ action: "auto_saved", trigger: "" }), "zh")).toBe("后台自动");
    expect(changeOriginLabel(change({ action: "distill", trigger: "" }), "zh")).toBe("");
    expect(changeOriginLabel(change({ action: "propose", trigger: "" }), "zh")).toBe("");
    expect(changeOriginLabel(change({ action: "capture", trigger: "" }), "en")).toBe("");
  });
  it("changeAutoSavedText：一条记录 = 一个条目（服务端 saved_count 恒 1）；兼容早期整批记录的写法", () => {
    expect(changeAutoSavedText(change({ saved_count: 1, pending_count: 0 }), "zh")).toBe("后台自动保存的记忆");
    expect(changeAutoSavedText(change({ saved_count: 1, pending_count: 0 }), "en")).toBe("Saved by background auto-save");
    expect(changeAutoSavedText(change({ saved_count: undefined, pending_count: undefined }), "zh")).toBe("后台自动保存的记忆");
    expect(changeAutoSavedText(change({ saved_count: 2, pending_count: 1 }), "zh")).toBe("后台自动保存 2 条 · 待审 1");
    expect(changeAutoSavedText(change({ saved_count: 3, pending_count: 0 }), "en")).toBe("Background auto-save: 3 saved · 0 pending");
  });
  it("canUndoAutoSaved：有落库条目且没有撤销记录才可撤销；撤销记录 / 手动记录 / 空条目不可", () => {
    const c = change({});
    expect(canUndoAutoSaved(c, [c])).toBe(true);
    const undone = change({ id: "chg2", action: "undo_auto_saved", undo_of: "chg1", entry_ids: ["e1"] });
    expect(canUndoAutoSaved(c, [c, undone])).toBe(false);
    expect(canUndoAutoSaved(change({ entry_ids: [] }), [])).toBe(true);   // 升级前记录没有 entry_ids：只要有 entry_id 仍可撤销
    expect(canUndoAutoSaved(change({ entry_ids: [], entry_id: null }), [])).toBe(false);
    expect(canUndoAutoSaved(change({ action: "capture", entry_ids: ["e1"] }), [])).toBe(false);
  });
  it("triggerLabel / isAutoTrigger：后台自动 = 空闲 / 归档；聊天 / 历史 / 手动池 = 手动", () => {
    expect(triggerLabel("automatic", "zh")).toBe("后台自动");
    expect(triggerLabel("idle", "en")).toBe("Idle auto-distill");
    expect(triggerLabel("", "zh")).toBe("");
    expect(triggerLabel(null, "zh")).toBe("");
    expect([true, true, false, false, false, false]).toEqual((["idle", "archive", "pool", "chat", "history", "automatic"] as const).map((t) => isAutoTrigger(t)));
    expect(isAutoTrigger("")).toBe(false);
  });
});

describe("undoAutoSaved 客户端", () => {
  it("POST …/memory/changes/{id}/undo，body 只有 request_id；返回 removed / restored / reused（服务端唯一撤销路由的形状）", async () => {
    fetchMock.mockResolvedValueOnce(ok({ ok: true, change_id: "chg9", undo_of: "chg1", removed: ["e1"], restored: [], skipped: [], reused: false, action: "deleted", entry: null }));
    const r = await undoAutoSaved("dev", "chg 1", "undo_abc");
    const [url, init] = lastCall();
    expect([url, init.method]).toEqual(["http://127.0.0.1:8787/api/agents/dev/memory/changes/chg%201/undo", "POST"]);
    expect(bodyOf(init)).toEqual({ request_id: "undo_abc" });
    expect(r).toMatchObject({ removed: ["e1"], restored: [], skipped: [], reused: false, undo_of: "chg1", action: "deleted", entry: null });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // 自动纠正的撤销 = 正文还原；幂等重放 = reused / none
    fetchMock.mockResolvedValueOnce(ok({ ok: true, change_id: "chg10", undo_of: "chg1", removed: [], restored: ["e1"], skipped: [], reused: false, action: "restored", entry: { id: "e1" } }));
    expect(await undoAutoSaved("dev", "chg1", "undo_def")).toMatchObject({ removed: [], restored: ["e1"], action: "restored", entry: { id: "e1" } });
    fetchMock.mockResolvedValueOnce(ok({ ok: true, change_id: null, undo_of: "chg1", removed: [], restored: [], skipped: [], reused: true, action: "none", entry: null }));
    expect(await undoAutoSaved("dev", "chg1")).toMatchObject({ reused: true, action: "none" });   // 不带 request_id 也可用
  });
  it("404 change_not_found / 409 memory_changed / 422 invalid_action → MemoryP1Error（带 status 与 code）", async () => {
    fetchMock.mockResolvedValueOnce(fail(404, { code: "change_not_found", message: "change not found" }));
    const e1 = await undoAutoSaved("dev", "nope", "undo_1").catch((e: unknown) => e);
    expect(e1).toBeInstanceOf(MemoryP1Error);
    expect(e1).toMatchObject({ status: 404, code: "change_not_found" });
    fetchMock.mockResolvedValueOnce(fail(409, { code: "memory_changed", message: "memory changed since it was read" }));
    await expect(undoAutoSaved("dev", "chg1", "undo_2")).rejects.toMatchObject({ status: 409, code: "memory_changed" });
    fetchMock.mockResolvedValueOnce(fail(422, { code: "invalid_action" }));
    await expect(undoAutoSaved("dev", "chg1", "undo_3")).rejects.toMatchObject({ status: 422, code: "invalid_action" });
  });
  it("newUndoRequestId：undo_ 前缀、每次不同", () => {
    const a = newUndoRequestId();
    expect(a.startsWith("undo_")).toBe(true);
    expect(newUndoRequestId()).not.toBe(a);
  });
});

describe("聊天通知：简短、跨会话去重、会话隔离", () => {
  const ev = { agent_id: "dev", action: "auto_saved", run_id: "run1", saved_count: 2, pending_count: 1 };
  it("autoSavedNoticeKey：同 (agent, run) 一个键；别的智能体 / 别的 action / 没有 run_id → null（不在本会话提示）", () => {
    expect(autoSavedNoticeKey(ev, "dev")).toBe("memory-auto-saved:dev:run1");
    expect(autoSavedNoticeKey(ev, "other")).toBeNull();
    expect(autoSavedNoticeKey({ ...ev, action: "propose" }, "dev")).toBeNull();
    expect(autoSavedNoticeKey({ ...ev, run_id: undefined }, "dev")).toBeNull();
    expect(autoSavedNoticeKey(ev, null)).toBeNull();
    expect(autoSavedNoticeKey({ ...ev, run_id: 7 }, "dev")).toBeNull();
  });
  it("autoSavedNoticeKeyText：只决定条数文案，不带正文；有待审才带 pending", () => {
    expect(autoSavedNoticeKeyText(ev)).toEqual({ key: "autoSavedPending", count: 2, pending: 1 });
    expect(autoSavedNoticeKeyText({ ...ev, pending_count: 0 })).toEqual({ key: "autoSaved", count: 2, pending: 0 });
    expect(autoSavedNoticeKeyText({ ...ev, saved_count: "2" })).toEqual({ key: "autoSavedPending", count: 0, pending: 1 });
    expect(JSON.stringify(autoSavedNoticeKeyText(ev))).not.toContain("text");
  });
  it("claimAutoSavedNotice：同一运行只在第一个会话提示一次；新的运行再提示；null 不占位", () => {
    const k = "memory-auto-saved:dev:run-" + Math.random();
    expect(claimAutoSavedNotice(null)).toBe(false);
    expect(claimAutoSavedNotice(k)).toBe(true);   // 会话 A
    expect(claimAutoSavedNotice(k)).toBe(false);  // 会话 B（同智能体）：同一次运行不再提示
    expect(claimAutoSavedNotice(k + "#2")).toBe(true); // 下一次后台运行
  });
});
