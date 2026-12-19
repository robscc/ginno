"use client";

/**
 * 发起智能体标签（P13 §8.2）——任务行与详情共用。
 *
 * 可达性/布局纪律（ui-ux-pro-max：chip/badge overflow、active state、状态不能
 * 只靠颜色）：
 * - 标签是真正的 `<button>`（不能嵌在行的 `<button>` 里——TaskRow 已把行头
 *   拆成兄弟节点），`aria-pressed` 表达选中，`title` 给全文（长名称可查）；
 * - 文案 `min-w-0 whitespace-nowrap truncate`、图标 `shrink-0`、集合
 *   `flex-wrap`：40 字角色名不挤掉状态列或操作菜单；
 * - 失效/快照/归档用文字说明 + 图标差异表达，不只用颜色；
 * - 文字一律 `text-muted`（不用 `text-faint`）：11px 小字在明/暗主题下都要
 *   ≥4.5:1（e2e test_packaged_ui_task_origin_tags 用 computed style 实算）；
 *   半透明底（`bg-base/60`）叠在深色行上会把对比度压到 4.5 以下，改用实色。
 */

import { Archive, Bot, CircleHelp, UserRound, UserX, Users } from "lucide-react";
import type { TaskOriginView } from "@/lib/runtime";
import { originLabel, type Tr } from "@/lib/taskCenter";

export const TASK_ORIGIN_TAG_TESTID = "task-origin-tag";

function OriginIcon({ kind, missing }: { kind: TaskOriginView["kind"]; missing: boolean }) {
  const cls = "h-3 w-3 shrink-0";
  if (missing) return <UserX className={cls} aria-hidden="true" />;
  if (kind === "member" || kind === "agent") return <UserRound className={cls} aria-hidden="true" />;
  if (kind === "team") return <Users className={cls} aria-hidden="true" />;
  if (kind === "system") return <Bot className={cls} aria-hidden="true" />;
  return <CircleHelp className={cls} aria-hidden="true" />;
}

export function TaskOriginTag({ origin, active, onClick, tr }: {
  origin: Partial<TaskOriginView> | null | undefined;
  /** 选中态（当前列表正按此身份筛选）。 */
  active?: boolean;
  /** 不传 = 只读展示（如详情面板），传了即可点击筛选。 */
  onClick?: () => void;
  tr: Tr;
}) {
  const label = originLabel(origin, tr);
  const kind = origin?.kind ?? "unknown";
  const missing = Boolean(origin?.agent_missing);
  const icon = <OriginIcon kind={kind} missing={missing} />;
  const archived = Boolean(origin?.agent_archived);
  const text = (
    <>
      {icon}
      <span className="min-w-0 truncate">{label.name}</span>
      {archived && <Archive className="h-3 w-3 shrink-0" aria-hidden="true" />}
    </>
  );
  const team = label.team ? (
    <span
      data-testid="task-origin-team"
      className="min-w-0 max-w-[6rem] truncate rounded border border-line bg-card px-1.5 py-0.5 text-[11px] text-muted sm:max-w-[10rem]"
      title={label.team}
    >
      {label.team}
    </span>
  ) : null;
  const note = label.note ? (
    <span className="min-w-0 truncate text-[11px] text-muted" title={label.note}>{label.note}</span>
  ) : null;

  return (
    <span
      className="flex min-w-0 flex-wrap items-center justify-end gap-x-1.5 gap-y-1"
      data-testid="task-origin"
      data-origin-kind={kind}
    >
      {onClick ? (
        <button
          type="button"
          data-testid={TASK_ORIGIN_TAG_TESTID}
          aria-pressed={active ?? false}
          aria-label={label.full}
          title={label.full}
          onClick={onClick}
          className={`inline-flex min-w-0 max-w-[9rem] items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition-colors sm:max-w-[14rem] focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet ${
            active
              ? "border-violet bg-violet/15 text-txt"
              : "border-line bg-card text-muted hover:border-violet hover:text-txt"
          }`}
        >
          {text}
        </button>
      ) : (
        <span
          data-testid="task-origin-tag"
          title={label.full}
          className="inline-flex min-w-0 max-w-[9rem] items-center gap-1 rounded-full border border-line bg-card px-2 py-0.5 text-[11px] text-muted sm:max-w-[14rem]"
        >
          {text}
        </span>
      )}
      {team}
      {note}
      {/* 同名短 ID 的全文：id 本体放进 visually-hidden 文本，读屏可读 */}
      {origin?.name_duplicate && origin.agent_id ? (
        <span className="sr-only">{origin.agent_id}</span>
      ) : null}
    </span>
  );
}

/** 筛选条里的分面 chip：名称 + 计数（0 隐藏、>99 → 99+，title/aria-label 给实际值）。 */
export function TaskOriginFacetChip({ name, total, active, onClick, title }: {
  name: string;
  total: number;
  active: boolean;
  onClick: () => void;
  title: string;
}) {
  const badge = total > 99 ? "99+" : String(total);
  return (
    <button
      type="button"
      data-testid="task-origin-facet"
      aria-pressed={active}
      aria-label={`${title} · ${total}`}
      title={`${title} · ${total}`}
      onClick={onClick}
      className={`inline-flex min-w-0 max-w-[12rem] items-center gap-1.5 rounded-full border px-2.5 py-1 text-[12px] sm:max-w-[16rem] transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet ${
        active ? "border-violet bg-violet/15 text-txt" : "border-line bg-card text-muted hover:border-violet hover:text-txt"
      }`}
    >
      <span className="min-w-0 truncate">{name}</span>
      <span
        data-testid="task-origin-facet-total"
        className="shrink-0 rounded-full bg-card px-1.5 font-mono text-[10.5px] tabular-nums text-muted"
        title={String(total)}
      >
        {badge}
      </span>
    </button>
  );
}
