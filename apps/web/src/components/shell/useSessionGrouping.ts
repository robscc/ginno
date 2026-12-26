"use client";

import { useEffect, useMemo, useState } from "react";
import { hiddenSessionIds } from "@/lib/sessionVisibility";
import type { AgentConfig, FolderEntry, SessionMeta, WorkflowRun } from "@/lib/types";

export type GroupView = "agent" | "time" | "project";

/** 智能体视图每组默认展示条数（P01-02：初显 5 条，展开后全部）。 */
export const AGENT_GROUP_PREVIEW = 5;

/** 没有本地身份的主行（升级前的旧会话/历史身份缺失）落到的组。 */
export const UNASSIGNED_GROUP = "__unassigned__";

export interface AgentGroup {
  /** 稳定键：本地 agent id / `peer:<name>` / UNASSIGNED_GROUP。 */
  key: string;
  agentId: string | null;
  peerName: string | null;
  /** 展示名：角色名 / 远端节点名 / 「未分配」由调用方本地化。 */
  name: string;
  color?: string;
  icon?: string;
  rows: SessionMeta[];
}

/** 智能体视图分组（纯计算）：组序 = 用户排序，其后远端节点组（按名），最后
 * 「未分配」。空组保留（它就是「在这个人名下开始」的入口）。 */
export function computeAgentGroups(rows: SessionMeta[], agents: AgentConfig[]): AgentGroup[] {
  const byKey = new Map<string, SessionMeta[]>();
  for (const s of rows) {
    const key = agentGroupKeyOf(s);
    const list = byKey.get(key);
    if (list) list.push(s);
    else byKey.set(key, [s]);
  }
  const out: AgentGroup[] = [];
  for (const a of agents) {
    out.push({
      key: a.id, agentId: a.id, peerName: null, name: a.name,
      color: a.color, icon: a.icon, rows: byKey.get(a.id) ?? [],
    });
  }
  const peerKeys: string[] = [];
  for (const key of byKey.keys()) {
    if (key.startsWith("peer:")) peerKeys.push(key);
  }
  peerKeys.sort();
  for (const key of peerKeys) {
    const name = key.slice(5);
    out.push({ key, agentId: null, peerName: name, name, color: "cyan", rows: byKey.get(key)! });
  }
  if (byKey.has(UNASSIGNED_GROUP)) {
    out.push({ key: UNASSIGNED_GROUP, agentId: null, peerName: null, name: "", rows: byKey.get(UNASSIGNED_GROUP)! });
  }
  return out;
}

/** 主行的归属（P01：远端优先于本地残留 agent_id，历史身份缺失进未分配）。 */
export function agentGroupKeyOf(s: SessionMeta): string {
  if (s.remote_peer || s.remote_peer_name) return `peer:${s.remote_peer_name || s.remote_peer}`;
  return s.agent_id || UNASSIGNED_GROUP;
}

// 最近 7 天的时间分组窗口。自动归档的会话有新活动时也按这个窗口回到正常分组。
export const SIDEBAR_ACTIVE_WINDOW = 7 * 86400;
// 「一键归档」只碰超过 14 天没动静、且还没归档的非置顶会话。
export const ARCHIVE_ALL_AFTER = 14 * 86400;

export type TimeGroup = "Today" | "Yesterday" | "Last7" | "Earlier";

export interface SessionGroupingInput {
  sessions: SessionMeta[];
  workflowRuns: WorkflowRun[];
  /** C+ 方案③：侧栏按 agent 筛选会话（null = 全部）。 */
  agentFilter: string | null;
  folders: FolderEntry[] | null;
  groupView: GroupView;
  /** 智能体视图的分组顺序（用户排序，P01：分组按用户排序）。 */
  agents: AgentConfig[];
  /** 归档区多选：普通选中集合（只有落在归档子集里的才归 restore/delete 用）。 */
  selected: Set<string>;
  /** 项目视图里「未分组」的本地化展示名。 */
  ungroupedLabel: string;
}

