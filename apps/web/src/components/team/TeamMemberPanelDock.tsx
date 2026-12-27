"use client";

// 自 TeamShell.tsx 拆出的成员面板挂载点（P1-19）：宽窗口 = 常驻右栏；
// 窄窗口 = 抽屉（遮罩 + 右滑面板，点遮罩/关闭按钮收起）；面板收起时对话列
// 独占全宽。开合判定与数据仍由 TeamShell 提供。
import { useTranslations } from "next-intl";
import type { Team } from "@/lib/types";
import { MemberPanel, MemberPanelSkeleton } from "./MemberPanel";
import type { TeamUsage } from "./useTeamUsage";
import type { TeamView } from "./useTeamMemberNavigation";

export interface TeamMemberPanelDockProps {
  team: Team;
  view: TeamView;
  panelOpen: boolean;
  /** 宽窗口（≥1280px）：常驻右栏；否则抽屉。 */
  wide: boolean;
  onClosePanel: () => void;
  onOpenMember: (row: import("@/lib/types").TeamMemberRow) => void;
  onOpenMemberSession: (instanceId: string, sessionId: string) => void;
  onMutate: () => Promise<void>;
  onAddMember: () => void;
  usage: TeamUsage | null;
  usageLoading: boolean;
  usageFailed: boolean;
  onRefreshUsage: () => void;
}

export function TeamMemberPanelDock({
  team,
  view,
  panelOpen,
  wide,
  onClosePanel,
  onOpenMember,
  onOpenMemberSession,
  onMutate,
  onAddMember,
  usage,
  usageLoading,
  usageFailed,
  onRefreshUsage,
}: TeamMemberPanelDockProps) {
  const tc = useTranslations("chat");

  return (
    <>
      {panelOpen &&
        (team.member_rows ? (
          wide ? (
            <MemberPanel
              team={team}
              activeInstanceId={view.kind === "member" ? view.instanceId : null}
              activeSessionId={view.kind === "member" ? view.sessionId : null}
              onOpenMember={onOpenMember}
              onOpenMemberSession={onOpenMemberSession}
              onMutate={onMutate}
              onAddMember={onAddMember}
              usage={usage}
              usageLoading={usageLoading}
              usageFailed={usageFailed}
              onRefreshUsage={onRefreshUsage}
            />
          ) : (
            <div className="absolute inset-0 z-30 flex justify-end">
              <button
                className="min-w-0 flex-1 bg-black/40"
                onClick={() => onClosePanel()}
                aria-label={tc("team.closePanel")}
              />
              <MemberPanel
                team={team}
                activeInstanceId={view.kind === "member" ? view.instanceId : null}
                activeSessionId={view.kind === "member" ? view.sessionId : null}
                onOpenMember={onOpenMember}
                onOpenMemberSession={onOpenMemberSession}
                onMutate={onMutate}
                onAddMember={onAddMember}
                usage={usage}
                usageLoading={usageLoading}
                usageFailed={usageFailed}
                onRefreshUsage={onRefreshUsage}
                overlay
                onClose={() => onClosePanel()}
              />
            </div>
          )
        ) : (
          wide && <MemberPanelSkeleton />
        ))}
    </>
  );
}
