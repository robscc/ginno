"use client";

import Link from "next/link";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import {
  AlarmClock,
  BookOpen,
  Cable,
  ChevronUp,
  Settings as SettingsIcon,
  Sparkles,
  TerminalSquare,
  Workflow,
} from "lucide-react";
import { UnseenBadge } from "@/components/scheduled/UnseenBadge";
import { NoticeBell } from "@/components/notice/NoticeBell";
import { instinctsHref } from "@/components/shell/instinctsHref";
import { DelegatedInboxNav } from "@/components/chat/delegated/DelegatedInboxNav";
import { useDelegatedInbox } from "@/components/chat/delegated/delegatedInboxStore";
import { listTasks, TASK_TERMINAL, type TaskRecord } from "@/lib/runtime";
import { notifyTaskTransitions } from "@/lib/store/notifications";
import { useElementWidth } from "@/components/shell/useElementWidth";
import s from "./SidebarFooter.module.css";

export interface SidebarFooterProps {
  /** 当前在团队空间：本能入口不带个人 id（先选成员）。团队入口本身在 SidebarHeader。 */
  onTeam: boolean;
  onDelegatedInbox: boolean;
  /** 代聊收件箱按项目列委托：当前会话所属项目（无会话时为 default）。 */
  delegatedInboxProject: string;
  /** 本能入口标注所属人（agent 方案 P12）：个人空间带当前智能体 id；团队空间
   *  由本能页先选成员（这里不带 id）。 */
  instinctAgentId?: string | null;
  onConnectors: boolean;
  onScheduled: boolean;
  onTasks: boolean;
  onKb: boolean;
  onInstincts: boolean;
  onWorkflows: boolean;
  onSettings: boolean;
  /** Connector 聚合状态点："" | "warn" | "error"。 */
  connectorDot: string;
  /** 定时任务状态点："" | "off" | "error"。 */
  scheduleDot: "" | "off" | "error";
  /** 执行中 run 数（2026-11-19）：>0 时红徽标左侧显示迷你彩虹点 */
  scheduleRunning?: number;
  scheduleUnseen: { total: number; error: number; missed: number };
}

const SETTINGS_HREF = "/settings/connections/model-api";
/** 侧栏可用宽度 ≤ 此值时页脚折成 2×2（默认 288px 一行四格；200px 两列）。 */
const NARROW_WIDTH = 240;

/** 侧栏页脚导航（新设计 2/5）：一行四个高频文字入口「任务｜知识库｜更多｜设置」；
 *  低频入口（连接器/代聊/定时任务/本能/工作流）收进「更多」向上弹出的菜单，
 *  路由、徽标、当前页状态与团队入口口径不变。团队入口在 SidebarHeader 顶部页签
 *  （P01），这里不重复。 */
