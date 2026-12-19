"use client";

import type { ReactNode } from "react";

/**
 * 右栏主要面板的统一面板头（docs/design/ui-style.md「右侧面板」）：
 * 标题 + 计数 + 右侧动作共用 12px 左右边距和同一最小高度，让运行 / 产物 /
 * 工作流 / 记忆 / 总结切换时标题不跳位。
 *
 * 尺寸只读全局变量并带回退，不写死新魔法数：
 *   --ui-panel-pad  左右边距（回退 12px）
 *   --ui-control-h  单行控件高度（面板头 = 控件高 + 4px，回退 36px）
 *   --ui-font       导航与控件文字（回退 0.8125rem）
 */
export const PANEL_PAD = "var(--ui-panel-pad, 12px)";
export const PANEL_HEAD_MIN = "calc(var(--ui-control-h, 32px) + 4px)";
export const UI_FONT = "var(--ui-font, 0.8125rem)";

/** 面板正文（列表 / 横幅）的左右边距类，与 PanelHeader 对齐。 */
export const PANEL_PAD_X = "px-[var(--ui-panel-pad,12px)]";

export function PanelHeader({
  icon,
  title,
  count,
  countLabel,
  actions,
  style,
}: {
  icon?: ReactNode;
  title: ReactNode;
  count?: ReactNode;
  countLabel?: string;
  actions?: ReactNode;
  style?: React.CSSProperties;
}) {
  return (
    <div
      data-panel-header=""
      className={`flex shrink-0 items-center gap-2 pb-2 pt-1 ${PANEL_PAD_X}`}
      style={{ minHeight: PANEL_HEAD_MIN, ...style }}
    >
      {icon}
      <span className="min-w-0 truncate font-semibold text-txt" style={{ fontSize: UI_FONT }}>
        {title}
      </span>
      {count !== undefined && count !== null && (
        <span
          className="shrink-0 rounded-full bg-card2 px-2 py-0.5 text-[11px] tabular-nums text-muted"
          aria-label={countLabel}
          data-testid="panel-header-count"
        >
          {count}
        </span>
      )}
      {actions && <div className="ml-auto flex shrink-0 items-center gap-1">{actions}</div>}
    </div>
  );
}
