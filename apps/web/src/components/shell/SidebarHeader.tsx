"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";
import { Archive, Plus, Search, X } from "lucide-react";
import { useRef } from "react";
import { useElementWidth } from "@/components/shell/useElementWidth";
import s from "./SidebarSearchRow.module.css";
import { AgentIcon } from "@/components/icons";
import { agentHex } from "@/lib/theme";
import type { AgentConfig } from "@/lib/types";
import type { GroupView } from "@/components/shell/useSessionGrouping";
import { DevBuildBadge } from "@/components/devswap/DevBuildBadge";
import { HotSwapButton } from "@/components/devswap/HotSwapButton";

/** 搜索行可用宽度 ≤ 此值时全局入口收起文字（200px 侧栏）。 */
const SEARCH_NARROW_WIDTH = 236;

export interface SidebarHeaderProps {
  groupView: GroupView;
  onGroupViewChange: (v: GroupView) => void;
  /** 同级双入口（P01）：「智能体｜团队」，团队为原 /team 路由。 */
  space: "agents" | "team";
  teamHref: string;
  /** 团队待处理徽标（needs/blocked）；由调用方用 useTeamBadge 提供。 */
  teamBadge?: { needs: number; blocked: number } | null;
  teamLabel: string;
  agentsSpaceLabel: string;
  onAgentsSpace: () => void;
  /** 一键归档候选数（Earlier 里 >14 天无活动且未归档的非置顶会话）。 */
  archiveCandidatesCount: number;
  bulkBusy: boolean;
  onArchiveAll: () => void;
  selectMode: boolean;
  onToggleSelectMode: () => void;
  onNewSession: () => void;
  onSearch: () => void;
  agents: AgentConfig[];
  /** A2A 远程 peer 名（2026-11-21）：远程会话聚合出的 peer chips，过滤键
   * peer:<name>，与本地 agent chips 同一 agentFilter 通道。 */
  peers: string[];
  agentFilter: string | null;
  onAgentFilterChange: (id: string | null) => void;
  /** 就地过滤（2026-11-18 旅程走查 P1-3）：213 会话规模下 ⌘K 全局搜索之外，
   * 侧栏内按标题（contains > 拼音首字母 > 子序列）快速缩小列表。 */
  filterInput: React.RefObject<HTMLInputElement>;
  filterQuery: string;
  onFilterQueryChange: (v: string) => void;
  filteredCount: number;
  totalCount: number;
  /** 会话分组/归档区等滚动内容（放在滚动视口内、主操作与筛选 chips 之后）。 */
  children: React.ReactNode;
  /** 滚动视口的 ref 与滚动回调（P01-01 双入口往返：应用壳按空间记忆/恢复滚动
   *  位置——窄屏侧栏 display:none 时浏览器会把 scrollTop 归零）。 */
  scrollRef?: React.Ref<HTMLDivElement>;
  onScroll?: React.UIEventHandler<HTMLDivElement>;
}

/**
 * 侧栏顶部：品牌 + 视图/批量工具条，然后是滚动视口内的主操作与会话检索入口、
 * C+ 方案③ 的 agent 筛选 chips。滚动视口本身也在这里开，children 直接接在其
 * 后——保证 aside 内仍是「品牌 → 工具条 → 滚动区 → 提示/批量条 → 页脚」的
 * 同一 DOM 结构。
 */
