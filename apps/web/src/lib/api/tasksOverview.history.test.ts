/**
 * 已完成子代理历史（P2 任务中心）——API 客户端 + 纯逻辑单测（node 环境，
 * fetch 用 vi.stubGlobal 打桩）。契约 = 后端 tasks_overview.py：
 *  - GET  /api/tasks/subagents（status/agent_id/team_id/completed_from/limit/offset）
 *  - POST /api/tasks/subagents/archive { session_ids, request_id }
 *  - POST /api/tasks/subagents/archive/undo { undo_token }
 *  - GET  /api/tasks/subagents/archive/status（只读策略）
 * 钉住：查询串、状态矩阵（只有终态且未归档可清理）、三格计数、撤销倒计时、
 * 幂等反馈、载荷归一化（脏字段不炸；stopped→cancelled）。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  archiveSubagentHistory,
  buildHistoryQuery,
  cleanupFeedback,
  cleanupSubagentHistory,
  DEFAULT_HISTORY_FILTERS,
  emptyHistoryPage,
  filterHistory,
  getHistorySettings,
  getSubagentHistory,
  hasHistoryFilter,
  HISTORY_BATCH_MAX,
  HISTORY_PAGE_SIZE,
  HISTORY_UNDO_TTL_S,
  historyCounts,
  historySince,
  normalizeHistoryCleanup,
  normalizeHistoryPage,
  normalizeHistorySettings,
  normalizeSubagentHistory,
  partitionCleanable,
  undoCleanupSubagentHistory,
  undoRemainingSeconds,
  type HistoryFilters,
  type SubagentHistoryItem,
} from "./tasksOverview";

const NOW = 1_700_000_000;
const f = (over: Partial<SubagentHistoryItem>): SubagentHistoryItem => ({
  id: "x",
  session_id: "x",
  title: "t",
  status: "success",
  agent_id: null,
  team_id: null,
  archived: false,
  ended_at: NOW - 10,
  ...over,
});

describe("buildHistoryQuery / historySince", () => {
  it("默认筛选：不下发空条件，只带 offset/limit", () => {
    expect(buildHistoryQuery(DEFAULT_HISTORY_FILTERS, 0, NOW)).toBe(`offset=0&limit=${HISTORY_PAGE_SIZE}`);
  });
  it("筛选全部下发；range 换算成 completed_from（epoch 秒）", () => {
    const q = buildHistoryQuery({ status: "failed", agentId: "a1", teamId: "t1", range: "7d" }, 40, NOW);
    const p = new URLSearchParams(q);
    expect(p.get("status")).toBe("failed");
    expect(p.get("agent_id")).toBe("a1");
    expect(p.get("team_id")).toBe("t1");
    expect(p.get("completed_from")).toBe(String(NOW - 7 * 86_400));
    expect(p.get("since")).toBeNull();
    expect(p.get("offset")).toBe("40");
    expect(p.get("limit")).toBe(String(HISTORY_PAGE_SIZE));
  });
  it("range→completed_from：all=null，24h/30d 分别 1/30 天；负 offset 钳到 0", () => {
    expect(historySince("all", NOW)).toBeNull();
    expect(historySince("24h", NOW)).toBe(NOW - 86_400);
    expect(historySince("30d", NOW)).toBe(NOW - 30 * 86_400);
    expect(new URLSearchParams(buildHistoryQuery(DEFAULT_HISTORY_FILTERS, -5, NOW)).get("offset")).toBe("0");
  });
  it("hasHistoryFilter：只有默认值时为 false", () => {
    expect(hasHistoryFilter(DEFAULT_HISTORY_FILTERS)).toBe(false);
    expect(hasHistoryFilter({ ...DEFAULT_HISTORY_FILTERS, range: "7d" })).toBe(true);
    expect(hasHistoryFilter({ ...DEFAULT_HISTORY_FILTERS, status: "failed" })).toBe(true);
  });
});

describe("filterHistory / historyCounts", () => {
  const items = [
    f({ id: "1", status: "failed", agent_id: "a1", team_id: "t1", ended_at: NOW - 60 }),
    f({ id: "2", status: "success", agent_id: "a2", team_id: "t1", ended_at: NOW - 2 * 86_400 }),
    f({ id: "3", status: "cancelled", ended_at: NOW - 40 * 86_400 }),
    f({ id: "4", status: "running", ended_at: undefined }),
  ];
  it("按状态/智能体/团队/时间范围取交集", () => {
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, status: "failed" }, NOW).map((i) => i.id)).toEqual(["1"]);
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, agentId: "a1" }, NOW).map((i) => i.id)).toEqual(["1"]);
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, teamId: "t1" }, NOW).map((i) => i.id)).toEqual(["1", "2"]);
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, range: "24h" }, NOW).map((i) => i.id)).toEqual(["1"]);
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, range: "7d" }, NOW).map((i) => i.id)).toEqual(["1", "2"]);
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, range: "30d" }, NOW).map((i) => i.id)).toEqual(["1", "2"]);
    // 无 ended_at 的项（进行中）在时间范围筛选下不出现
    expect(filterHistory(items, DEFAULT_HISTORY_FILTERS, NOW)).toHaveLength(4);
  });
  it("计数只分成功/失败/取消三格，非终态不计入", () => {
    expect(historyCounts(items)).toEqual({ success: 1, failed: 1, cancelled: 1 });
  });
});

describe("partitionCleanable 状态矩阵", () => {
  it("成功/失败/取消可清理；进行中/等待中/排队中/未知 → running 跳过；已归档 → archived 跳过", () => {
    const items = [
      f({ id: "ok-s", status: "success" }),
      f({ id: "ok-f", status: "failed" }),
      f({ id: "ok-c", status: "cancelled" }),
      f({ id: "run", status: "running" }),
      f({ id: "wait", status: "waiting" }),
      f({ id: "queue", status: "queued" }),
      f({ id: "unk", status: "unknown" }),
      f({ id: "arch", status: "success", archived: true }),
    ];
    const { cleanable, skipped } = partitionCleanable(items);
    expect(cleanable.map((i) => i.id)).toEqual(["ok-s", "ok-f", "ok-c"]);
    expect(skipped).toEqual([
      { id: "run", reason: "running" },
      { id: "wait", reason: "running" },
      { id: "queue", reason: "running" },
      { id: "unk", reason: "running" },
      { id: "arch", reason: "archived" },
    ]);
  });
});

describe("撤销倒计时 / 幂等反馈", () => {
  it("undoRemainingSeconds：向上取整，8 秒窗口 → 8..1，到期 0，不会为负", () => {
    const deadline = 10_000;
    expect(undoRemainingSeconds(deadline, 10_000 - 8_000)).toBe(8);
    expect(undoRemainingSeconds(deadline, 10_000 - 7_201)).toBe(8);
    expect(undoRemainingSeconds(deadline, 10_000 - 1)).toBe(1);
    expect(undoRemainingSeconds(deadline, 10_000)).toBe(0);
    expect(undoRemainingSeconds(deadline, 20_000)).toBe(0);
  });
  it("cleanupFeedback：有归档无跳过=done；零归档无跳过=nothing（重复提交幂等）；有跳过=partial", () => {
    const base = { archived_ids: [], undo_token: null, undo_ttl_s: null };
    expect(cleanupFeedback({ ...base, archived: 3, skipped: [], undo_token: "u" })).toBe("done");
    expect(cleanupFeedback({ ...base, archived: 0, skipped: [] })).toBe("nothing");
    expect(cleanupFeedback({ ...base, archived: 2, skipped: [{ id: "r", reason: "running" }], undo_token: "u" })).toBe("partial");
    // 跨窗口第二次提交：全部 already_archived → partial（零归档 + 跳过），不报错
    expect(cleanupFeedback({ ...base, archived: 0, skipped: [{ id: "a", reason: "archived" }] })).toBe("partial");
  });
});

describe("载荷归一化（后端 tasks_overview 行形状）", () => {
  it("normalizeSubagentHistory：缺 id 丢弃、stopped→cancelled、未知 status 收敛 unknown、archived_at 识别", () => {
    const out = normalizeSubagentHistory([
      { session_id: "s-ok", title: "成功", status: "success", created: NOW - 100, completed_at: NOW - 40, result_summary: "结果", archived_at: null },
      { session_id: "s-stop", title: "停止", status: "stopped", goal: "目标", archived_at: 123.5, archived_by: "user" },
      { session_id: "s-run", title: "运行中", status: "running" },
      { session_id: "s-weird", status: "weird" },
      { title: "no id" },
      null,
      "junk",
    ]);
    expect(out).toHaveLength(4);
    expect(out[0]).toMatchObject({ id: "s-ok", session_id: "s-ok", status: "success", detail: "结果", archived: false, duration_s: 60 });
    expect(out[1]).toMatchObject({ id: "s-stop", status: "cancelled", detail: "目标", archived: true });
    expect(out[2]).toMatchObject({ status: "running" });
    expect(out[3]).toMatchObject({ status: "unknown", title: "s-weird" });
  });
  it("normalizeHistoryPage：缺失字段补空；status_counts.stopped 并入 cancelled", () => {
    expect(normalizeHistoryPage({})).toEqual(emptyHistoryPage());
    const p = normalizeHistoryPage({
      subagents: [{ session_id: "a", status: "success" }],
      total: 9,
      offset: 20,
      limit: 20,
      status_counts: { success: 5, failed: 2, stopped: 2 },
    });
    expect(p.total).toBe(9);
    expect(p.offset).toBe(20);
    expect(p.counts).toEqual({ success: 5, failed: 2, cancelled: 2 });
  });
  it("normalizeHistorySettings：读 archive/status 的 policy；缺省关闭 + 7/30 天", () => {
    expect(normalizeHistorySettings({})).toEqual({ ...DEFAULT_POLICY });
    expect(
      normalizeHistorySettings({
        policy: { auto_archive_enabled: true, auto_archive_after_days: 3, retention_days: 14, source: "settings" },
        stats: { archived_total: 1 },
      }),
    ).toEqual({ auto_archive: true, archive_after_days: 3, retain_days: 14, source: "settings" });
  });
  it("normalizeHistoryCleanup：服务端原因码归三类；already_archived 并入 skipped；archived 列表 → ids", () => {
    const r = normalizeHistoryCleanup({
      archived_count: 2,
      archived: [{ session_id: "a", archived_at: 1 }, { session_id: "b", archived_at: 1 }],
      already_archived: [{ session_id: "c", archived_at: 0.5 }],
      skipped: [
        { session_id: "r", reason: "not_terminal", status: "running" },
        { session_id: "w", reason: "has_live_children", children: ["r"] },
        { session_id: "n", reason: "not_found" },
        { session_id: "z", reason: "write_failed" },
        { reason: "no id" },
      ],
      undo_token: "tok",
      undo_expires_at: Date.now() / 1000 + 6,
    });
    expect(r.archived).toBe(2);
    expect(r.archived_ids).toEqual(["a", "b"]);
    expect(r.skipped).toEqual([
      { id: "r", reason: "running" },
      { id: "w", reason: "running" },
      { id: "n", reason: "missing" },
      { id: "z", reason: "missing" },
      { id: "c", reason: "archived" },
    ]);
    expect(r.undo_token).toBe("tok");
    expect(r.undo_ttl_s).toBeGreaterThanOrEqual(1);
    expect(r.undo_ttl_s).toBeLessThanOrEqual(HISTORY_UNDO_TTL_S);
    expect(normalizeHistoryCleanup({})).toEqual({ archived: 0, archived_ids: [], skipped: [], undo_token: null, undo_ttl_s: null });
  });
});
const DEFAULT_POLICY = { auto_archive: false, archive_after_days: 7, retain_days: 30, source: "default" };

describe("API 客户端（fetch 打桩）", () => {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  let respond: (url: string, init?: RequestInit) => unknown = () => ({});

  beforeEach(() => {
    calls.length = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      const body = respond(url, init);
      if (body instanceof Error) return Promise.reject(body);
      return Promise.resolve({ ok: true, status: 200, json: async () => body });
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("getSubagentHistory：GET /tasks/subagents?筛选串", async () => {
    respond = () => ({ subagents: [{ session_id: "a", status: "success" }], total: 1, status_counts: { success: 1, failed: 0, stopped: 0 } });
    const page = await getSubagentHistory({ ...DEFAULT_HISTORY_FILTERS, agentId: "a1", range: "24h" }, 20);
    const url = new URL(calls[0].url);
    expect(url.pathname).toBe("/api/tasks/subagents");
    expect(url.searchParams.get("agent_id")).toBe("a1");
    expect(url.searchParams.get("completed_from")).not.toBeNull();
    expect(url.searchParams.get("offset")).toBe("20");
    expect(calls[0].init?.method).toBeUndefined();
    expect(page.total).toBe(1);
    expect(page.items[0]).toMatchObject({ id: "a", status: "success" });
  });

  it("cleanupSubagentHistory：必须带 session_ids + request_id（幂等键）；去重与上限；空批不发请求；非 2xx 抛错", async () => {
    respond = () => ({ archived_count: 2, archived: [{ session_id: "a" }, { session_id: "b" }], skipped: [], undo_token: "tok", undo_expires_at: Date.now() / 1000 + 8 });
    const r1 = await cleanupSubagentHistory(DEFAULT_HISTORY_FILTERS, ["a", "b", "a"]);
    expect(calls[0].init?.method).toBe("POST");
    expect(calls[0].url).toMatch(/\/api\/tasks\/subagents\/archive$/);
    const body = JSON.parse(String(calls[0].init?.body));
    expect(body.session_ids).toEqual(["a", "b"]);
    expect(typeof body.request_id).toBe("string");
    expect(r1).toMatchObject({ archived: 2, archived_ids: ["a", "b"], undo_token: "tok" });
    // 两次调用生成不同 request_id（新意图 ≠ 重放）
    await cleanupSubagentHistory(DEFAULT_HISTORY_FILTERS, ["a"]);
    expect(JSON.parse(String(calls[1].init?.body)).request_id).not.toBe(body.request_id);
    // 上限 200：超出截断
    await cleanupSubagentHistory(DEFAULT_HISTORY_FILTERS, Array.from({ length: 250 }, (_, i) => `s${i}`));
    expect(JSON.parse(String(calls[2].init?.body)).session_ids).toHaveLength(HISTORY_BATCH_MAX);
    // 空批：不发请求
    const before = calls.length;
    expect(await cleanupSubagentHistory(DEFAULT_HISTORY_FILTERS, [])).toMatchObject({ archived: 0, undo_token: null });
    expect(calls).toHaveLength(before);
    respond = () => ({ detail: "nope" });
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, status: 404, json: async () => ({}) }));
    await expect(cleanupSubagentHistory(DEFAULT_HISTORY_FILTERS, ["a"])).rejects.toThrow(/404/);
  });

  it("撤销 / 单条归档 / 策略读取：端点与载荷", async () => {
    respond = () => ({ ok: true, unarchived: ["a", "b"], skipped: [] });
    expect(await undoCleanupSubagentHistory("tok")).toEqual({ restored: 2 });
    expect(calls[0].url).toMatch(/\/api\/tasks\/subagents\/archive\/undo$/);
    expect(calls[0].init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ undo_token: "tok" });
    respond = () => ({ archived_count: 1, archived: [{ session_id: "id1", archived_at: 1 }], skipped: [], undo_token: "u", undo_expires_at: Date.now() / 1000 + 8 });
    const one = await archiveSubagentHistory("id1");
    expect(calls[1].url).toMatch(/\/api\/tasks\/subagents\/archive$/);
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({ session_ids: ["id1"] });
    expect(one.archived_ids).toEqual(["id1"]);
    respond = () => ({ policy: { auto_archive_enabled: false, auto_archive_after_days: 7, retention_days: 30, source: "default" }, stats: {}, undo_ttl_s: 8 });
    expect(await getHistorySettings()).toEqual({ auto_archive: false, archive_after_days: 7, retain_days: 30, source: "default" });
    expect(calls[2].url).toMatch(/\/api\/tasks\/subagents\/archive\/status$/);
    expect(calls[2].init?.method).toBeUndefined();
  });

  it("契约常量：撤销窗口 8 秒、单批上限 200（= 后端 ARCHIVE_BATCH_MAX）", () => {
    expect(HISTORY_UNDO_TTL_S).toBe(8);
    expect(HISTORY_BATCH_MAX).toBe(200);
    expect(HISTORY_PAGE_SIZE).toBeGreaterThan(0);
  });
});