export function SidebarFooter({
  instinctAgentId,
  onTeam,
  onDelegatedInbox,
  delegatedInboxProject,
  onConnectors,
  onScheduled,
  onTasks,
  onKb,
  onInstincts,
  onWorkflows,
  onSettings,
  connectorDot,
  scheduleDot,
  scheduleRunning,
  scheduleUnseen,
}: SidebarFooterProps) {
  const t = useTranslations("shell");
  const pathname = usePathname();
  const menuId = useId();
  const moreRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [moreOpen, setMoreOpen] = useState(false);
  const rowRef = useRef<HTMLDivElement>(null);
  const rowWidth = useElementWidth(rowRef);

  // 后台任务全局轮询（background-tasks-design §6.2/§6.3）：SidebarFooter 进程
  // 内单实例，5s 一拉——角标与完成通知（仅后台标签页）都从这里驱动；任务
  // 中心页/聊天 TaskCard 另有自己的 2s 轮询取明细。
  const [tasksRunning, setTasksRunning] = useState(0);
  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const tasks: TaskRecord[] = await listTasks();
        if (!alive) return;
        notifyTaskTransitions(tasks);
        setTasksRunning(tasks.filter((x) => !TASK_TERMINAL.has(x.status)).length);
      } catch {
        /* sidecar 未起——角标保持 */
      }
    };
    void poll();
    const id = setInterval(poll, 5000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, []);

  // 代聊「需要我处理」数：与菜单里的入口共用同一 store（按项目缓存，不额外发请求），
  // 这里只用来汇总到「更多」角标。
  const { badge: delegatedBadge } = useDelegatedInbox(delegatedInboxProject);

  const closeMore = useCallback((restoreFocus: boolean) => {
    setMoreOpen(false);
    if (restoreFocus) moreRef.current?.focus();
  }, []);

  // 路由变化后收起菜单（点菜单项导航后不残留弹层）。
  useEffect(() => {
    setMoreOpen(false);
  }, [pathname]);

  // 点菜单外关闭；Esc 关闭并把焦点还给「更多」。
  useEffect(() => {
    if (!moreOpen) return;
    const onPointer = (e: PointerEvent) => {
      const target = e.target as Node;
      if (menuRef.current?.contains(target) || moreRef.current?.contains(target)) return;
      setMoreOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        closeMore(true);
      }
    };
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [moreOpen, closeMore]);

  // 打开后焦点落到第一项；Tab 离开首尾即收起（焦点顺序自然回到「更多」之后的设置）。
  useEffect(() => {
    if (moreOpen) menuRef.current?.querySelector<HTMLElement>("a, button")?.focus();
  }, [moreOpen]);

  const onMenuKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (!moreOpen) return;
    if (e.key === "Tab") {
      const items = Array.from(menuRef.current?.querySelectorAll<HTMLElement>("a, button") ?? []);
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      if ((e.shiftKey && active === first) || (!e.shiftKey && active === last)) {
        setMoreOpen(false);
      }
    }
  };

  // 「更多」汇总待办：错误/警告点 + 待处理数（定时未读、代聊待处理取大者）。
  const morePending = Math.max(scheduleUnseen.total, delegatedBadge, 0);
  const moreAlert = connectorDot === "error" || scheduleDot === "error" || scheduleUnseen.error > 0 || scheduleUnseen.missed > 0;
  const moreWarn = connectorDot === "warn" || delegatedBadge > 0 || scheduleUnseen.total > 0;
  const moreRunning = (scheduleRunning ?? 0) > 0;
  const moreActive = onConnectors || onDelegatedInbox || onScheduled || onInstincts || onWorkflows;
  const moreTitle = [
    t("nav.moreHint"),
    morePending > 0 ? t("nav.morePending", { n: morePending }) : null,
    connectorDot === "error"
      ? t("navDots.connectorError")
      : connectorDot === "warn"
        ? t("navDots.connectorWarn")
        : null,
    scheduleDot === "off" ? t("navDots.scheduleOff") : null,
    moreRunning ? t("navDots.scheduleRunning", { n: scheduleRunning ?? 0 }) : null,
  ]
    .filter(Boolean)
    .join(" · ");

  const entry = `${s.entry}`;
  return (
    <div data-sidebar-footer className={s.footer}>
      {/* 团队入口已上移到侧栏顶部「智能体｜团队」页签（agent 产品方案 P01）；
          徽标与 Beta 标随之迁移（SidebarHeader），页脚不再重复挂 /team 链接。 */}
      <div ref={rowRef} data-sidebar-footer-row className={`${s.row} ${rowWidth > 0 && rowWidth <= NARROW_WIDTH ? s.rowNarrow : ""}`}>
        {/* 后台任务（background-tasks-design §6.2）：运行数角标由本组件的 5s 轮询驱动。 */}
        <Link
          href="/tasks"
          data-sidebar-entry="tasks"
          aria-current={onTasks ? "page" : undefined}
          title={t("nav.tasks")}
          className={`${entry} ${onTasks ? s.entryActive : ""}`}
        >
          <TerminalSquare className="h-4 w-4 shrink-0" />
          <span className={s.label}>{t("nav.tasksShort")}</span>
          {tasksRunning > 0 && (
            <span className={s.badge} style={{ color: "var(--st-running)" }} title={t("nav.tasksRunning", { n: tasksRunning })}>
              <span className="sr-only">{t("nav.tasksRunning", { n: tasksRunning })} </span>
              {tasksRunning}
            </span>
          )}
        </Link>
        <Link
          href="/kb"
          data-sidebar-entry="kb"
          aria-current={onKb ? "page" : undefined}
          title={t("nav.kb")}
          className={`${entry} ${onKb ? s.entryActive : ""}`}
        >
          <BookOpen className="h-4 w-4 shrink-0" />
          <span className={s.label}>{t("nav.kbShort")}</span>
        </Link>

        {/* 「更多」：低频入口的唯一入口；按钮本身有可读名称，键盘 Enter/Space 打开，
            ↑/↓ 也可打开；Esc/Tab 出界关闭并回到按钮。 */}
        <div className={s.cell}>
          <button
            ref={moreRef}
            type="button"
            data-sidebar-entry="more"
            aria-haspopup="menu"
            aria-expanded={moreOpen}
            aria-controls={moreOpen ? menuId : undefined}
            aria-current={moreActive ? "page" : undefined}
            title={moreTitle || t("nav.moreHint")}
            onClick={() => (moreOpen ? closeMore(true) : setMoreOpen(true))}
            onKeyDown={(e) => {
              if (!moreOpen && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
                e.preventDefault();
                setMoreOpen(true);
              }
            }}
            className={`${entry} ${moreActive || moreOpen ? s.entryActive : ""}`}
          >
            <ChevronUp className={`h-4 w-4 shrink-0 transition-transform motion-reduce:transition-none ${moreOpen ? "rotate-180" : ""}`} />
            <span className={s.label}>{t("nav.more")}</span>
            {morePending > 0 ? (
              <span className={`${s.badge} ${moreAlert ? s.badgeAlert : ""}`} title={t("nav.morePending", { n: morePending })}>
                <span className="sr-only">{t("nav.morePending", { n: morePending })} </span>
                {morePending > 99 ? "99+" : morePending}
              </span>
            ) : moreAlert ? (
              <span className="absolute right-2 top-3 h-2 w-2 rounded-full bg-red-500" title={moreTitle} />
            ) : moreWarn || moreRunning ? (
              <span className="absolute right-2 top-3 h-2 w-2 rounded-full bg-yellow-500" title={moreTitle} />
            ) : null}
          </button>
          {moreOpen && (
            <div
              ref={menuRef}
              id={menuId}
              role="menu"
              aria-label={t("nav.more")}
              data-sidebar-more-menu
              onKeyDown={onMenuKeyDown}
              className={s.menu}
            >
              <Link href="/connectors" role="menuitem" data-sidebar-entry="connectors" className={`nav-item ${onConnectors ? "nav-item-active" : ""} ${s.menuItem} ${onConnectors ? s.menuItemActive : ""}`}>
                <Cable className="h-4 w-4 shrink-0" />
                <span className="truncate">{t("nav.connectors")}</span>
                {connectorDot === "error" ? (
                  <span className="ml-auto h-2 w-2 shrink-0 rounded-full bg-red-500" title={t("navDots.connectorError")} />
                ) : connectorDot === "warn" ? (
                  <span className="ml-auto h-2 w-2 shrink-0 rounded-full bg-yellow-500" title={t("navDots.connectorWarn")} />
                ) : null}
              </Link>
              {/* 代聊收件箱（feat/delegated-inbox）：Connectors 之下、定时任务之上。
                  跨会话列表的统一入口；委托仍归属原会话。 */}
              <div role="none">
                <DelegatedInboxNav active={onDelegatedInbox} project={delegatedInboxProject} />
              </div>
              {/* 定时任务（scheduled-tasks-design §3.1）：Connectors 之下、KB 之上 */}
              <Link href="/scheduled" role="menuitem" data-sidebar-entry="scheduled" className={`nav-item ${onScheduled ? "nav-item-active" : ""} ${s.menuItem} ${onScheduled ? s.menuItemActive : ""}`}>
                <AlarmClock className="h-4 w-4 shrink-0" />
                <span className="truncate">{t("nav.scheduled")}</span>
                {(scheduleRunning ?? 0) > 0 && (
                  <span className="ml-auto inline-flex shrink-0 items-center gap-1" title={t("navDots.scheduleRunning")}>
                    <span className="rainbow-mini-dot" aria-hidden />
                    <span className="text-[11px] font-bold" style={{ color: "var(--st-running)" }}>
                      {scheduleRunning}
                    </span>
                  </span>
                )}
                {scheduleDot === "error" ? (
                  <UnseenBadge
                    n={scheduleUnseen.total}
                    tone={scheduleUnseen.error > 0 || scheduleUnseen.missed > 0 ? "red" : "violet"}
                    title={t("navDots.scheduleError")}
                    className="ml-auto"
                  />
                ) : scheduleDot === "off" ? (
                  <span className="ml-auto h-2 w-2 shrink-0 rounded-full bg-faint" title={t("navDots.scheduleOff")} />
                ) : null}
              </Link>
              {/* 本能（instincts，docs/instincts-design.md）：行为规则沉淀层。
                  BETA 标（2026-11-10 用户点名）：P0 仅确定性捕获+模板规则。 */}
              <Link
                href={instinctsHref({ agentId: instinctAgentId, onTeam })}
                role="menuitem"
                data-sidebar-entry="instincts"
                title={instinctAgentId && !onTeam ? t("nav.instinctsForHint", { id: instinctAgentId }) : undefined}
                className={`nav-item ${onInstincts ? "nav-item-active" : ""} ${s.menuItem} ${onInstincts ? s.menuItemActive : ""}`}
              >
                <Sparkles className="h-4 w-4 shrink-0" />
                <span className="truncate">{t("nav.instincts")}</span>
                <span className="ml-auto shrink-0 rounded border border-amber-500/50 bg-amber-500/10 px-1 py-px text-[9px] font-medium uppercase leading-none tracking-wide text-amber-600 dark:text-amber-400">
                  {t("betaBadge")}
                </span>
              </Link>
              <Link href="/workflows" role="menuitem" data-sidebar-entry="workflows" className={`nav-item ${onWorkflows ? "nav-item-active" : ""} ${s.menuItem} ${onWorkflows ? s.menuItemActive : ""}`}>
                <Workflow className="h-4 w-4 shrink-0" />
                <span className="truncate">{t("nav.workflows")}</span>
              </Link>
            </div>
          )}
        </div>

        <Link
          href={SETTINGS_HREF}
          data-sidebar-entry="settings"
          aria-current={onSettings ? "page" : undefined}
          title={t("nav.settings")}
          className={`${entry} ${onSettings ? s.entryActive : ""}`}
        >
          <SettingsIcon className="h-4 w-4 shrink-0" />
          <span className={s.label}>{t("nav.settings")}</span>
        </Link>
      </div>

      {/* 通知中心（2026-11-21 从 session TopBar 迁入——全局功能住应用级
          位置；原 TopBar 入口按用户要求移除）。 */}
      <div className={s.meta}>
        <span className={s.copyright}>© 2026 GinnoWork</span>
        <NoticeBell />
      </div>
    </div>
  );
}
