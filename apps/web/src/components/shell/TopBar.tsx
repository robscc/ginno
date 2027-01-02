"use client";

import { useRef, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import type { AgentConfig, ContextState, SessionMeta } from "@/lib/types";
import { agentHex } from "@/lib/theme";
import { AgentIcon } from "@/components/icons";
import { useComposerNarrow } from "../chat/stream/ComposerOverflow";
import { SessionAppLauncher } from "../chat/mcpApps/SessionAppTabs";
import { GoalChip } from "./GoalChip";
import { RemotePeerBadge } from "./RemotePeerBadge";
import { ContextFoldersChip } from "./ContextFoldersChip";
import { LinkedSessionsChip } from "./LinkedSessionsChip";
import { ContextActivityButton } from "./ContextActivityButton";
import { SessionActivityIndicator } from "./SessionActivityIndicator";

export function TopBar({
  session,
  agent,
  running,
  waiting,
  compacting,
  showApps,
  actionsRef,
  context,
  delegated,
}: {
  session: SessionMeta | null;
  agent: AgentConfig | null;
  running: boolean;
  waiting?: boolean;
  compacting?: boolean;
  showApps?: boolean;
  actionsRef?: (element: HTMLDivElement | null) => void;
  context?: ContextState | null;
  delegated?: ReactNode;
}) {
  const tr = useTranslations("shell");
  const header = useRef<HTMLElement>(null);
  const compact = useComposerNarrow(header, 520);
  const hex = agentHex(agent?.color);

  return (
    // 标题栏单行基准 48px（新设计 2/5，docs/design/ui-style.md）：控件 32px + 上下 8px；
    // 内容换行或大字时按内容增高。
    <header ref={header} data-session-topbar style={{ minHeight: "var(--ui-titlebar-h, 48px)" }} className="flex min-w-0 shrink-0 select-none flex-wrap items-center gap-x-2 gap-y-1.5 border-b border-line px-3 py-1.5">
      <div className="flex min-w-[min(100%,8rem)] flex-1 flex-wrap items-center gap-x-2.5 gap-y-1">
        {/* 身份区(topbar-unification.md §2.4):agent 纯图标、标题左侧,名称进
            tooltip——侧栏行同款「图标+颜色」识别,让出的宽度全给标题。 */}
        {agent && (
          <span
            className="flex h-[18px] w-[18px] shrink-0 items-center justify-center"
            style={{ color: hex }}
            data-testid="session-agent-icon" role="img" aria-label={agent.name} title={agent.name}
          >
            <AgentIcon name={agent.icon} className="h-[18px] w-[18px]" />
          </span>
        )}
        <h1 className="min-w-[5rem] max-w-full flex-1 truncate text-title font-semibold tracking-tight text-txt" title={session?.title || tr("topbar.newSession")}>
          {session?.title || tr("topbar.newSession")}
        </h1>
        {/* 远端归属徽标（remote-session-design.md R3）：会话挂 remote_peer
            时紧跟标题区，一眼看出执行方在另一台机器。 */}
        {session?.remote_peer && (
          <RemotePeerBadge
            slug={session.remote_peer}
            resolvedName={session.remote_peer_name}
          />
        )}
      </div>

      {/* 功能按钮组(§2.3):统一图标按钮,徽标 + hover 数据 + click 面板;
          home(无 session)整组隐藏(维持现状)。 */}
      {session && (
        <div className="ml-auto flex min-w-0 max-w-full flex-wrap items-center justify-end gap-0.5">
          <span className="topbar-session-activity flex w-8 shrink-0 items-center justify-center">
            <SessionActivityIndicator activity={waiting ? "waiting" : compacting ? "compacting" : running ? "running" : "idle"} />
          </span>

          <GoalChip sessionId={session.id} />

          <ContextFoldersChip session={session} />

          <LinkedSessionsChip session={session} />

          {delegated}

          {/* ⭕ 上下文占用圆环：最近一次调用的 prompt / 模型窗口。 */}
          <ContextActivityButton key={session.id} sessionId={session.id} context={context} />

          {showApps && <SessionAppLauncher key={`apps:${session.id}`} compact={compact} />}
          <div className="empty:hidden" ref={actionsRef} />
        </div>
      )}
    </header>
  );
}
