/**
 * TasksOverviewPanel「已完成子代理历史」SSR 渲染契约（node 环境，无 DOM，
 * react-dom/server renderToStaticMarkup）：用真实中英文词典渲染
 * SubagentHistorySection 的状态矩阵——
 *  加载 / 加载失败 / 空 / 筛选后空 / 列表（可清理 vs 不可清理）/ 工具条禁用态 /
 *  部分跳过原因 / 撤销倒计时 / 分页 / 自动归档设置卡（默认关闭 + 7/30 天说明）。
 * 倒计时递减与请求编排依赖 useEffect + DOM 事件，node 环境跑不了：纯逻辑段
 * 在 lib/api/tasksOverview.history.test.ts 钉住，交互交给 packaged UI e2e。
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

import enRight from "../../../messages/en/right.json";
import zhRight from "../../../messages/zh-CN/right.json";

let locale = "zh-CN";
vi.mock("next-intl", () => ({
  useLocale: () => locale,
  useTranslations: (ns: string) => (key: string, values?: Record<string, unknown>) => {
    const root = (locale === "zh-CN" ? zhRight : enRight) as Record<string, unknown>;
    let node: unknown = root;
    for (const seg of `${ns}.${key}`.split(".")) node = (node as Record<string, unknown>)?.[seg];
    if (typeof node !== "string") throw new Error(`missing i18n key ${ns}.${key} (${locale})`);
    return node.replace(/\{(\w+)\}/g, (_, k) => String(values?.[k] ?? `{${k}}`));
  },
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => {} }) }));
vi.mock("@/lib/store", () => ({
  useGinno: () => ({ setActiveSession: () => {}, setRightTab: () => {}, setRightPanelOpen: () => {} }),
}));
vi.mock("@/lib/tasksOverview", () => ({
  subscribeTasksOverview: () => () => {},
  tasksOverviewSnapshot: () => null,
  overviewPhaseGroups: () => [],
  overviewTotal: () => 0,
  handleKey: (h: { kind: string; id: string }) => `${h.kind}:${h.id}`,
  handleJumpTarget: () => null,
  formatNextFireAt: () => "T",
  refreshTasksOverview: async () => true,
  stopConfirmVariant: () => "irreversible",
  stopHandleWithRollback: async () => {},
}));
vi.mock("@/lib/api/tasksOverview", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api/tasksOverview")>();
  return { ...actual };
});

import {
  initialHistoryState,
  SubagentHistorySection,
  TasksOverviewPanel,
  type HistoryViewActions,
  type HistoryViewState,
} from "./TasksOverviewPanel";
import {
  DEFAULT_HISTORY_FILTERS,
  HISTORY_PAGE_SIZE,
  type HistoryFilters,
  type SubagentHistoryItem,
} from "@/lib/api/tasksOverview";

const SRC = readFileSync(
  fileURLToPath(new URL("./TasksOverviewPanel.tsx", import.meta.url)),
  "utf8",
);
const NOW = 1_700_000_000;
const noop = () => {};
const actions: HistoryViewActions = {
  openConfirm: noop,
  setFilters: noop,
  setPage: noop,
  toggleAll: noop,
  toggleOne: noop,
  undo: noop,
  dismissUndo: noop,
  dismissNotice: noop,
  archive: noop,
  openSession: noop,
  openLogs: noop,
  retry: noop,
};
const item = (over: Partial<SubagentHistoryItem>): SubagentHistoryItem => ({
  id: "x",
  session_id: "s1",
  title: "任务",
  status: "success",
  agent_id: null,
  team_id: null,
  archived: false,
  parent_session_id: "p1",
  ended_at: NOW - 100,
  duration_s: 65,
  ...over,
});
function state(over: Partial<HistoryViewState>): HistoryViewState {
  return { ...initialHistoryState(NOW), status: "ready", ...over };
}
const render = (s: HistoryViewState) =>
  renderToStaticMarkup(
    <SubagentHistorySection state={s} actions={actions} formatAt={() => "2026/12/20 10:00"} />,
  );
const withPage = (items: SubagentHistoryItem[], total = items.length): HistoryViewState =>
  state({
    page: {
      items,
      total,
      offset: 0,
      limit: HISTORY_PAGE_SIZE,
      counts: { success: items.filter((i) => i.status === "success").length, failed: items.filter((i) => i.status === "failed").length, cancelled: items.filter((i) => i.status === "cancelled").length },
    },
  });

describe("状态矩阵", () => {
  it("loading：aria-busy，不出现空态/工具条", () => {
    const html = render({ ...initialHistoryState(NOW), status: "loading" });
    expect(html).toContain('data-testid="tasks-history-loading"');
    expect(html).toContain("正在加载已完成记录");
    expect(html).not.toContain('data-testid="tasks-history-empty"');
    expect(html).not.toContain('data-testid="tasks-history-toolbar"');
  });

  it("error：role=alert + 重试按钮，不伪装成空态", () => {
    const html = render(state({ status: "error", error: "loadFailed" }));
    expect(html).toMatch(/role="alert"[^>]*data-testid="tasks-history-error"|data-testid="tasks-history-error"[^>]*role="alert"/);
    expect(html).toContain("加载已完成记录失败");
    expect(html).toContain("重试");
    expect(html).not.toContain('data-testid="tasks-history-empty"');
  });

  it("空态 vs 筛选后空态：文案分开", () => {
    expect(render(withPage([]))).toContain("还没有已完成的子代理任务");
    const filters: HistoryFilters = { status: "failed", agentId: null, teamId: null, range: "7d" };
    expect(render(state({ ...withPage([]), filters }))).toContain("当前筛选下没有已完成的记录");
  });

  it("列表：三格计数、行状态/可清理标记、每行保留归档与记录入口（后端不提供 rerun/产物）、行内动作都是独立 button", () => {
    const html = render(
      withPage([
        item({ id: "1", status: "success" }),
        item({ id: "2", title: "炸了", status: "failed", agent_id: "dev", detail: "exit 1" }),
        item({ id: "3", status: "cancelled" }),
      ]),
    );
    expect(html).toContain("成功 1");
    expect(html).toContain("失败 1");
    expect(html).toContain("取消 1");
    const rows = html.match(/<li[^>]*data-testid="tasks-history-item"[^>]*>/g) ?? [];
    expect(rows).toHaveLength(3);
    expect(rows[0]).toContain('data-cleanable="true"');
    expect(rows[0]).toContain('data-status="success"');
    expect(rows[1]).toContain('data-status="failed"');
    // 记录入口每行都有（会话 jsonl 即记录）；没有 rerun / 产物按钮（后端无对应能力）
    expect(html.match(/data-testid="tasks-history-logs"/g)).toHaveLength(3);
    expect(html).not.toContain('data-testid="tasks-history-artifacts"');
    expect(html).not.toContain('data-testid="tasks-history-rerun"');
    expect(html.match(/data-testid="tasks-history-archive"/g)).toHaveLength(3);
    // 发起身份按 agent_id 回显
    expect(html).toContain("智能体 dev");
    // 行内动作是 button（可 Tab/Enter），不嵌套在别的 button 里
    expect(html).not.toMatch(/<button[^>]*data-testid="tasks-history-item-select"/);
    expect(html.match(/<button[^>]*aria-label="「炸了」的操作"/)).toBeNull(); // 分组用 role=group，不是按钮
    expect(html.match(/<button[^>]*aria-label="「炸了」的操作"/)).toBeNull(); // 分组用 role=group，不是按钮
    expect(html).toMatch(/role="group"[^>]*aria-label="「炸了」的操作"/);
    // 时长与本地化时间进入副文案
    expect(html).toContain("1m 05s");
    expect(html).toContain("2026/12/20 10:00");
  });

  it("不可清理：进行中/等待中/排队中/已归档的行复选框禁用，原因常驻可见，清理已完成按钮计数只含可清理项", () => {
    const html = render(
      withPage([
        item({ id: "1" }),
        item({ id: "r", status: "running" }),
        item({ id: "w", status: "waiting" }),
        item({ id: "q", status: "queued" }),
        item({ id: "a", archived: true }),
      ]),
    );
    const row = (id: string) => html.match(new RegExp(`<li[^>]*data-id="${id}"[^>]*>`))![0];
    expect(row("r")).toContain('data-cleanable="false"');
    expect(row("a")).toContain('data-cleanable="false"');
    expect(html).toContain("清理已完成（1）");
    expect(html).toContain("已归档");
    const reasons = html.match(/data-testid="tasks-history-skipped-rows"[\s\S]*?<\/ul>/)![0];
    for (const id of ["r", "w", "q", "a"]) expect(reasons).toContain(`${id}：`);
    expect(reasons).toContain("进行中 / 等待中 / 仍有运行中的子任务，不可清理");
    expect(reasons).toContain("已归档，不可清理");
    // 四个不可清理行的复选框 disabled
    const disabled = html.match(/<input[^>]*data-testid="tasks-history-item-select"[^>]*disabled=""[^>]*>/g) ?? [];
    expect(disabled).toHaveLength(4);
  });

  it("工具条：零可清理 → 清理已完成禁用；无勾选 → 清理选中禁用；全选 indeterminate", () => {
    const none = render(withPage([item({ id: "r", status: "running" })]));
    expect(none).toMatch(/<button[^>]*data-testid="tasks-history-cleanup-all"[^>]*disabled=""[^>]*>/);
    const some = render(withPage([item({ id: "1" })]));
    expect(some).toMatch(/<button[^>]*data-testid="tasks-history-cleanup-selected"[^>]*disabled=""[^>]*>/);
    expect(some).toContain("清理选中（0）");
    const half = render({ ...withPage([item({ id: "1" }), item({ id: "2" })]), selected: ["1"] });
    expect(half).not.toMatch(/data-testid="tasks-history-cleanup-selected"[^>]*disabled=""[^>]*>/);
    expect(half).toContain("清理选中（1）");
    const all = render({ ...withPage([item({ id: "1" }), item({ id: "2" })]), selected: ["1", "2"] });
    expect(all).toMatch(/data-testid="tasks-history-select-all"[^>]*checked=""/);
  });
});

describe("筛选条", () => {
  it("两个 select（状态 / 时间）带可访问名称；状态与时间范围都是固定枚举，与服务端过滤词一致", () => {
    const html = render(withPage([item({})]));
    for (const id of ["status", "range"]) {
      expect(html).toMatch(new RegExp(`<select[^>]*aria-label="[^"]+"[^>]*data-testid="tasks-history-filter-${id}"`));
    }
    for (const v of ["success", "failed", "cancelled"]) expect(html).toContain(`<option value="${v}">`);
    for (const v of ["all", "24h", "7d", "30d"]) expect(html).toMatch(new RegExp(`<option[^>]*value="${v}"[^>]*>`));
    expect(html).not.toContain('data-testid="tasks-history-filter-source"');
    expect(html).toContain("最近 30 天");
  });
  it("当前筛选值回显为 selected", () => {
    const html = render(state({ ...withPage([item({})]), filters: { ...DEFAULT_HISTORY_FILTERS, status: "failed" } }));
    const st = html.match(/<select[^>]*data-testid="tasks-history-filter-status"[\s\S]*?<\/select>/)![0];
    expect(st).toMatch(/<option[^>]*selected=""[^>]*value="failed"|<option[^>]*value="failed"[^>]*selected=""/);
  });
});

describe("清理反馈 / 撤销倒计时", () => {
  it("done：显示已清理 n 项；无撤销 token 不出现撤销条", () => {
    const html = render(state({ notice: { kind: "done", archived: 3, skipped: [] } }));
    expect(html).toContain('data-testid="tasks-history-notice"');
    expect(html).toContain("已清理 3 项");
    expect(html).not.toContain('data-testid="tasks-history-undo"');
  });
  it("nothing（幂等重复提交）：提示没有可清理的记录，不报错", () => {
    const html = render(state({ notice: { kind: "nothing", archived: 0, skipped: [] } }));
    expect(html).toContain("没有可清理的记录");
    expect(html).not.toContain("role=\"alert\"");
  });
  it("partial：逐条列出跳过原因（running / archived / missing）", () => {
    const html = render(
      state({
        notice: {
          kind: "partial",
          archived: 2,
          skipped: [
            { id: "r1", reason: "running" },
            { id: "a1", reason: "archived" },
            { id: "m1", reason: "missing" },
          ],
        },
      }),
    );
    expect(html).toContain("部分记录已跳过");
    const ul = html.match(/data-testid="tasks-history-skipped"[\s\S]*?<\/ul>/)![0];
    expect(ul.match(/<li/g)).toHaveLength(3);
    expect(ul).toContain("r1：进行中 / 等待中 / 仍有运行中的子任务，不可清理");
    expect(ul).toContain("a1：已归档，不可清理");
    expect(ul).toContain("m1：记录已不存在或写入失败");
  });
  it("撤销条：role=status + aria-live，显示剩余秒数与撤销按钮；remaining=0 不渲染", () => {
    const html = render(state({ undo: { token: "t", remaining: 8, archived: 2 } }));
    const bar = html.match(/<div[^>]*data-testid="tasks-history-undo"[^>]*>/)![0];
    expect(bar).toContain('role="status"');
    expect(bar).toContain('aria-live="polite"');
    expect(html).toContain("已清理 2 项 · 8 秒内可撤销");
    expect(html).toMatch(/<button[^>]*data-testid="tasks-history-undo-btn"/);
    expect(render(state({ undo: { token: "t", remaining: 0, archived: 2 } }))).not.toContain('data-testid="tasks-history-undo"');
  });
  it("错误条文案（清理失败保留列表 / 撤销失败）", () => {
    expect(render(state({ error: "cleanupFailed" }))).toContain("清理失败，列表未改动");
    expect(render(state({ error: "undoFailed" }))).toContain("撤销失败");
  });
});

describe("分页", () => {
  it("第 a–b 项，共 n 项；首页上一页禁用、末页下一页禁用", () => {
    const items = Array.from({ length: 3 }, (_, i) => item({ id: String(i) }));
    const first = render({ ...withPage(items, 50), offset: 0 });
    expect(first).toContain("第 1–3 项，共 50 项");
    expect(first).toMatch(/data-testid="tasks-history-prev"[^>]*disabled=""[^>]*>/);
    expect(first).not.toMatch(/data-testid="tasks-history-next"[^>]*disabled=""[^>]*>/);
    const last = render({ ...withPage(items, 50), offset: 40 });
    expect(last).toContain("第 41–43 项，共 50 项");
    expect(last).toMatch(/data-testid="tasks-history-next"[^>]*disabled=""[^>]*>/);
    expect(last).not.toMatch(/data-testid="tasks-history-prev"[^>]*disabled=""[^>]*>/);
  });
});

describe("自动归档策略卡（只读）", () => {
  const S = { auto_archive: false, archive_after_days: 7, retain_days: 30, source: "default" as const };
  it("默认关闭：只读状态标记「未开启」；说明里写明 7 天归档、30 天保留、只读、不自动删除；没有可点的开关", () => {
    const html = render(withPage([]));
    const card = html.match(/data-testid="tasks-history-settings"[\s\S]*?<\/section>/)![0];
    expect(card).toContain('data-testid="tasks-history-settings-state"');
    expect(card).toContain("未开启");
    expect(card).toContain("{archiveDays} 天后自动归档".replace("{archiveDays}", "7"));
    expect(card).toContain("再保留 30 天");
    expect(card).toContain("只读");
    expect(card).toContain("不自动删除");
    expect(card).not.toContain('role="switch"');
  });
  it("服务端开启态显示「已开启」（策略来自 settings）", () => {
    const html = render(state({ settings: { ...S, auto_archive: true, source: "settings" } }));
    expect(html).toMatch(/data-testid="tasks-history-settings-state"[^>]*>\s*已开启/);
  });
});

describe("英文词典与主面板", () => {
  it("英文：同一状态矩阵全部 key 可解析，不出现缺 key", () => {
    locale = "en";
    try {
      const html = render(
        state({
          ...withPage([item({ id: "2", status: "failed" }), item({ id: "r", status: "queued" })]),
          notice: { kind: "partial", archived: 1, skipped: [{ id: "z", reason: "missing" }] },
          undo: { token: "t", remaining: 5, archived: 1 },
          total: undefined,
        } as unknown as HistoryViewState),
      );
      expect(html).toContain("Completed subagents");
      expect(html).toContain("undo within 5s");
      expect(html).toContain("Off by default");
      expect(html).toContain("read-only");
      expect(html).toContain(">Off<");
      expect(html).toContain("running, waiting or has live children");
    } finally {
      locale = "zh-CN";
    }
  });

  it("主面板：历史分组挂在进行中分组之后；清理按钮走轻确认（ConfirmModal）而非 window.confirm", () => {
    const html = renderToStaticMarkup(<TasksOverviewPanel />);
    expect(html).toContain('data-testid="tasks-overview-panel"');
    expect(html).toContain('data-testid="tasks-history"');
    expect(SRC).toContain("<ConfirmModal");
    expect(SRC).toContain('history.confirmTitle.${historyConfirm}');
    expect(SRC).not.toContain("window.confirm");
    // 历史段排在三档分组 map 之后、滚动容器内（与进行中任务同一滚动区，无独立横溢出）
    expect(SRC.indexOf("SubagentHistorySection\n")).toBeGreaterThan(SRC.indexOf("overviewPhaseGroups(data)"));
  });

  it("源码契约：撤销窗口取服务端 ttl 与 8 秒上限的最小值；撤销条走 role=status；无横溢出容器 min-w-0", () => {
    expect(SRC).toContain("Math.min(res.undo_ttl_s ?? HISTORY_UNDO_TTL_S, HISTORY_UNDO_TTL_S)");
    expect(SRC).toContain('role="status"');
    expect(SRC).toContain('aria-live="polite"');
    expect(SRC).toContain('className="mt-5 min-w-0"');
    expect(SRC).toContain("focus-visible:outline");
  });
});
