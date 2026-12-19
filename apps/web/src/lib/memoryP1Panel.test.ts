/**
 * 记忆 P1 面板纯逻辑：提案按钮矩阵、历史多选与上限、配置校验、竞态守卫、事件归属、错误文案。
 */
import { describe, expect, it } from "vitest";
import { MemoryP1Error, type HistorySession, type Proposal } from "@/lib/api/memoryP1";
import {
  countProposals, createRequestGuard, distillableSessions, distillSummary, errorText, eventConcernsAgent, idleBlockedLabel,
  ineffectiveReasonLabel, isCode, minutesUntil, parseArchiveDays, parseIdleMinutes, proposalButtons, reasonRows, selectVisible, toggleId,
} from "./memoryP1Panel";

const sess = (id: string, over: Partial<HistorySession> = {}): HistorySession =>
  ({ session_id: id, title: id, project_slug: "p", updated: 0, turns: 5, archived: false, memory_mode: "native", capture_blocker: "", ...over });
const prop = (id: string, kind: Proposal["kind"], status: Proposal["status"] = "pending"): Proposal => ({
  id, agent_id: "dev", kind, fact_kind: "preference", text: "t", status, trigger: "history", confidence: 0.9, sources: [],
  related_entry_ids: [], base_revision: 1, created_at: 0, resolved_at: null, run_id: "r",
});

describe("提案按钮矩阵（冲突 / 纠正必须人工 review）", () => {
  it("new → accept/reject/merge；conflict & correction → supersede/reject/merge（无 accept）；duplicate → 无按钮", () => {
    expect(proposalButtons("new")).toEqual(["accept", "reject", "merge"]);
    expect(proposalButtons("conflict")).toEqual(["supersede", "reject", "merge"]);
    expect(proposalButtons("correction")).toEqual(["supersede", "reject", "merge"]);
    expect(proposalButtons("duplicate")).toEqual([]);
  });
  it("countProposals 只数 pending", () => {
    expect(countProposals([prop("a", "new"), prop("b", "conflict"), prop("c", "conflict", "accepted"), prop("d", "correction")]))
      .toEqual({ new: 1, duplicate: 0, conflict: 1, correction: 1 });
  });
});

describe("历史多选", () => {
  const list = [sess("a"), sess("b", { capture_blocker: "mode_hindsight" }), sess("c", { turns: 0 }), sess("d", { archived: true })];
  it("可提炼 = 无阻断且有回合（已归档仍可选）", () => {
    expect(distillableSessions(list).map((s) => s.session_id)).toEqual(["a", "d"]);
  });
  it("toggle 受上限约束；超限后再选不生效，取消后可继续", () => {
    let s = new Set<string>();
    s = toggleId(s, "a", 2); s = toggleId(s, "b", 2); s = toggleId(s, "c", 2);
    expect([...s]).toEqual(["a", "b"]);
    s = toggleId(s, "a", 2); s = toggleId(s, "c", 2);
    expect([...s]).toEqual(["b", "c"]);
    s = toggleId(s, "b", 2);
    expect([...s]).toEqual(["c"]);
  });
  it("全选可见：只选可提炼的，截到上限", () => {
    expect([...selectVisible(list, 10)]).toEqual(["a", "d"]);
    expect([...selectVisible(list, 1)]).toEqual(["a"]);
    expect(selectVisible([], 10).size).toBe(0);
  });
});

describe("配置校验", () => {
  it("idle 分钟：整数且 5..1440；空/小数/越界 → null", () => {
    expect(parseIdleMinutes("5")).toBe(5);
    expect(parseIdleMinutes(" 1440 ")).toBe(1440);
    for (const bad of ["", "4", "1441", "5.5", "abc", "-1"]) expect(parseIdleMinutes(bad)).toBeNull();
  });
  it("归档天数：0 或正整数", () => {
    expect(parseArchiveDays("0")).toBe(0);
    expect(parseArchiveDays("30")).toBe(30);
    expect(parseArchiveDays("1.5")).toBeNull();
    expect(parseArchiveDays("-3")).toBeNull();
  });
});

