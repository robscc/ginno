"use client";

// 自 TeamShell.tsx 拆出的成员工作台顶栏（设计稿视图 3）：独立 session 说明 +
// 身份 chips（实例/模型/共享 workspace）+ 三层记忆 chip 入口。纯展示组件。
import { useTranslations } from "next-intl";
import type { Team } from "@/lib/types";

export interface TeamWorkspaceHeaderProps {
  team: Team;
  /** 当前工作台成员实例 id（view.instanceId）。 */
  instanceId: string;
  onOpenNotes: () => void;
  onOpenTeamMd: () => void;
}

export function TeamWorkspaceHeader({
  team,
  instanceId,
  onOpenNotes,
  onOpenTeamMd,
}: TeamWorkspaceHeaderProps) {
  const tc = useTranslations("chat");

  return (
    <div className="flex flex-wrap items-center gap-2 border-b border-line bg-base/40 px-4 py-1.5 text-[11px] text-faint">
      <span className="text-violet">{tc("team.workspaceBanner")}</span>
      {(() => {
        const row = (team.member_rows ?? []).find(
          (x) => x.instance_id === instanceId,
        );
        return (
          <>
            {row && <span className="font-mono">{row.instance_id}</span>}
            {row?.model && <span>· {row.model}</span>}
            <span>· {tc("team.workspaceShared")}</span>
            {/* 三层记忆 chip（backlog P2-12，设计 §5.4）：此前只有
                notes 一层，用户看不出这个成员到底带着哪些记忆在跑。
                三层各自独立：agent 记忆（跨团队）/ 实例 notes（本团队
                专属）/ TEAM.md（全员共享）。 */}
            <span
              className="rounded-full border border-line px-1.5 py-0.5 text-[10px]"
              title={tc("team.memLayerAgentTitle")}
            >
              🧠 {tc("team.memLayerAgent")}
            </span>
            <button
              onClick={() => onOpenNotes()}
              className={`rounded-full border px-1.5 py-0.5 text-[10px] transition-colors hover:border-violet/40 hover:text-violet ${
                row?.has_notes ? "border-violet/40 text-violet" : "border-line"
              }`}
              title={tc("team.notesChipTitle")}
            >
              📝 {tc("team.memLayerNotes")}
            </button>
            <button
              onClick={() => onOpenTeamMd()}
              className={`rounded-full border px-1.5 py-0.5 text-[10px] transition-colors hover:border-violet/40 hover:text-violet ${
                team.has_team_md ? "border-violet/40 text-violet" : "border-line"
              }`}
              title={tc("team.teamMdChipTitle")}
            >
              👥 {tc("team.memLayerTeam")}
            </button>
          </>
        );
      })()}
      <button
        onClick={() => onOpenNotes()}
        className="ml-auto rounded border border-line px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:border-violet/40 hover:text-violet"
        title={tc("team.notesEditTitle")}
      >
        📝 {tc("team.notesEdit")}
      </button>
    </div>
  );
}
