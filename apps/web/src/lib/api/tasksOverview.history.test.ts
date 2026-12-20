/**
 * 已完成子代理历史（P2 任务中心）——API 客户端 + 纯逻辑单测（node 环境，
 * fetch 用 vi.stubGlobal 打桩）。钉住：
 *  - 查询串契约（筛选→参数、range→since、分页 limit 固定）；
 *  - 状态矩阵：只有终态且未归档可清理；进行中/等待中/排队中/已归档按原因跳过；
 *  - 时间范围过滤 + 三格计数；
 *  - 撤销倒计时（向上取整、到期归零）+ 幂等清理反馈 + 跳过合并；
 *  - 载荷归一化（旧后端 404 / 脏字段不炸）。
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
  HISTORY_PAGE_SIZE,
  HISTORY_UNDO_TTL_S,
  historyCounts,
  historySince,
  mergeSkipped,
  normalizeHistoryCleanup,
  normalizeHistoryPage,
  normalizeHistorySettings,
  normalizeSubagentHistory,
  partitionCleanable,
  rerunSubagentHistory,
  undoCleanupSubagentHistory,
  undoRemainingSeconds,
  updateHistorySettings,
  type HistoryFilters,
  type SubagentHistoryItem,
} from "./tasksOverview";

const NOW = 1_700_000_000;
const f = (over: Partial<SubagentHistoryItem>): SubagentHistoryItem => ({
  id: "x",
  title: "t",
  status: "success",
  source: "plan",
  ended_at: NOW - 10,
  ...over,
});

describe("buildHistoryQuery / historySince", () => {
  it("默认筛选：不下发空条件，只带 offset/limit", () => {
    expect(buildHistoryQuery(DEFAULT_HISTORY_FILTERS, 0, NOW)).toBe(`offset=0&limit=${HISTORY_PAGE_SIZE}`);
  });
  it("四个筛选全部下发；range 换算成 since（epoch 秒）", () => {
    const q = buildHistoryQuery({ agentId: "a1", teamId: "t1", source: "plan", range: "7d" }, 40, NOW);
    const p = new URLSearchParams(q);
    expect(p.get("agent_id")).toBe("a1");
    expect(p.get("team_id")).toBe("t1");
    expect(p.get("source")).toBe("plan");
    expect(p.get("since")).toBe(String(NOW - 7 * 86_400));
    expect(p.get("offset")).toBe("40");
    expect(p.get("limit")).toBe(String(HISTORY_PAGE_SIZE));
  });
  it("range→since：all=null，24h/7d/30d 分别 1/7/30 天；负 offset 钳到 0", () => {
    expect(historySince("all", NOW)).toBeNull();
    expect(historySince("24h", NOW)).toBe(NOW - 86_400);
    expect(historySince("30d", NOW)).toBe(NOW - 30 * 86_400);
    expect(new URLSearchParams(buildHistoryQuery(DEFAULT_HISTORY_FILTERS, -5, NOW)).get("offset")).toBe("0");
  });
  it("hasHistoryFilter：只有默认值时为 false", () => {
    expect(hasHistoryFilter(DEFAULT_HISTORY_FILTERS)).toBe(false);
    expect(hasHistoryFilter({ ...DEFAULT_HISTORY_FILTERS, range: "7d" })).toBe(true);
    expect(hasHistoryFilter({ ...DEFAULT_HISTORY_FILTERS, teamId: "t" })).toBe(true);
  });
});

describe("filterHistory / historyCounts", () => {
  const items = [
    f({ id: "1", status: "failed", agent_id: "a1", team_id: "t1", source: "plan", ended_at: NOW - 60 }),
    f({ id: "2", status: "success", agent_id: "a2", team_id: "t1", source: "schedule", ended_at: NOW - 2 * 86_400 }),
    f({ id: "3", status: "cancelled", source: "manual", ended_at: NOW - 40 * 86_400 }),
    f({ id: "4", status: "running", ended_at: undefined }),
  ];
  it("按智能体/团队/来源/时间范围取交集", () => {
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, agentId: "a1" }, NOW).map((i) => i.id)).toEqual(["1"]);
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, teamId: "t1" }, NOW).map((i) => i.id)).toEqual(["1", "2"]);
    expect(filterHistory(items, { ...DEFAULT_HISTORY_FILTERS, source: "manual" }, NOW).map((i) => i.id)).toEqual(["3"]);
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
      f({ id: "ok-f", status: "failed", has_log: true }),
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

describe("撤销倒计时 / 幂等反馈 / 跳过合并", () => {
  it("undoRemainingSeconds：向上取整，8 秒窗口 → 8..1，到期 0，不会为负", () => {
    const deadline = 10_000;
    expect(undoRemainingSeconds(deadline, 10_000 - 8_000)).toBe(8);
    expect(undoRemainingSeconds(deadline, 10_000 - 7_201)).toBe(8);
    expect(undoRemainingSeconds(deadline, 10_000 - 1)).toBe(1);
    expect(undoRemainingSeconds(deadline, 10_000)).toBe(0);
    expect(undoRemainingSeconds(deadline, 20_000)).toBe(0);
  });
  it("cleanupFeedback：有删除无跳过=done；零删除无跳过=nothing（重复提交幂等）；有跳过=partial", () => {
    expect(cleanupFeedback({ deleted: 3, skipped: [], undo_token: "u" })).toBe("done");
    expect(cleanupFeedback({ deleted: 0, skipped: [], undo_token: null })).toBe("nothing");
    expect(cleanupFeedback({ deleted: 2, skipped: [{ id: "r", reason: "running" }], undo_token: "u" })).toBe("partial");
    expect(cleanupFeedback({ deleted: 0, skipped: [{ id: "a", reason: "archived" }], undo_token: null })).toBe("partial");
  });
  it("mergeSkipped：按 id 去重", () => {
    const a = [{ id: "1", reason: "running" as const }];
    expect(mergeSkipped(a, [{ id: "1", reason: "archived" }, { id: "2", reason: "missing" }])).toEqual([
      { id: "1", reason: "running" },
      { id: "2", reason: "missing" },
    ]);
  });
});

describe("载荷归一化", () => {
  it("normalizeSubagentHistory：缺 id 丢弃、status/source 走样收敛、plan_id 兜底 id", () => {
    const out = normalizeSubagentHistory([
      { plan_id: "p1", session_title: "标题", status: "weird", source: "nope" },
      { title: "no id" },
      null,
      "junk",
      { id: "p2", status: "failed", source: "plan", has_log: true, agent_name: "A", duration_s: 12 },
    ]);
    expect(out).toHaveLength(2);
    expect(out[0]).toMatchObject({ id: "p1", title: "标题", status: "unknown", source: "other" });
    expect(out[1]).toMatchObject({ id: "p2", status: "failed", has_log: true, agent_name: "A", duration_s: 12, agent_id: null, archived: false });
  });
  it("normalizeHistoryPage：缺失字段补空，counts/选项合法", () => {
    expect(normalizeHistoryPage({})).toEqual(emptyHistoryPage());
    const p = normalizeHistoryPage({ items: [{ id: "a", status: "success" }], total: 9, counts: { failed: 2 }, agents: [{ id: "x", name: "X" }, { name: "no id" }], teams: "bad" });
    expect(p.total).toBe(9);
    expect(p.counts).toEqual({ success: 0, failed: 2, cancelled: 0 });
    expect(p.agents).toEqual([{ id: "x", name: "X" }]);
    expect(p.teams).toEqual([]);
  });
  it("normalizeHistorySettings：auto_archive 缺省 false（默认关闭），7/30 天兜底", () => {
    expect(normalizeHistorySettings({})).toEqual({ auto_archive: false, archive_after_days: 7, retain_days: 30 });
    expect(normalizeHistorySettings({ auto_archive: true })).toMatchObject({ auto_archive: true });
  });
  it("normalizeHistoryCleanup：原因码走样收敛为 missing；无 token 不显示撤销", () => {
    expect(normalizeHistoryCleanup({ deleted: 1, skipped: [{ id: "a", reason: "???" }, { reason: "x" }] })).toEqual({
      deleted: 1,
      skipped: [{ id: "a", reason: "missing" }],
      undo_token: null,
      undo_ttl_s: undefined,
    });
    expect(normalizeHistoryCleanup({ deleted: 0, skipped: [], undo_token: "tok", undo_ttl_s: 8 })).toMatchObject({ undo_token: "tok", undo_ttl_s: 8 });
  });
});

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

  it("getSubagentHistory：GET /tasks/overview/history?筛选串", async () => {
    respond = () => ({ items: [{ id: "a", status: "success" }], total: 1 });
    const page = await getSubagentHistory({ ...DEFAULT_HISTORY_FILTERS, agentId: "a1", range: "24h" }, 20);
    const url = new URL(calls[0].url);
    expect(url.pathname).toBe("/api/tasks/overview/history");
    expect(url.searchParams.get("agent_id")).toBe("a1");
    expect(url.searchParams.get("since")).not.toBeNull();
    expect(url.searchParams.get("offset")).toBe("20");
    expect(page.total).toBe(1);
  });

  it("cleanupSubagentHistory：传 ids 走 body.ids；不传走当前筛选；非 2xx 抛错", async () => {
    respond = () => ({ deleted: 2, skipped: [{ id: "r", reason: "running" }], undo_token: "tok", undo_ttl_s: 8 });
    const r1 = await cleanupSubagentHistory(DEFAULT_HISTORY_FILTERS, ["a", "b"]);
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ ids: ["a", "b"] });
    expect(r1).toMatchObject({ deleted: 2, undo_token: "tok" });
    await cleanupSubagentHistory({ ...DEFAULT_HISTORY_FILTERS, teamId: "t", source: "plan", range: "7d" });
    const body = JSON.parse(String(calls[1].init?.body));
    expect(body).toMatchObject({ team_id: "t", source: "plan" });
    expect(typeof body.since).toBe("number");
    expect(calls[1].init?.method).toBe("POST");
    expect(calls[1].url).toBe("http://127.0.0.1:8787/api/tasks/overview/history/cleanup");
    respond = () => ({ detail: "nope" });
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, status: 404, json: async () => ({}) }));
    await expect(cleanupSubagentHistory(DEFAULT_HISTORY_FILTERS)).rejects.toThrow(/404/);
  });

  it("撤销 / 归档 / 重新运行 / 设置读写：端点与载荷", async () => {
    respond = () => ({ restored: 2 });
    expect(await undoCleanupSubagentHistory("tok")).toEqual({ restored: 2 });
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ undo_token: "tok" });
    respond = () => ({ ok: true });
    await archiveSubagentHistory("id1");
    expect(calls[1].url).toMatch(/\/history\/archive$/);
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({ id: "id1" });
    respond = () => ({ ok: true, session_id: "s9" });
    expect(await rerunSubagentHistory("id1")).toEqual({ ok: true, session_id: "s9" });
    expect(calls[2].url).toMatch(/\/history\/rerun$/);
    respond = () => ({ auto_archive: false, archive_after_days: 7, retain_days: 30 });
    expect(await getHistorySettings()).toMatchObject({ auto_archive: false });
    expect(calls[3].init?.method).toBeUndefined();
    respond = () => ({ auto_archive: true, archive_after_days: 7, retain_days: 30 });
    expect(await updateHistorySettings({ auto_archive: true })).toMatchObject({ auto_archive: true });
    expect(calls[4].init?.method).toBe("PUT");
    expect(JSON.parse(String(calls[4].init?.body))).toEqual({ auto_archive: true });
  });

  it("撤销窗口上限 8 秒：契约常量钉住", () => {
    expect(HISTORY_UNDO_TTL_S).toBe(8);
    expect(HISTORY_PAGE_SIZE).toBeGreaterThan(0);
  });
});
