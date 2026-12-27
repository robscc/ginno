"use client";

// 自 TeamShell.tsx 拆出的六个弹窗挂载点（加成员 / 新建团队 / 一句话建队 /
// 记忆审核 / TEAM.md 编辑 / 成员 notes 编辑）。开合状态仍由 TeamShell 持有，
// 关闭与成功回调原样透传；弹窗内部实现未改。
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import type { Team } from "@/lib/types";
import { AddMemberModal } from "./AddMemberModal";
import { NewTeamModal } from "./NewTeamModal";
import { TeamFromPromptModal, type TeamCreateMeta } from "./TeamFromPromptModal";
import { TeamMemoryModal } from "./TeamMemoryModal";
import { TeamMemoryReviewModal } from "./TeamMemoryReviewModal";

export interface TeamShellModalsProps {
  team: Team;
  addOpen: boolean;
  onCloseAdd: () => void;
  newTeamOpen: boolean;
  onCloseNewTeam: () => void;
  promptOpen: boolean;
  onClosePrompt: () => void;
  /** 一句话建队完成（TeamShell 的 handlePromptCreated）。 */
  onPromptCreated: (created: Team | null, meta: TeamCreateMeta) => void | Promise<void>;
  memReviewOpen: boolean;
  onCloseMemReview: () => void;
  mdEditorFor: string | null;
  onCloseMd: () => void;
  notesEditorFor: string | null;
  onCloseNotes: () => void;
  /** 成员/团队变更后的统一刷新（TeamShell 的 afterMutate）。 */
  onAfterMutate: () => Promise<void>;
  /** 新建团队后切到该团队（setTeamId）。 */
  onPickTeam: (id: string) => void;
  /** 记忆审核弹窗 onChanged 回调（refresh）。 */
  onRefresh: () => void;
}

export function TeamShellModals({
  team,
  addOpen,
  onCloseAdd,
  newTeamOpen,
  onCloseNewTeam,
  promptOpen,
  onClosePrompt,
  onPromptCreated,
  memReviewOpen,
  onCloseMemReview,
  mdEditorFor,
  onCloseMd,
  notesEditorFor,
  onCloseNotes,
  onAfterMutate,
  onPickTeam,
  onRefresh,
}: TeamShellModalsProps) {
  const tc = useTranslations("chat");

  return (
    <>
  {addOpen && (
    <AddMemberModal
      team={team}
      onClose={() => onCloseAdd()}
      onAdded={async () => {
        onCloseAdd();
        await onAfterMutate();
      }}
    />
  )}
  {newTeamOpen && (
    <NewTeamModal
      onClose={() => onCloseNewTeam()}
      onCreated={async (t) => {
        onCloseNewTeam();
        await onAfterMutate();
        onPickTeam(t.id);
      }}
    />
  )}
  {promptOpen && (
    <TeamFromPromptModal
      onClose={() => onClosePrompt()}
      onCreated={onPromptCreated}
    />
  )}
  {memReviewOpen && team && (
    <TeamMemoryReviewModal
      key={team.id}
      team={team}
      onClose={() => onCloseMemReview()}
      onChanged={() => onRefresh()}
    />
  )}
  {mdEditorFor && (
    <TeamMemoryModal
      title={tc("team.teamMdTitle")}
      hint={tc("team.teamMdHint")}
      load={async () => (await api.getTeamMd(mdEditorFor)).text ?? ""}
      save={async (text) => (await api.putTeamMd(mdEditorFor, text)).ok}
      onClose={() => onCloseMd()}
    />
  )}
  {notesEditorFor && (
    <TeamMemoryModal
      title={tc("team.notesTitle", {
        name:
          team.member_rows?.find((r) => r.instance_id === notesEditorFor)
            ?.display_name ?? notesEditorFor,
      })}
      hint={tc("team.notesHint")}
      load={async () => (await api.getMemberNotes(team.id, notesEditorFor)).text ?? ""}
      save={async (text) => (await api.putMemberNotes(team.id, notesEditorFor, text)).ok}
      onClose={() => onCloseNotes()}
    />
  )}
    </>
  );
}
