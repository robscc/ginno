"use client";

import { memo, useMemo } from "react";
import { useTranslations } from "next-intl";
import type { SessionMeta } from "@/lib/types";
import { ChevronDown, ChevronRight, Plus } from "lucide-react";
import { sidebarEmptyState } from "./sidebarSessions";
import { AgentIcon } from "@/components/icons";
import { agentHex } from "@/lib/theme";
import type { AgentConfig } from "@/lib/types";
import {
  AGENT_GROUP_PREVIEW,
  UNASSIGNED_GROUP,
  type AgentGroup,
  type GroupView,
  type TimeGroup,
} from "@/components/shell/useSessionGrouping";

/** 稳定空数组：没有子会话的行不因 `?? []` 每次渲染换新引用（行 props 稳定性）。 */
const EMPTY_CHILDREN: SessionMeta[] = [];

export interface SidebarSessionListProps {
  pinnedSessions: SessionMeta[];
  sessionGroups: Array<[TimeGroup, SessionMeta[]]>;
  projectGroups: Array<[string, SessionMeta[]]>;
  groupView: GroupView;
  agentGroups: AgentGroup[];
  /** 智能体视图里被用户展开（显示全部）的组键。 */
  expandedAgentGroups: Set<string>;
  onToggleAgentGroup: (key: string) => void;
  /** 组名 / ＋：以该智能体为草稿目标回首页（未分配组只回首页）。 */
  onOpenAgentDraft: (agentId: string | null) => void;
  /** 组名：进入该智能体首页（P02-04）；未分配组回首页。 */
  onOpenAgentHome: (agentId: string | null) => void;
  /** 智能体视图：每组首次渲染的行数上限（默认 5），测试可覆盖。 */
  agentGroupPreview?: number;
  unassignedLabel: string;
  agents: AgentConfig[];
  /** 天分组标题的本地化展示名（内部 key 保持英文）。 */
  groupLabel: Record<TimeGroup, string>;
  childrenOf: Map<string, SessionMeta[]>;
  renderSessionRow: (
    s: SessionMeta,
    depth?: number,
    childRows?: SessionMeta[],
    dimmed?: boolean,
  ) => React.ReactNode;
  ready: boolean;
  sessionsCount: number;
  visibleCount: number;
  hasQuery: boolean;
  agentFilter: string | null;
  onClearKeyword: () => void;
  onClearAgent: () => void;
  sessionError: string | null;
  onOpenSessionError: () => void;
  /** 已归档区插槽：DOM 上位于分组之后。 */
  children?: React.ReactNode;
}

/**
 * 侧栏会话列表主体：置顶组 → 天分组/项目分组 → （已归档插槽）→ 首屏骨架/
 * 空态/会话错误。分组标签与空态文案仍在 shell 命名空间下。
 */
