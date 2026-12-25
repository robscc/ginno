"use client";

// AgentDirectoryList — 智能体目录左栏（agent-product-review v1.3 P04-01/02、P10-01）。
//
// 搜索、显示已归档、拖动与键盘排序、设为默认。排序只改顺序，默认标记只跟随
// 指定角色（P04-02）。拖拽沿用仓库既有做法（AgentsSettings 2026-10-14）：in-app
// 绝不用 HTML5 DnD（WKWebView/WebView2 原生层拦截），document 级鼠标事件 + 独立
// ghost；键盘走 Alt+↑/↓（与输入框快捷键不冲突）。每行是一个 button（44px 行高、
// 行不能随排序请求 disabled——会丢焦点；嵌套控件才是拖动排除项）。
// 可见焦点、role=listbox/option + aria-selected），窄屏时父组件改为逐级返回。

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Archive, ChevronLeft, Search } from "lucide-react";
import { AgentIcon } from "@/components/icons";
import { agentHex } from "@/lib/theme";
import type { AgentConfig } from "@/lib/types";

export function AgentDirectoryList({
  agents,
  selectedId,
  query,
  showArchived, archivedCount,
  busyOrder,
  onSelect,
  onQuery,
  onShowArchived,
  onMove,
  onDrop,
  onSetDefault,
}: {
  agents: AgentConfig[];
  selectedId: string | null;
  query: string;
  showArchived: boolean;
  archivedCount: number | null;
  busyOrder: boolean;
  onSelect: (id: string) => void;
  onQuery: (q: string) => void;
  onShowArchived: (v: boolean) => void;
  /** 键盘排序：(fromIndex, toIndex)。 */
  onMove: (from: number, to: number) => void;
  /** 拖拽落点：把 src 放到 dst 的位置；dst=null 表示拖到无效区域（不提交）。 */
  onDrop: (src: string, dst: string | null) => void;
  onSetDefault: (id: string) => void;
}) {
  const t = useTranslations("settings.agents.dir");
  const [dragId, setDragId] = useState<string | null>(null);
  const [overId, setOverId] = useState<string | null>(null);
  const dragRef = useRef<{
    id: string;
    startX: number;
    startY: number;
    moved: boolean;
    el: HTMLElement;
    ghost: HTMLElement | null;
  } | null>(null);
  const overIdRef = useRef<string | null>(null);
  const suppressClick = useRef(false);
  const dropRef = useRef(onDrop);
  dropRef.current = onDrop;

  const setOver = (id: string | null) => {
    if (overIdRef.current === id) return;
    overIdRef.current = id;
    setOverId(id);
  };

  const clearDragVisual = (d = dragRef.current) => {
    if (d) {
      d.el.classList.remove("opacity-40");
      d.ghost?.remove();
      d.ghost = null;
    }
    document.body.classList.remove("ginno-card-dragging");
  };

  const onMouseDown = (e: React.MouseEvent, id: string) => {
    const tgt = e.target as HTMLElement;
    // 行本身是 button：只排除行**内**的嵌套控件，不能把行自己排除掉
    // （旧写法 closest("…button…") 命中行自身，鼠标拖动从未启动过）。
    const nested = tgt.closest("input, textarea, button, a");
    if (e.button !== 0 || busyOrder || (nested && nested !== e.currentTarget)) return;
    dragRef.current = {
      id,
      startX: e.clientX,
      startY: e.clientY,
      moved: false,
      el: e.currentTarget as HTMLElement,
      ghost: null,
    };
  };

  useEffect(() => {
    const onMoveEvt = (e: MouseEvent) => {
      const d = dragRef.current;
      if (!d) return;
      const dx = e.clientX - d.startX;
      const dy = e.clientY - d.startY;
      if (!d.moved) {
        if (Math.abs(dx) < 4 && Math.abs(dy) < 4) return;
        d.moved = true;
        setDragId(d.id);
        d.el.classList.add("opacity-40");
        document.body.classList.add("ginno-card-dragging");
        const ghost = document.createElement("div");
        ghost.textContent = d.el.querySelector("[data-agent-label]")?.textContent || d.id;
        ghost.className =
          "ginno-card-drag-ghost fixed z-[9999] select-none rounded-lg border border-violet/40 bg-card px-2.5 py-1.5 text-xs font-medium text-txt shadow-2xl";
        ghost.style.pointerEvents = "none";
        document.body.appendChild(ghost);
        d.ghost = ghost;
      }
      if (d.ghost) {
        d.ghost.style.left = `${e.clientX + 12}px`;
        d.ghost.style.top = `${e.clientY + 12}px`;
      }
      const hit = document.elementFromPoint(e.clientX, e.clientY)?.closest("li[data-agent-id][data-sortable=true]");
      const hitId = hit?.getAttribute("data-agent-id") || null;
      setOver(hitId && hitId !== d.id ? hitId : null);
    };
    const cancel = () => {
      const d = dragRef.current;
      if (!d?.moved) return;
      clearDragVisual(d);
      dragRef.current = null;
      suppressClick.current = true;
      setDragId(null);
      setOver(null);
    };
    const onUp = () => {
      const d = dragRef.current;
      if (!d) return;
      dragRef.current = null;
      if (!d.moved) return;
      const src = d.id;
      const dst = overIdRef.current;
      clearDragVisual(d);
      suppressClick.current = true;
      setDragId(null);
      setOver(null);
      if (dst) dropRef.current(src, dst);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") cancel();
    };
    document.addEventListener("mousemove", onMoveEvt);
    document.addEventListener("mouseup", onUp);
    document.addEventListener("keydown", onKey);
    window.addEventListener("blur", cancel);
    return () => {
      document.removeEventListener("mousemove", onMoveEvt);
      document.removeEventListener("mouseup", onUp);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("blur", cancel);
      clearDragVisual();
      dragRef.current = null;
    };
  }, []);

  const onRowKey = (e: React.KeyboardEvent, idx: number) => {
    if (busyOrder || query.trim() || agents[idx].archived) return;
    if (e.altKey && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
      e.preventDefault();
      const to = e.key === "ArrowUp" ? idx - 1 : idx + 1;
      if (to >= 0 && to < agents.length && !agents[to].archived) onMove(idx, to);
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="relative flex shrink-0 items-center gap-2 px-3 py-2">
        <Search size={14} className="pointer-events-none absolute left-5 text-faint" />
        <input
          type="search"
          aria-label={t("searchPlaceholder")}
          placeholder={t("searchPlaceholder")}
          value={query}
          onChange={(e) => onQuery(e.target.value)}
          className="min-h-[var(--ui-control-h)] min-w-0 flex-1 rounded-lg border border-line bg-card pl-7 pr-2 text-sm text-txt outline-none placeholder:text-faint focus:border-violet/50"
        />
      </div>
      <ul
        role="listbox"
        aria-label={t("directoryLabel")}
        className="min-h-0 flex-1 overflow-y-auto px-2 pb-2"
      >
        {agents.length === 0 && (
          <li className="px-2 py-6 text-center text-xs text-faint">
            {query.trim() ? t("noMatch") : t("emptyDir")}
          </li>
        )}
        {agents.map((a, idx) => {
          const hex = agentHex(a.color);
          const selected = a.id === selectedId;
          return (
            <li key={a.id} data-agent-id={a.id} data-sortable={!a.archived} role="presentation" className="flex items-center gap-1">
              <button
                type="button"
                role="option"
                aria-selected={selected}
                // 不用 disabled={busyOrder}：浏览器会 blur 被禁用的按钮，键盘排序
                // 提交的瞬间焦点就从被移动的行上丢失。改为在 onMouseDown /
                // onKeyDown 里守卫；选中仍允许。
                aria-disabled={busyOrder || undefined}
                onMouseDown={(e) => { if (!a.archived && !query.trim()) onMouseDown(e, a.id); }}
                onClick={() => {
                  if (suppressClick.current) {
                    suppressClick.current = false;
                    return;
                  }
                  onSelect(a.id);
                }}
                onKeyDown={(e) => onRowKey(e, idx)}
                title={`${a.name} · @${a.id} — ${t("reorderHint")} ${t("moveUp")} / ${t("moveDown")}`}
                className={`flex min-h-[var(--ui-control-h)] min-w-0 flex-1 items-center gap-2 rounded-lg border px-2 py-1 text-left outline-none transition-colors focus-visible:ring-2 focus-visible:ring-violet/60 ${
                  selected
                    ? "border-violet/40 bg-violet/10"
                    : dragId === a.id
                      ? "border-line opacity-40"
                      : "border-transparent hover:border-line hover:bg-card"
                } ${dragId && overId === a.id && dragId !== a.id ? "ring-2 ring-violet/40" : ""}`}
              >
                <span
                  aria-hidden
                  className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md"
                  style={{ background: hex + "22", color: hex }}
                >
                  <AgentIcon name={a.icon} className={a.icon?.startsWith("gradient-") ? "h-full w-full" : "h-4 w-4"} />
                </span>
                <span className="min-w-0 flex-1">
                  <span data-agent-label title={a.name} className="line-clamp-2 break-words text-[13px] font-medium leading-5 text-txt [overflow-wrap:anywhere]">
                    {a.name}
                  </span>
                  <span className="sr-only">@{a.id}</span>
                </span>
                {a.is_default && (
                  <span className="shrink-0 rounded-full border border-violet/40 bg-violet/10 px-1.5 py-px text-[10px] text-violet">
                    {t("defaultBadge")}
                  </span>
                )}
                {a.archived && (
                  <span className="shrink-0 rounded-full border border-line px-1.5 py-px text-[10px] text-muted">
                    {t("archivedBadge")}
                  </span>
                )}
              </button>
              {!a.is_default && !a.archived && (
                <button
                  type="button"
                  aria-label={`${t("setDefault")}：${a.name}`}
                  title={t("setDefault")}
                  disabled={busyOrder}
                  onClick={() => onSetDefault(a.id)}
                  className="flex h-9 w-7 shrink-0 items-center justify-center rounded-md text-base text-faint outline-none hover:bg-card2 hover:text-violet focus-visible:ring-2 focus-visible:ring-violet/60"
                >
                  ☆
                </button>
              )}
            </li>
          );
        })}
      </ul>
      <label className="flex min-h-10 shrink-0 cursor-pointer items-center gap-2 border-t border-line px-3 text-xs text-muted hover:bg-card2 focus-within:ring-2 focus-within:ring-inset focus-within:ring-violet">
        <input type="checkbox" aria-label={t("showArchived")} checked={showArchived} onChange={e => onShowArchived(e.target.checked)} className="sr-only" />
        {showArchived ? <><ChevronLeft size={15} />{t("directoryLabel")}</> : <><Archive size={15} />{t("showArchived")}<span className="ml-auto tabular-nums">{archivedCount ?? "—"}</span></>}
      </label>

    </div>
  );
}
