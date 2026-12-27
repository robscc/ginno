"use client";

// 自 TeamShell.tsx 拆出的左栏「团队列表行」：原 renderTeamRow 闭包改为
// 纯展示组件，行为不变（选择 / 重命名 / 菜单 / 归档 / 解散动作仍由
// TeamShell 提供的回调执行）。团队名册行内的菜单开合、重命名输入态由
// TeamShell 持有——一次只可能有一行处于该状态。
import { ArchiveRestore, PenLine, Trash2 } from "lucide-react";
import { useTranslations } from "next-intl";
import type { Team } from "@/lib/types";

export interface TeamRowProps {
  t: Team;
  /** 是否当前选中的团队（t.id === teamId）。 */
  selected: boolean;
  /** 该行处于重命名输入态（renamingId === t.id）。 */
  renaming: boolean;
  renameText: string;
  onRenameTextChange: (v: string) => void;
  onRenameCommit: () => void;
  onRenameCancel: () => void;
  /** 该行的 ⋯ 菜单展开（menuId === t.id）。 */
  menuOpen: boolean;
  onToggleMenu: () => void;
  /** 行被选中（设 teamId / 回主视图 / 收菜单 / 收窄屏抽屉）。 */
  onSelect: () => void;
  onStartRename: () => void;
  onOpenTeamMd: () => void;
  onToggleArchive: () => void;
  /** 解散二次确认态（confirmDisbandId === t.id）。 */
  confirmDisband: boolean;
  onDisband: () => void;
  onAskDisband: () => void;
}

export function TeamRow({
  t,
  selected,
  renaming,
  renameText,
  onRenameTextChange,
  onRenameCommit,
  onRenameCancel,
  menuOpen,
  onToggleMenu,
  onSelect,
  onStartRename,
  onOpenTeamMd,
  onToggleArchive,
  confirmDisband,
  onDisband,
  onAskDisband,
}: TeamRowProps) {
  const tc = useTranslations("chat");

    const sel = selected;
    const rollup = t.rollup;
    const busy = (rollup?.working ?? 0) > 0;
    const alert = (rollup?.needs_action ?? false) && !t.archived;
    if (renaming) {
      return (
        <div className="px-2 py-1.5">
          <input
            autoFocus
            value={renameText}
            onChange={(e) => onRenameTextChange(e.target.value)}
            onBlur={() => void onRenameCommit()}
            onKeyDown={(e) => {
              if (e.key === "Enter") void onRenameCommit();
              if (e.key === "Escape") {
                e.stopPropagation();
                onRenameCancel();
              }
            }}
            className="w-full rounded border border-violet/50 bg-card px-1.5 py-1 text-xs text-txt outline-none"
          />
        </div>
      );
    }
    return (
      <div
        role="button"
        tabIndex={0}
        aria-current={sel ? "true" : undefined}
        title={`${t.name} · ${t.id}`}
        className={`group relative flex cursor-pointer items-center gap-1.5 rounded-md px-2 py-1.5 text-xs outline-none transition-colors focus-visible:ring-1 focus-visible:ring-violet/60 ${
          sel ? "bg-violet/15 text-txt" : "text-muted hover:bg-card"
        } ${t.archived ? "opacity-55" : ""}`}
        onClick={() => onSelect()}
        onKeyDown={(e) => {
          // P2-17：键盘选中团队行。只响应行自身聚焦时的按键——行内按钮
          // （⋯ 菜单等）的 Enter/Space 冒泡上来不得误触发选团队。
          if (e.target !== e.currentTarget) return;
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onSelect();
          }
        }}
      >
        {alert ? (
          <span className="shrink-0 rounded-full border border-yellow-500/40 bg-yellow-500/10 px-1.5 text-[10px] leading-4 text-yellow-500">
            {tc("team.rowNeeds", { n: (rollup?.blocked ?? 0) + (rollup?.done_unread ?? 0) })}
          </span>
        ) : busy ? (
          <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-blue-400" />
        ) : (
          <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-transparent" />
        )}
        <span className="min-w-0 flex-1 truncate">{t.name}</span>
        <span className="shrink-0 text-[10px] tabular-nums text-faint">
          {t.member_rows?.length ?? t.members?.length ?? 0}
        </span>
        {/* 行内菜单（hover / 键盘 focus 都可见——P2-17） */}
        <button
          onClick={(e) => {
            e.stopPropagation();
            onToggleMenu();
          }}
          className={`shrink-0 rounded p-0.5 text-faint opacity-0 transition-opacity hover:text-txt focus-visible:opacity-100 group-hover:opacity-100 group-focus-within:opacity-100 ${menuOpen ? "opacity-100" : ""}`}
          title={tc("team.manage")}
        >
          <PenLine className="h-3 w-3" />
        </button>
        {menuOpen && (
          <div
            className="absolute right-1 top-full z-20 mt-1 w-36 rounded-md border border-line bg-card py-1 text-xs shadow-lg"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              className="flex w-full items-center gap-1.5 px-2 py-1 text-left text-muted hover:bg-card2 hover:text-txt"
              onClick={() => onStartRename()}
            >
              <PenLine className="h-3 w-3" /> {tc("team.rename")}
            </button>
            <button
              className="flex w-full items-center gap-1.5 px-2 py-1 text-left text-muted hover:bg-card2 hover:text-txt"
              onClick={() => onOpenTeamMd()}
            >
              <span className="w-3 text-center text-[10px]">📝</span>
              {tc("team.teamMd")}
            </button>
            <button
              className="flex w-full items-center gap-1.5 px-2 py-1 text-left text-muted hover:bg-card2 hover:text-txt"
              onClick={() => onToggleArchive()}
            >
              <ArchiveRestore className="h-3 w-3" />
              {t.archived ? tc("team.unarchive") : tc("team.archive")}
            </button>
            {confirmDisband ? (
              <button
                className="flex w-full items-center gap-1.5 px-2 py-1 text-left font-medium text-red hover:bg-red/10"
                onClick={() => void onDisband()}
              >
                <Trash2 className="h-3 w-3" /> {tc("team.confirmDisband")}
              </button>
            ) : (
              <button
                className="flex w-full items-center gap-1.5 px-2 py-1 text-left text-muted hover:bg-red/10 hover:text-red"
                onClick={() => onAskDisband()}
              >
                <Trash2 className="h-3 w-3" /> {tc("team.disband")}
              </button>
            )}
          </div>
        )}
      </div>
    );

}