export interface SessionGrouping {
  hiddenIds: Set<string>;
  visibleSessions: SessionMeta[];
  childrenOf: Map<string, SessionMeta[]>;
  runsOf: Map<string, WorkflowRun[]>;
  descendantCount: (id: string) => number;
  sortedSessions: SessionMeta[];
  pinnedSessions: SessionMeta[];
  unpinnedSessions: SessionMeta[];
  isArchived: (s: SessionMeta) => boolean;
  activeUnpinned: SessionMeta[];
  archivedSessions: SessionMeta[];
  selectedArchivedIds: string[];
  archivedMonthGroups: Array<[string, SessionMeta[]]>;
  sessionGroups: Array<[TimeGroup, SessionMeta[]]>;
  projectGroups: Array<[string, SessionMeta[]]>;
  /** 智能体视图：按归属分组的主行（置顶不在组内重复，置顶区单独呈现）。 */
  agentGroups: AgentGroup[];
  archiveCandidates: SessionMeta[];
}

/**
 * 与时间无关的结构索引（PERF-10C）：只依赖 sessions / workflowRuns /
 * agentFilter，hook 里按这三个输入的引用 memo，流式渲染等高频重渲染不再
 * 重建。全部 O(n)/O(n log n)：父子、运行挂载、可见父判定、按 id 选中查询
 * 都走 Set/Map，不再对每个子会话/运行 `visibleSessions.some` 或
 * `sessions.find` 做嵌套扫描。
 */
interface GroupingStructure {
  hiddenIds: Set<string>;
  visibleSessions: SessionMeta[];
  childrenOf: Map<string, SessionMeta[]>;
  runsOf: Map<string, WorkflowRun[]>;
  descendantCount: (id: string) => number;
  sortedSessions: SessionMeta[];
  pinnedSessions: SessionMeta[];
  unpinnedSessions: SessionMeta[];
  sessionById: Map<string, SessionMeta>;
  /**
   * 未来会让「时间相关派生」发生变化的边界（ms，升序去重）：本地午夜
   * （Today/Yesterday/Last7/Earlier 迁移）、自动归档 7 天阈值、一键归档
   * 14 天候选阈值。hook 用它做两件事：判定时间派生 memo 是否需要失效，
   * 以及安排定时器在下一个边界触发重渲染（空闲侧栏也能跨日刷新）。
   */
  boundaries: number[];
  /** 结构索引建立时的时刻（ms）；作为第 0 个时间区间的等效 now。 */
  createdAt: number;
}

/** 时间相关派生需要的输入（与结构输入分开，便于精准 memo）。 */
interface TimeInput {
  selected: Set<string>;
  folders: FolderEntry[] | null;
  groupView: GroupView;
  agents: AgentConfig[];
  ungroupedLabel: string;
}

// 结构索引长期不变（会话列表未变）时也要能持续跨日刷新；400 天覆盖 >1 年。
const MIDNIGHT_HORIZON_DAYS = 400;
const MAX_TIMEOUT_MS = 2_147_483_647;

function computeBoundaries(sessions: SessionMeta[], nowMs: number): number[] {
  const out: number[] = [];
  // 本地午夜边界：Today→Yesterday→Last7→Earlier 只在跨日时迁移。
  const d = new Date(nowMs);
  const y = d.getFullYear();
  const m = d.getMonth();
  const day = d.getDate();
  for (let i = 1; i <= MIDNIGHT_HORIZON_DAYS; i++) {
    out.push(new Date(y, m, day + i).getTime());
  }
  for (const s of sessions) {
    const updated = s.updated ?? 0;
    if (s.archived === true) {
      // archived_auto 的会话在 nowSec - updated > WINDOW 时从不归档变归档；
      // nowSec 是向下取整的秒，所以翻转发生在 updated + WINDOW + 1 秒。
      if (s.archived_auto === true) {
        out.push((updated + SIDEBAR_ACTIVE_WINDOW + 1) * 1000);
      }
    } else {
      // 一键归档候选：nowSec - updated > ARCHIVE_ALL_AFTER。
      out.push((updated + ARCHIVE_ALL_AFTER + 1) * 1000);
    }
  }
  const future = out.filter((t) => t > nowMs).sort((a, b) => a - b);
  const uniq: number[] = [];
  for (const t of future) {
    if (uniq.length === 0 || uniq[uniq.length - 1] !== t) uniq.push(t);
  }
  return uniq;
}

