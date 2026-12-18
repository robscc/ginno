"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import {
  AlarmClock,
  Sparkles,
  BookOpen,
  Cable,
  Settings as SettingsIcon,
  TerminalSquare,
  Workflow as WorkflowIcon,
} from "lucide-react";
import { UnseenBadge } from "@/components/scheduled/UnseenBadge";
import { NoticeBell } from "@/components/notice/NoticeBell";
import { instinctsHref } from "@/components/shell/instinctsHref";
import { listTasks, TASK_TERMINAL, type TaskRecord } from "@/lib/runtime";
import { notifyTaskTransitions } from "@/lib/store/notifications";
import { DelegatedInboxNav } from "@/components/chat/delegated/DelegatedInboxNav";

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

/** 侧栏页脚导航（连接器/代聊/定时任务/后台任务/KB/本能/工作流/设置 + 版权行）。
 *  团队入口在 SidebarHeader 顶部页签（P01），这里不重复。 */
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
  return (
    <div className="border-t border-line px-2.5 py-3">
      {/* 团队入口已上移到侧栏顶部「智能体｜团队」页签（agent 产品方案 P01）；
          徽标与 Beta 标随之迁移（SidebarHeader），页脚不再重复挂 /team 链接。 */}
      <Link href="/connectors" className={`nav-item ${onConnectors ? "nav-item-active" : ""}`}>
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
      <DelegatedInboxNav active={onDelegatedInbox} project={delegatedInboxProject} />
      {/* 定时任务（scheduled-tasks-design §3.1）：Connectors 之下、KB 之上 */}
      <Link href="/scheduled" className={`nav-item ${onScheduled ? "nav-item-active" : ""}`}>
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
      {/* 后台任务（background-tasks-design §6.2）：定时任务之下、KB 之上，
          运行数角标由本组件的 5s 轮询驱动。 */}
      <Link href="/tasks" className={`nav-item ${onTasks ? "nav-item-active" : ""}`}>
        <TerminalSquare className="h-4 w-4 shrink-0" />
        <span className="truncate">{t("nav.tasks")}</span>
        {tasksRunning > 0 && (
          <span
            className="ml-auto inline-flex shrink-0 items-center gap-1 text-[11px] font-bold"
            style={{ color: "var(--st-running)" }}
            title={t("nav.tasksRunning", { n: tasksRunning })}
          ><span className="rainbow-mini-dot" aria-hidden />
            {tasksRunning}
          </span>
        )}
      </Link>
      <Link href="/kb" className={`nav-item ${onKb ? "nav-item-active" : ""}`}>
        <BookOpen className="h-4 w-4 shrink-0" />
        <span className="truncate">{t("nav.kb")}</span>
      </Link>
      {/* 本能（instincts，docs/instincts-design.md）：行为规则沉淀层。
          BETA 标（2026-11-10 用户点名）：P0 仅确定性捕获+模板规则。 */}
      <Link
        href={instinctsHref({ agentId: instinctAgentId, onTeam })}
        title={instinctAgentId && !onTeam ? t("nav.instinctsForHint", { id: instinctAgentId }) : undefined}
        className={`nav-item ${onInstincts ? "nav-item-active" : ""}`}
      >
        <Sparkles className="h-4 w-4 shrink-0" />
        <span className="truncate">{t("nav.instincts")}</span>
        <span className="ml-auto shrink-0 rounded border border-amber-500/50 bg-amber-500/10 px-1 py-px text-[9px] font-medium uppercase leading-none tracking-wide text-amber-600 dark:text-amber-400">
          {t("betaBadge")}
        </span>
      </Link>
      <Link href="/workflows" className={`nav-item ${onWorkflows ? "nav-item-active" : ""}`}>
        <WorkflowIcon className="h-4 w-4 shrink-0" />
        <span className="truncate">{t("nav.workflows")}</span>
      </Link>
      <Link href="/settings/connections/model-api" className={`nav-item ${onSettings ? "nav-item-active" : ""}`}>
        <SettingsIcon className="h-4 w-4 shrink-0" />
        <span className="truncate">{t("nav.settings")}</span>
      </Link>

      {/* 通知中心（2026-11-21 从 session TopBar 迁入——全局功能住应用级
          位置；原 TopBar 入口按用户要求移除）。 */}
      <div className="flex items-center justify-between px-2.5 pt-2">
        <span className="text-[10px] text-faint">© 2026 GinnoWork</span>
        <NoticeBell />
      </div>

    </div>
  );
}
