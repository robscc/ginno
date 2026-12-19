"use client";

import { forwardRef, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import type { McpServerStatus } from "@/lib/runtime";
import { Toggle as McpToggle } from "@/components/ui/Toggle";
import { McpOAuthRow, type McpOAuthResult } from "./McpOAuthRow";
import { serverLine, transportBadgeClass, transportOf, type McpServerEntry } from "./mcpShared";

export type McpCardAction = "tools" | "perms" | "reconnect" | "remove";

// 服务器卡片（原型 v2 .card）：状态点 / 名称 / transport 徽章 / 单行摘要或错误 /
// 工具数 / 启停开关 / ⋮ 菜单。整卡左侧点击进详情。
// 菜单无障碍：触发钮有可读名称（menuMore）、aria-haspopup/expanded；打开后焦点进
// 第一项，Esc 关闭并把焦点还给触发钮（键盘不必靠鼠标点遮罩）。
// 开关值由父组件下发（switchOn = pending 态覆盖轮询态，见 McpSettings），
// 卡片自身不做乐观翻转——确认驱动，pending 期间控件禁用转 spinner。
export function McpServerCard({
  s,
  entry,
  switchOn,
  switchPending,
  restarting,
  onOpen,
  onAction,
  onToggle,
  oauthDisabled,
  onOAuthAuthorize,
  onOAuthComplete,
  onOAuthReset,
}: {
  s: McpServerStatus;
  entry: McpServerEntry;
  switchOn: boolean;
  switchPending: boolean;
  restarting: boolean;
  onOpen: () => void;
  onAction: (kind: McpCardAction) => void;
  onToggle: (on: boolean) => void;
  oauthDisabled?: boolean;
  onOAuthAuthorize: () => Promise<McpOAuthResult>;
  onOAuthComplete: (url: string) => Promise<McpOAuthResult>;
  onOAuthReset: () => Promise<McpOAuthResult>;
}) {
  const t = useTranslations("settings.mcp");
  const [menu, setMenu] = useState(false);
  const menuBtn = useRef<HTMLButtonElement>(null);
  const firstItem = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!menu) return;
    firstItem.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      setMenu(false);
      menuBtn.current?.focus();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [menu]);
  const transport = transportOf(entry);
  // enabled 合并视图（与统计条/详情页同口径）：status 优先，旧后端回落配置
  const enabled = s.enabled ?? entry.enabled !== false;
  const err = enabled && !s.connected ? (s.error || t("notConnected")) : null;
  const onCount = Math.max(0, s.tools - (s.disabledTools?.length ?? 0));
  return (
    <div className="relative rounded-lg border border-line bg-card transition-colors hover:border-line2">
     <div className="flex items-center gap-3 px-[var(--ui-panel-pad)] py-2">
      {/* 左侧主体：点击进详情 */}
      <button type="button" onClick={onOpen} className="flex min-w-0 flex-1 items-center gap-2.5 text-left">
        {/* 状态点：绿=已连接 红=失败（仅启用态）灰=已禁用 黄=重连中（脉冲）。
            禁用不是失败——此前 disabled 也渲染红点，用户会当成故障去点重连。 */}
        <span
          className={`h-1.5 w-1.5 shrink-0 rounded-full ${
            restarting
              ? "animate-pulse bg-yellow"
              : !enabled
                ? "bg-faint"
                : s.connected
                  ? "bg-green"
                  : "bg-red"
          }`}
        />
        <span className="min-w-0">
          <span className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-txt">{s.name}</span>
            <span
              className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase leading-none tracking-wider ${transportBadgeClass(transport)}`}
            >
              {transport}
            </span>
          </span>
          <span className="mt-0.5 block max-w-[440px] truncate font-mono text-xs text-faint">
            {serverLine(entry) || "—"}
          </span>
          {err ? (
            <span className="mt-0.5 block truncate text-xs text-red" title={err}>
              {err}
            </span>
          ) : (
            !enabled && <span className="mt-0.5 block text-xs text-faint">{t("disabledLabel")}</span>
          )}
        </span>
      </button>

      {/* 右侧：工具数 + 开关 + 菜单 */}
      <div className="relative flex shrink-0 items-center gap-2.5">
        <span className="min-w-16 text-right text-xs text-muted">
          {s.connected && enabled ? t("toolsOn", { on: onCount, total: s.tools }) : "—"}
        </span>
        <McpToggle checked={switchOn} pending={switchPending} onChange={onToggle} label={s.name} />
        <button
          ref={menuBtn}
          type="button"
          data-mcp-menu={s.name}
          aria-label={t("menuMore", { name: s.name })}
          aria-haspopup="menu"
          aria-expanded={menu}
          onClick={() => setMenu((v) => !v)}
          className="flex h-7 w-7 items-center justify-center rounded-lg text-faint transition-colors hover:bg-card2 hover:text-txt focus-visible:ring-2 focus-visible:ring-violet/60"
        >
          ⋮
        </button>
        {menu && (
          <>
            {/* 透明遮罩：点击任意处收起菜单 */}
            <div className="fixed inset-0 z-30" onClick={() => setMenu(false)} />
            <div role="menu" aria-label={t("menuLabel")} className="absolute right-0 top-8 z-40 min-w-44 rounded-lg border border-line2 bg-card2 p-1 shadow-xl">
              <MenuItem ref={firstItem} onClick={() => { setMenu(false); onOpen(); }} label={t("menuEdit")} />
              <MenuItem onClick={() => { setMenu(false); onAction("tools"); }} label={t("menuTools")} />
              <MenuItem onClick={() => { setMenu(false); onAction("perms"); }} label={t("menuPerms")} />
              <MenuItem onClick={() => { setMenu(false); onAction("reconnect"); }} label={t("menuReconnect")} />
              <hr className="mx-1 my-1 border-line" />
              <MenuItem
                danger
                onClick={() => { setMenu(false); onAction("remove"); }}
                label={t("menuRemove")}
              />
            </div>
          </>
        )}
      </div>
     </div>
      {s.oauth && (
        <McpOAuthRow s={s} disabled={oauthDisabled} onAuthorize={onOAuthAuthorize} onComplete={onOAuthComplete} onReset={onOAuthReset} />
      )}
    </div>
  );
}

const MenuItem = forwardRef<HTMLButtonElement, { label: string; onClick: () => void; danger?: boolean }>(function MenuItem(
  { label, onClick, danger },
  ref,
) {
  return (
    <button
      ref={ref}
      type="button"
      role="menuitem"
      onClick={onClick}
      className={`flex min-h-[var(--ui-action-h)] w-full items-center gap-2 rounded-md px-2.5 py-1 text-left text-[13px] transition-colors hover:bg-card focus-visible:bg-card focus-visible:outline-none ${
        danger ? "text-red" : "text-txt"
      }`}
    >
      {label}
    </button>
  );
});