export function SidebarHeader({
  groupView,
  onGroupViewChange,
  space,
  teamHref,
  teamBadge,
  teamLabel,
  agentsSpaceLabel,
  onAgentsSpace,
  archiveCandidatesCount,
  bulkBusy,
  onArchiveAll,
  selectMode,
  onToggleSelectMode,
  onNewSession,
  onSearch,
  agents,
  peers,
  agentFilter,
  onAgentFilterChange,
  filterInput,
  filterQuery,
  onFilterQueryChange,
  filteredCount,
  totalCount,
  children,
  scrollRef,
  onScroll,
}: SidebarHeaderProps) {
  const t = useTranslations("shell");
  const searchRef = useRef<HTMLDivElement>(null);
  const searchWidth = useElementWidth(searchRef);
  // 侧栏可用宽度不足时，全局入口只留快捷键（可访问名称不变）。
  const searchNarrow = searchWidth > 0 && searchWidth <= SEARCH_NARROW_WIDTH;
  return (
    <>
      {/* 同级双入口（agent 产品方案 P01）：智能体与团队等高、同级、同一可达性；
          只标当前项。团队保留原路由与原页面，这里只做入口。 */}
      <div role="tablist" aria-label={t("space.label")} className="mx-3 mt-3 inline-flex w-fit gap-0.5 rounded-md border border-line bg-panel p-0.5">
        {([
          ["agents", agentsSpaceLabel, onAgentsSpace],
          ["team", teamLabel, () => undefined],
        ] as const).map(([key, label, onPress]) => {
          const selected = space === key;
          const cls = `min-h-6 rounded px-1.5 text-xs leading-4 transition-colors ${
            selected ? "bg-card2 font-medium text-txt" : "text-muted hover:text-txt"
          }`;
          // 已在个人空间时点击「智能体」是 no-op：不清草稿人、不重置选中项（P01-01）。
          return key === "team" ? (
            // 客户端路由（P01-01）：整页跳转会丢掉首页草稿与选中项；Link 保住
            // 应用状态，返回个人时草稿/滚动容器所在的应用壳不重载。团队页仍是 /team。
            <Link key={key} role="tab" aria-selected={selected} href={teamHref} className={`${cls} flex items-center justify-center gap-0.5`}>
              {label}
              {/* Beta 标 + 待处理徽标（backlog P1-17）：入口上移后随页签走，口径不变。 */}
              <span className="shrink-0 rounded border border-amber-500/50 bg-amber-500/10 px-0.5 text-[8px] font-medium uppercase leading-none tracking-wide text-amber-800 night:text-amber-400">
                {t("betaBadge")}
              </span>
              {teamBadge && teamBadge.needs > 0 && (
                <span
                  className={`shrink-0 rounded-full border px-1 text-[10px] leading-4 tabular-nums ${
                    teamBadge.blocked > 0
                      ? "border-yellow-500/40 bg-yellow-500/10 text-yellow-500"
                      : "border-violet/40 bg-violet/10 text-violet"
                  }`}
                  title={t("navDots.teamNeeds", { n: teamBadge.needs })}
                  aria-label={t("navDots.teamNeeds", { n: teamBadge.needs })}
                >
                  {teamBadge.needs > 99 ? "99+" : teamBadge.needs}
                </span>
              )}
            </Link>
          ) : (
            <button key={key} role="tab" aria-selected={selected} onClick={selected ? undefined : onPress} className={cls}>
              {label}
            </button>
          );
        })}
      </div>
      {/* brand：右侧挂 dev bundle 徽标 + 热切换入口按钮（devswap-progress-design
          §5）——dev-swap 进度/确认卡已迁 AppShell 右下角统一容器（notice-
          unification §4）；非 dev bundle 时各自渲染 null 不占位；flex-wrap 兜窄侧栏。 */}
      <div data-workspace-brand className="flex flex-wrap items-center gap-x-2 gap-y-1 px-3 pb-1 pt-2">
        {/* 鸭子 logo 恢复（2026-11-09 用户要求；侧栏已由 w-64 加宽到 w-72
            给品牌行留位）。 */}
        <img src="/icon.png" alt="" className="h-6 w-6 shrink-0" />
        <span className="text-[15px] font-semibold tracking-tight">GinnoWork</span>
        <DevBuildBadge />
        <HotSwapButton />
      </div>

      {/* 侧栏工具条（P1-1/P1-2/P1-4）：时间/项目视图切换、一键归档、多选入口 */}
      <div className="flex flex-wrap items-center gap-1 px-3 pb-1.5">
        <div role="group" aria-label={t("view.label")} className="flex max-w-full flex-wrap items-center gap-0.5 rounded-md border border-line p-0.5">
          {(["agent", "time", "project"] as const).map((v) => (
            <button
              key={v}
              aria-pressed={groupView === v}
              onClick={() => onGroupViewChange(v)}
              className={`min-h-ui-action rounded px-1.5 text-meta transition-colors [@media(pointer:coarse)]:min-h-ui-touch [@media(pointer:coarse)]:min-w-ui-touch ${
                groupView === v
                  ? "bg-card2 font-semibold text-txt"
                  : "text-muted hover:text-txt"
              }`}
            >
              {t(`view.${v}`)}
            </button>
          ))}
        </div>
        <span className="ml-auto flex items-center gap-1">
          <button
            onClick={onArchiveAll}
            disabled={!archiveCandidatesCount || bulkBusy}
            aria-label={t("bulk.archiveAll")}
            title={
              archiveCandidatesCount
                ? t("bulk.archiveAllHint", { count: archiveCandidatesCount })
                : t("bulk.archiveAllEmpty")
            }
            className="ui-action-icon rounded p-1 text-muted transition-colors hover:bg-card2 hover:text-txt disabled:cursor-default disabled:opacity-40 disabled:hover:bg-transparent"
          >
            <Archive className="h-3.5 w-3.5" />
          </button>
          <button
            onClick={onToggleSelectMode}
            title={selectMode ? t("bulk.cancel") : t("bulk.selectHint")}
            className={`min-h-ui-action rounded px-1.5 text-meta transition-colors [@media(pointer:coarse)]:min-h-ui-touch [@media(pointer:coarse)]:min-w-ui-touch ${
              selectMode
                ? "bg-card2 text-violet"
                : "text-muted hover:bg-card2 hover:text-txt"
            }`}
          >
            {selectMode ? t("bulk.cancel") : t("bulk.select")}
          </button>
        </span>
      </div>

      <div ref={scrollRef} onScroll={onScroll} className="flex-1 overflow-y-auto px-2.5 pb-2">
        {/* primary actions first (open-experience prototype) */}
        <div className="mb-1 space-y-0.5 border-b border-line pb-2">
          <button onClick={onNewSession} className="nav-item text-body" title={t("nav.newSessionHint")}>
            <Plus className="h-4 w-4 shrink-0" />
            <span className="truncate">{t("nav.newSession")}</span>
            <kbd className="ml-auto shrink-0 rounded border border-line px-1.5 py-0.5 font-mono text-[10px] text-faint">⌘N</kbd>
          </button>
          {/* 就地筛选 + 全局搜索合并为一行（新设计 2/5）：键入只筛选下方会话列表
              （标题/拼音首字母/子序列）；右侧「搜索会话 ⌘K」是全局入口。有输入时显示
              N/M 计数与清除按钮；Escape 清空。侧栏窄时入口只留图标与快捷键。 */}
          <div ref={searchRef} data-sidebar-search className={s.row}>
            <Search className={`h-3.5 w-3.5 shrink-0 ${s.icon}`} />
            <input
              ref={filterInput}
              value={filterQuery}
              onChange={(e) => onFilterQueryChange(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") onFilterQueryChange("");
              }}
              placeholder={t("filter.filterSessions")}
              aria-label={t("filter.filterSessions")}
              className={s.input}
            />
            {filterQuery && (
              <>
                <span className={s.count}>
                  {filteredCount}/{totalCount}
                </span>
                <button
                  onClick={() => {
                    onFilterQueryChange("");
                    filterInput.current?.focus();
                  }}
                  aria-label={t("filter.clear")}
                  className={s.clear}
                >
                  <X className="h-3 w-3" />
                </button>
              </>
            )}
            <button
              onClick={onSearch}
              data-sidebar-global-search
              title={`${t("nav.searchSessions")} ⌘K`}
              aria-label={t("nav.searchSessions")}
              className={s.global}
            >
              <span className={searchNarrow ? "sr-only" : s.globalLabel}>{t("nav.searchSessions")}</span>
              <kbd className={s.kbd}>⌘K</kbd>
            </button>
          </div>
        </div>

        {/* C+ 方案③：agent 筛选 chips（样式同 composer chip 行，点击已选中的取消）。
            2026-11-21：长名按最大宽度截断（max-w + truncate），全名走零延迟
            自定义 tooltip（原生 title 延迟 ~1s 太慢——用户要求 hover 快出或
            直接展示）；追加 A2A 远程 peer chips（peer:<name> 过滤键）。 */}
        <div className="flex flex-wrap gap-1 px-1 pb-2 pt-1.5">
          {agents.map((a) => {
            const sel = agentFilter === a.id;
            const hex = agentHex(a.color);
            return (
              <button
                key={a.id}
                data-sidebar-agent={a.id}
                onClick={() => onAgentFilterChange(sel ? null : a.id)}
                aria-pressed={sel}
                title={sel ? t("filter.clearAgent") : t("filter.showOnly", { name: a.name })}
                className={`group relative flex max-w-[11ch] items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition-colors ${
                  sel ? "" : "border-line bg-card text-muted hover:border-line2 hover:text-txt"
                }`}
                style={sel ? { borderColor: hex, background: hex + "1a", color: hex } : undefined}
              >
                <AgentIcon name={a.icon} className="h-4 w-4 shrink-0" style={{ color: hex }} />
                <span className="truncate">{a.name}</span>
                <span className="pointer-events-none absolute left-1/2 top-full z-30 mt-1 -translate-x-1/2 whitespace-nowrap rounded bg-black/85 px-2 py-0.5 text-[11px] text-white opacity-0 transition-opacity duration-75 group-hover:opacity-100">
                  {a.name}
                </span>
              </button>
            );
          })}
          {peers.map((name) => {
            const id = `peer:${name}`;
            const sel = agentFilter === id;
            const hex = "#0891b2"; // cyan-600：远程 peer 专用色，与本地 agent 色板区分
            return (
              <button
                key={id}
                data-sidebar-agent={id}
                onClick={() => onAgentFilterChange(sel ? null : id)}
                aria-pressed={sel}
                title={sel ? t("filter.clearAgent") : t("filter.showOnly", { name })}
                className={`group relative flex max-w-[11ch] items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition-colors ${
                  sel ? "" : "border-line bg-card text-muted hover:border-line2 hover:text-txt"
                }`}
                style={sel ? { borderColor: hex, background: hex + "1a", color: hex } : undefined}
              >
                <span className="h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: hex }} />
                <span className="truncate">{name}</span>
                <span className="pointer-events-none absolute left-1/2 top-full z-30 mt-1 -translate-x-1/2 whitespace-nowrap rounded bg-black/85 px-2 py-0.5 text-[11px] text-white opacity-0 transition-opacity duration-75 group-hover:opacity-100">
                  {name}
                </span>
              </button>
            );
          })}
        </div>

        {children}
      </div>
    </>
  );
}