function SidebarSessionListImpl({
  pinnedSessions,
  sessionGroups,
  projectGroups,
  agentGroups,
  expandedAgentGroups,
  onToggleAgentGroup,
  onOpenAgentDraft,
  onOpenAgentHome,
  agentGroupPreview = AGENT_GROUP_PREVIEW,
  unassignedLabel,
  agents,
  groupView,
  groupLabel,
  childrenOf,
  renderSessionRow,
  ready,
  sessionsCount,
  visibleCount,
  hasQuery,
  agentFilter,
  onClearKeyword,
  onClearAgent,
  sessionError,
  onOpenSessionError,
  children,
}: SidebarSessionListProps) {
  const t = useTranslations("shell");
  const empty = sidebarEmptyState(sessionsCount, hasQuery, agentFilter);
  // 组头按 agentId 查角色（原为每组 agents.find 线性扫描）。agents 很少变，
  // 用 Map 把 O(组数×角色数) 降到 O(组数)。
  const agentById = useMemo(() => new Map(agents.map((a) => [a.id, a])), [agents]);
  return (
    <>
      {ready && !sessionError && visibleCount === 0 && (
        <div className="px-2.5 py-2 text-body text-muted" data-sidebar-empty={empty}>
          <div role="status">
            {t(`empty.${empty}`)}
            {empty === "noSessions" && <div>{t("empty.noSessionsHint")}</div>}
          </div>
          <div className="flex flex-wrap gap-1">
            {hasQuery && <button className="ui-action text-violet hover:bg-card2" onClick={onClearKeyword}>{t("filter.clear")}</button>}
            {agentFilter && <button className="ui-action text-violet hover:bg-card2" onClick={onClearAgent}>{t("filter.clearAgent")}</button>}
          </div>
        </div>
      )}
      {/* sessions grouped by activity day（置顶组在最上） */}
      {pinnedSessions.length > 0 && (
        <div className="mb-1">
          <div className="px-2.5 pb-1 pt-3 text-[11px] font-medium text-faint">
            {t("groups.pinned")}
          </div>
          <div className="space-y-0.5">
            {pinnedSessions.map((s) => renderSessionRow(s, 0, childrenOf.get(s.id) ?? EMPTY_CHILDREN))}
          </div>
        </div>
      )}
      {groupView === "agent" && agentGroups.map((grp) => {
        // 组头：折叠箭头只折叠；组名与 ＋ 直接进入该智能体的草稿（P02）。
        // 空组保留——它就是「在这个人名下开始」的入口。
        const expanded = expandedAgentGroups.has(grp.key);
        const rows = expanded ? grp.rows : grp.rows.slice(0, agentGroupPreview);
        const more = grp.rows.length - rows.length;
        const hex = grp.agentId ? agentHex(grp.color) : grp.peerName ? "#0891b2" : undefined;
        const label = grp.key === UNASSIGNED_GROUP ? unassignedLabel : grp.name;
        const agent = grp.agentId ? agentById.get(grp.agentId) : undefined;
        const owner = agent?.name ?? label;
        return (
          <div key={grp.key} data-agent-group={grp.key} className="mb-1">
            <div className="flex min-h-9 items-center gap-0.5 pr-1">
              <button
                onClick={() => onToggleAgentGroup(grp.key)}
                aria-expanded={expanded}
                aria-label={`${label}: ${rows.length}/${grp.rows.length}`}
                className="rounded p-1 text-faint hover:bg-card2 hover:text-txt"
              >
                {expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
              </button>
              <button
                onClick={() => onOpenAgentHome(grp.agentId)}
                data-agent-group-name={grp.agentId ?? "unassigned"}
                title={owner}
                className="flex min-w-0 flex-1 items-center gap-1.5 rounded px-1 py-1 text-left text-[12px] font-medium text-txt hover:bg-card2"
              >
                {agent ? <AgentIcon name={agent.icon} className="h-4 w-4 shrink-0" style={{ color: hex }} /> : hex && <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: hex }} />}
                <span className="truncate">{label}</span>
                <span className="ml-auto shrink-0 font-mono text-[10px] text-faint">{grp.rows.length}</span>
              </button>
              {grp.agentId && (
                <button
                  onClick={() => onOpenAgentDraft(grp.agentId)}
                  aria-label={`+ ${owner}`}
                  title={`+ ${owner}`}
                  className="flex h-8 w-8 shrink-0 items-center justify-center rounded text-muted hover:bg-card2 hover:text-txt"
                >
                  <Plus className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
            <div className="space-y-0.5">
              {rows.map((s) => renderSessionRow(s, 0, childrenOf.get(s.id) ?? EMPTY_CHILDREN))}
            </div>
            {more > 0 && (
              <button
                onClick={() => onToggleAgentGroup(grp.key)}
                className="ml-6 rounded px-1 py-0.5 text-[11px] text-faint hover:text-txt"
              >
                {t("groups.showMore", { count: more })}
              </button>
            )}
          </div>
        );
      })}
      {groupView === "time"
        ? sessionGroups.map(([label, rows]) =>
            rows.length ? (
              <div key={label} className="mb-1">
                <div className="px-2.5 pb-1 pt-3 text-[11px] font-medium text-faint">
                  {groupLabel[label]}
                </div>
                <div className="space-y-0.5">
                  {rows.map((s) => renderSessionRow(s, 0, childrenOf.get(s.id) ?? EMPTY_CHILDREN))}
                </div>
              </div>
            ) : null,
          )
        : projectGroups.map(([name, rows]) => (
            <div key={name} className="mb-1">
              <div className="px-2.5 pb-1 pt-3 text-[11px] font-medium text-faint">{name}</div>
              <div className="space-y-0.5">
                {rows.map((s) => renderSessionRow(s, 0, childrenOf.get(s.id) ?? EMPTY_CHILDREN))}
              </div>
            </div>
          ))}

      {children}

      {/* 首屏骨架：ready 之前 sessions 还是空数组，直接渲染空态会在每次冷启动/
          刷新时闪一下「还没有会话」（SSR 也含这句文案）。 */}
      {!ready && (
        <div className="space-y-2 px-2.5 py-3" aria-hidden>
          {[0, 1, 2].map((i) => (
            <div key={i} className="flex items-center gap-2">
              <span className="h-3.5 w-3.5 shrink-0 animate-pulse rounded bg-line2/70" />
              <span className="h-3 flex-1 animate-pulse rounded bg-line2/50" />
            </div>
          ))}
        </div>
      )}
      {sessionError && (
        <button
          onClick={onOpenSessionError}
          title={t("session.errorHint")}
          className="mx-1 mb-3 block rounded-md border border-yellow/40 bg-yellow/10 px-2 py-1.5 text-left text-[11px] leading-snug text-yellow hover:bg-yellow/15"
        >
          {sessionError}
        </button>
      )}
    </>
  );
}

/** props 浅比较；分组数组/childrenOf 由 useSessionGrouping memo 稳定后，
 * 未变化的侧栏渲染可直接跳过列表重算。 */
export const SidebarSessionList = memo(SidebarSessionListImpl);
