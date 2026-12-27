"use client";

// 自 TeamShell.tsx 拆出的「尚无团队」空态：提示 + 新建团队 / 一句话建队入口，
// 以及这两个入口各自的弹窗。状态与回调仍由 TeamShell 提供。
import { Plus, Sparkles, Users } from "lucide-react";
import { useTranslations } from "next-intl";
import type { Team } from "@/lib/types";
import { NewTeamModal } from "./NewTeamModal";
import { TeamFromPromptModal, type TeamCreateMeta } from "./TeamFromPromptModal";

export interface TeamEmptyStateProps {
  newTeamOpen: boolean;
  onNewTeamOpen: () => void;
  onNewTeamClose: () => void;
  onNewTeamCreated: (t: Team) => Promise<void>;
  promptOpen: boolean;
  onPromptOpen: () => void;
  onPromptClose: () => void;
  onPromptCreated: (created: Team | null, meta: TeamCreateMeta) => void | Promise<void>;
}

export function TeamEmptyState({
  newTeamOpen,
  onNewTeamOpen,
  onNewTeamClose,
  onNewTeamCreated,
  promptOpen,
  onPromptOpen,
  onPromptClose,
  onPromptCreated,
}: TeamEmptyStateProps) {
  const tc = useTranslations("chat");

  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-3 text-sm text-faint">
      <Users className="h-8 w-8 opacity-40" />
      <div className="text-center leading-relaxed">
        {tc("team.empty")}
        <br />
        <span className="text-xs">{tc("team.emptyHint")}</span>
      </div>
      <div className="flex items-center gap-2">
        <button
          onClick={() => onNewTeamOpen()}
          className="flex items-center gap-1.5 rounded-md border border-line2 px-3 py-1.5 text-xs text-txt transition-colors hover:border-violet/50 hover:text-violet"
        >
          <Plus className="h-3.5 w-3.5" />
          {tc("team.newTeam")}
        </button>
        <button
          onClick={() => onPromptOpen()}
          className="flex items-center gap-1.5 rounded-md border border-line2 px-3 py-1.5 text-xs text-txt transition-colors hover:border-violet/50 hover:text-violet"
        >
          <Sparkles className="h-3.5 w-3.5" />
          {tc("team.promptCreate")}
        </button>
      </div>
      {newTeamOpen && (
        <NewTeamModal
          onClose={() => onNewTeamClose()}
          onCreated={async (t) => {
            await onNewTeamCreated(t);
          }}
        />
      )}
      {promptOpen && (
        <TeamFromPromptModal
          onClose={() => onPromptClose()}
          onCreated={onPromptCreated}
        />
      )}
    </div>
  );
}