describe("跨智能体竞态守卫 / 事件归属", () => {
  it("序号守卫：旧序号的响应不算当前", () => {
    const g = createRequestGuard();
    const a = g.begin(); expect(g.isCurrent(a)).toBe(true);
    const b = g.begin(); expect(g.isCurrent(a)).toBe(false); expect(g.isCurrent(b)).toBe(true);
    expect(g.latest()).toBe(b);
  });
  it("memory.changed：agent_id 不同 → 忽略；相同或缺失（旧 payload）→ 刷新", () => {
    expect(eventConcernsAgent({ agent_id: "writer" }, "dev")).toBe(false);
    expect(eventConcernsAgent({ agent_id: "dev" }, "dev")).toBe(true);
    expect(eventConcernsAgent({ draft: true }, "dev")).toBe(true);
    expect(eventConcernsAgent(undefined, "dev")).toBe(true);
  });
});

describe("文案映射", () => {
  it("提案 / 类别 / 原因文案中英都有，未知 key 回退为 key 本身", () => {
    expect(ineffectiveReasonLabel("superseded", "zh")).toBe("已被新条目取代");
    expect(ineffectiveReasonLabel("superseded", "en")).toBe("Superseded by a newer entry");
    expect(ineffectiveReasonLabel("nope", "zh")).toBe("ineffective.nope");
    expect(idleBlockedLabel("", "zh")).toBe("");
    expect(idleBlockedLabel("pool_too_small", "zh")).toBe("样本不足（至少 3 条）");
  });
  it("reasonRows：契约枚举全量出现，0 保留，未知原因不计", () => {
    const rows = reasonRows([{ reason: "budget", count: 2 }, { reason: "archived", count: 1 }]);
    expect(rows).toHaveLength(10);
    expect(rows.find((r) => r.reason === "budget")?.count).toBe(2);
    expect(rows.find((r) => r.reason === "conflict")?.count).toBe(0);
  });
  it("errorText：按 code 给人话；status 0 = 网络不可达；未知 code 与普通 Error 回退", () => {
    expect(errorText(new MemoryP1Error(403, "capture_off", { code: "capture_off" }, "x"), "zh")).toContain("采集已关闭");
    expect(errorText(new MemoryP1Error(0, "http_error", { code: "http_error" }, "x"), "en")).toBe("Cannot reach the local service");
    expect(errorText(new MemoryP1Error(500, "weird" as never, { code: "weird" as never }, "boom"), "zh")).toBe("请求失败");
    expect(errorText(new Error("plain"), "zh")).toBe("plain");
    expect(errorText("str", "en")).toBe("Request failed");
    expect(isCode(new MemoryP1Error(412, "revision_conflict", { code: "revision_conflict" }, ""), "revision_conflict", "memory_changed")).toBe(true);
    expect(isCode(new Error("x"), "revision_conflict")).toBe(false);
  });
  it("distillSummary：skipped 优先；否则 样本数 → 提案数 并分类计数；reused 标注", () => {
    const base = { ok: true as const, run_id: "r", trigger: "history" as const, samples: 3, proposals: [], skipped: "" as const, reused: false };
    expect(distillSummary({ ...base, skipped: "too_few_samples" }, "zh")).toContain("样本不足");
    const s = distillSummary({ ...base, proposals: [prop("a", "new"), prop("b", "conflict"), prop("c", "new", "rejected")], reused: true }, "zh");
    expect(s).toBe("3 条样本 → 2 条提案 · 与现有记忆冲突 1 · 新记忆 1 · 复用上次运行结果");
    expect(distillSummary({ ...base, proposals: [prop("a", "new")] }, "en")).toBe("3 samples → 1 proposal · New memory 1");
  });
  it("minutesUntil：未到期向上取整且至少 1；到期 / 无 due_at → null", () => {
    expect(minutesUntil(1000, 0)).toBe(17);
    expect(minutesUntil(1000, 999)).toBe(1);
    expect(minutesUntil(1000, 1000)).toBeNull();
    expect(minutesUntil(null, 0)).toBeNull();
  });
});