/** 已过去的边界个数（二分；boundaries 升序）。 */
function countPassedBoundaries(boundaries: number[], nowMs: number): number {
  let lo = 0;
  let hi = boundaries.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (boundaries[mid] <= nowMs) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function buildDescendantCounter(childrenOf: Map<string, SessionMeta[]>): (id: string) => number {
  // 嵌套子代理的 +N 尾标与级联删除确认会反复调用 descendantCount；按 id 缓存
  // 结果，避免每次调用重新遍历整棵子树。
  const cache = new Map<string, number>();
  const count = (id: string, seen: Set<string>): number => {
    const hit = cache.get(id);
    if (hit !== undefined) return hit;
    let n = 0;
    for (const c of childrenOf.get(id) ?? []) {
      if (seen.has(c.id)) continue;
      seen.add(c.id);
      n += 1 + count(c.id, seen);
    }
    cache.set(id, n);
    return n;
  };
  return (id: string) => count(id, new Set([id]));
}

function computeStructure(
  sessions: SessionMeta[],
  workflowRuns: WorkflowRun[],
  agentFilter: string | null,
  nowMs: number,
  collectBoundaries: boolean,
): GroupingStructure {
  // Sidebar sessions: activity-day groups, newest activity first. `updated`
  // is bumped per turn server-side, so it tracks last use, not creation.
  // C+ 方案③：agent 筛选作用于分组前的列表，分组/排序逻辑不变。
  //
  // subagent 树（subagent-design.md §6.1）：先按活动日分主行，再把子会话
  // （type==="subagent"）按 parent_session_id 挂到父行下嵌套渲染。子会话不进
  // 天分组——它的活动不应顶起父会话的排序（设计文档开放问题 2 的 UI 侧答案）。
  // 影子/团队空间会话与其整条子树一并隐藏（sessionVisibility）：定时任务拉起
  // 的 subagent 父行是隐藏的影子会话，若走下面孤儿回退会漏进主侧栏。
  const hiddenIds = hiddenSessionIds(sessions);
  const peerFilter = agentFilter?.startsWith("peer:") ? agentFilter.slice(5) : null;
  const visibleSessions: SessionMeta[] = [];
  const visibleIds = new Set<string>();
  for (const s of sessions) {
    if (hiddenIds.has(s.id)) continue;
    if (agentFilter) {
      // peer:<name>（2026-11-21 远程 agent 过滤）：A2A 远程会话按
      // remote_peer_name 归 chip；其余键 = 本地 agent id。
      if (peerFilter !== null ? s.remote_peer_name !== peerFilter : s.agent_id !== agentFilter) continue;
    }
    visibleSessions.push(s);
    visibleIds.add(s.id);
  }
  // 父 id → 直属子会话（按创建时间倒序——最新的在最上，与主列表
  // updated 倒序的阅读方向一致；2026-10-12 用户定稿）。状态分节在渲染
  // 层保序，即每节内也是新→旧。
  const childrenOf = new Map<string, SessionMeta[]>();
  for (const s of visibleSessions) {
    if ((s.type !== "subagent" && s.type !== "delegation") || !s.parent_session_id) continue;
    const list = childrenOf.get(s.parent_session_id);
    if (list) list.push(s);
    else childrenOf.set(s.parent_session_id, [s]);
  }
  for (const list of childrenOf.values()) {
    list.sort((a, b) => (b.created ?? 0) - (a.created ?? 0));
  }
  // workflow 运行伪条目：把 present_in_session_id 指向可见父会话的运行挂在
  // 父行下（孤儿运行/被筛选掉的父会话不渲染），按开始时间正序，与子会话行
  // 的排列方式一致。可见父判定走 visibleIds（原为每个运行 some 扫全表）。
  const runsOf = new Map<string, WorkflowRun[]>();
  for (const r of workflowRuns) {
    const pid = r.present_in_session_id;
    if (!pid || !visibleIds.has(pid)) continue;
    const list = runsOf.get(pid);
    if (list) list.push(r);
    else runsOf.set(pid, [r]);
  }
  for (const list of runsOf.values()) {
    list.sort((a, b) => a.started - b.started);
  }
  // 全部后代数（嵌套子代理的 +N 尾标与级联删除确认文案共用）。
  const descendantCount = buildDescendantCounter(childrenOf);
  // 父在本列表可见（未被筛选掉/未删除）的子会话才嵌套；孤儿子会话退回
  // 天分组顶层渲染，避免凭空消失。
  const topLevel: SessionMeta[] = [];
  for (const s of visibleSessions) {
    if (
      (s.type === "subagent" || s.type === "delegation") &&
      s.parent_session_id &&
      visibleIds.has(s.parent_session_id)
    ) {
      continue;
    }
    topLevel.push(s);
  }
  const sortedSessions = topLevel.sort(
    (a, b) => Number(!!b.pinned) - Number(!!a.pinned) || (b.updated ?? 0) - (a.updated ?? 0),
  );
  // 显式置顶的会话独立成组，排在天分组之上，不受活动日分组影响。
  const pinnedSessions: SessionMeta[] = [];
  const unpinnedSessions: SessionMeta[] = [];
  for (const s of sortedSessions) {
    if (s.pinned) pinnedSessions.push(s);
    else unpinnedSessions.push(s);
  }
  // 归档区多选按 id 找会话（原为每个选中 id 线性 find 全表）；保留「首个
  // 同名会话生效」的语义（与 Array.prototype.find 一致）。
  const sessionById = new Map<string, SessionMeta>();
  for (const s of sessions) {
    if (!sessionById.has(s.id)) sessionById.set(s.id, s);
  }
  return {
    hiddenIds,
    visibleSessions,
    childrenOf,
    runsOf,
    descendantCount,
    sortedSessions,
    pinnedSessions,
    unpinnedSessions,
    sessionById,
    boundaries: collectBoundaries ? computeBoundaries(sessions, nowMs) : [],
    createdAt: nowMs,
  };
}

function computeTimeDependent(
  structure: GroupingStructure,
  { selected, folders, groupView, agents, ungroupedLabel }: TimeInput,
  nowMs: number,
): SessionGrouping {
  const {
    hiddenIds,
    visibleSessions,
    childrenOf,
    runsOf,
    descendantCount,
    sortedSessions,
    pinnedSessions,
    unpinnedSessions,
    sessionById,
  } = structure;
  const nowSec = Math.floor(nowMs / 1000);
  // 手动归档立即生效。自动归档的会话在重新活跃后回到普通分组。
  // 每个会话只判定一次（原先 activeUnpinned / archivedSessions / 多选三处各算）。
  const archivedFlags = new Map<SessionMeta, boolean>();
  const isArchived = (s: SessionMeta): boolean => {
    const cached = archivedFlags.get(s);
    if (cached !== undefined) return cached;
    const flag =
      !s.pinned && s.archived === true &&
      (s.archived_auto !== true || nowSec - (s.updated ?? 0) > SIDEBAR_ACTIVE_WINDOW);
    archivedFlags.set(s, flag);
    return flag;
  };
  const activeUnpinned: SessionMeta[] = [];
  const archivedSessions: SessionMeta[] = [];
  for (const s of unpinnedSessions) {
    if (isArchived(s)) archivedSessions.push(s);
    else activeUnpinned.push(s);
  }
  // 归档区多选：普通行同样可勾选，但「恢复所选/删除所选」只针对归档子集。
  const selectedArchivedIds: string[] = [];
  for (const id of selected) {
    const s = sessionById.get(id);
    if (s && isArchived(s)) selectedArchivedIds.push(id);
  }
  // 归档列表按 YYYY-MM 分组（updated 的本地月份），最新月份在前。
  const archivedByMonth = new Map<string, SessionMeta[]>();
  for (const s of archivedSessions) {
    const d = new Date((s.updated ?? s.created ?? 0) * 1000);
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    const list = archivedByMonth.get(key);
    if (list) list.push(s);
    else archivedByMonth.set(key, [s]);
  }
  const archivedMonthGroups: Array<[string, SessionMeta[]]> = [...archivedByMonth.entries()].sort(
    (a, b) => (a[0] < b[0] ? 1 : -1),
  );
  // 天分组：单次遍历 activeUnpinned（保持其顺序），每个会话只构造一次日期。
  // 原实现每个会话在四个 filter 里各算一次 groupOf（4 次 Date + 4 次 dayStart）。
  const dayStart = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const todayMs = dayStart(new Date(nowMs));
  const yesterdayCutoff = todayMs - 86400000;
  const last7Cutoff = todayMs - SIDEBAR_ACTIVE_WINDOW * 1000;
  const buckets: Record<TimeGroup, SessionMeta[]> = {
    Today: [],
    Yesterday: [],
    Last7: [],
    Earlier: [],
  };
  for (const s of activeUnpinned) {
    const day = dayStart(new Date((s.updated ?? s.created) * 1000));
    const group: TimeGroup =
      day >= todayMs ? "Today" :
      day >= yesterdayCutoff ? "Yesterday" :
      // 2–7 天：仍算「最近」，8 天以上落到 Earlier（再交给归档判断）。
      day >= last7Cutoff ? "Last7" : "Earlier";
    buckets[group].push(s);
  }
  const sessionGroups: Array<[TimeGroup, SessionMeta[]]> = [
    ["Today", buckets.Today],
    ["Yesterday", buckets.Yesterday],
    ["Last7", buckets.Last7],
    ["Earlier", buckets.Earlier],
  ];

  // P1-2 项目视图：按 primary_folder 对应的文件夹名分组（名字来自 listFolders
  // 缓存）；没挂载或库里已不存在的 id 归「未分组」。activeUnpinned 已按活动
  // 倒序，Map 的插入顺序因此就是「最近有活动的项目在前」，未分组永远垫底。
  let projectGroups: Array<[string, SessionMeta[]]> = [];
  if (groupView === "project") {
    const folderNames = new Map<string, string>();
    for (const f of folders ?? []) folderNames.set(f.id, f.name || f.path || f.id);
    const byName = new Map<string, SessionMeta[]>();
    for (const s of activeUnpinned) {
      const name = s.primary_folder ? folderNames.get(s.primary_folder) : undefined;
      const key = name || ungroupedLabel;
      const list = byName.get(key);
      if (list) list.push(s);
      else byName.set(key, [s]);
    }
    const entries = [...byName.entries()];
    const ungroupedAt = entries.findIndex(([name]) => name === ungroupedLabel);
    if (ungroupedAt >= 0) entries.push(...entries.splice(ungroupedAt, 1));
    projectGroups = entries;
  }

  const agentGroups = groupView === "agent" ? computeAgentGroups(activeUnpinned, agents) : [];

  // P1-1 一键归档的候选：Earlier 里超过 14 天无活动、还没归档的非置顶会话。
  const archiveCandidates = activeUnpinned.filter(
    (s) => s.archived !== true && nowSec - (s.updated ?? 0) > ARCHIVE_ALL_AFTER,
  );

  return {
    hiddenIds,
    visibleSessions,
    childrenOf,
    runsOf,
    descendantCount,
    sortedSessions,
    pinnedSessions,
    unpinnedSessions,
    isArchived,
    activeUnpinned,
    archivedSessions,
    selectedArchivedIds,
    archivedMonthGroups,
    sessionGroups,
    projectGroups,
    agentGroups,
    archiveCandidates,
  };
}

/**
 * 侧栏分组派生的纯函数版本（给定 nowMs，便于等价性回归与合成基准）：
 * agent 筛选 → 隐藏子树过滤 → 子会话/运行挂载 → 置顶/天分组/项目分组/
 * 归档分组。语义与历史内联实现逐项一致。
 */
export function computeSessionGrouping(
  input: SessionGroupingInput,
  nowMs: number = Date.now(),
): SessionGrouping {
  // 纯函数调用方自己提供 nowMs，不需要时间边界表（hook 才需要定时失效）。
  const structure = computeStructure(input.sessions, input.workflowRuns, input.agentFilter, nowMs, false);
  return computeTimeDependent(structure, input, nowMs);
}

/**
 * 侧栏的分组派生数据（纯计算，无状态）：agent 筛选 → 隐藏子树过滤 → 子会话/
 * 运行挂载 → 置顶/天分组/项目分组/归档分组。原先是 AppShell 渲染体内的一段
 * 内联推导，抽出来只为收窄壳文件；语义与求值顺序保持不变。
 *
 * PERF-10C：
 * - 结构索引按 sessions/workflowRuns/agentFilter 引用 memo，O(n²) 嵌套查找
 *   改为 Set/Map 单次索引。
 * - 时间相关派生按「已过去的时间边界数」memo：边界不变时复用上次结果，
 *   跨日/归档阈值到点自动失效，并在下一个边界安排一次定时重渲染，空闲侧栏
 *   也能跨日刷新。
 */
export function useSessionGrouping({
  sessions,
  workflowRuns,
  agentFilter,
  folders,
  groupView,
  agents,
  selected,
  ungroupedLabel,
}: SessionGroupingInput): SessionGrouping {
  const structure = useMemo(
    () => computeStructure(sessions, workflowRuns, agentFilter, Date.now(), true),
    [sessions, workflowRuns, agentFilter],
  );
  const passed = countPassedBoundaries(structure.boundaries, Date.now());
  const grouping = useMemo(() => {
    // 取「当前所处时间区间」的起点作为等效 now：区间内没有边界，所有时间相关
    // 判定（跨日/7 天自动归档/14 天候选）结果与当前时刻一致，因此 passed 可
    // 直接作为 memo 依赖，无需每秒重算。
    const effectiveNow = passed === 0 ? structure.createdAt : structure.boundaries[passed - 1];
    return computeTimeDependent(
      structure,
      { selected, folders, groupView, agents, ungroupedLabel },
      effectiveNow,
    );
  }, [structure, selected, folders, groupView, agents, ungroupedLabel, passed]);
  // 时间边界（本地午夜 / 自动归档阈值）到点触发一次重渲染：passed 随之变化，
  // 上面的时间派生 memo 失效并重算，侧栏无需用户操作即可跨日刷新。
  const nextBoundary = structure.boundaries[passed];
  const [, setClock] = useState(0);
  useEffect(() => {
    if (nextBoundary === undefined) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const arm = () => {
      const delay = nextBoundary - Date.now();
      if (delay > MAX_TIMEOUT_MS) return;
      timer = setTimeout(() => {
        // 定时器提前触发（系统时钟调整/休眠恢复）时继续等到边界真正过去。
        if (Date.now() < nextBoundary) {
          arm();
          return;
        }
        setClock((n) => n + 1);
      }, Math.max(0, delay) + 50);
    };
    arm();
    return () => {
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [nextBoundary]);
  return grouping;
}
