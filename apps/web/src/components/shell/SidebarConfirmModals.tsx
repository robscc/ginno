"use client";

import { useTranslations } from "next-intl";
import { ConfirmModal } from "@/components/ConfirmModal";
import type { SessionMeta } from "@/lib/types";

export interface SidebarConfirmModalsProps {
  archiveAllConfirm: boolean;
  archiveCandidateCount: number;
  onCancelArchiveAll: () => void;
  onConfirmArchiveAll: () => void;
  bulkDeleteConfirm: boolean;
  selectedCount: number;
  onCancelBulkDelete: () => void;
  onConfirmBulkDelete: () => void;
  archivedDeleteConfirm: boolean;
  selectedArchivedCount: number;
  onCancelArchivedDelete: () => void;
  onConfirmArchivedDelete: () => void;
  /** 归档区「清理已归档」：删除当前列表里的全部已归档会话。 */
  clearArchivedConfirm: boolean;
  clearArchivedCount: number;
  onCancelClearArchived: () => void;
  onConfirmClearArchived: () => void;
  deleteTarget: SessionMeta | null;
  descendantCount: (id: string) => number;
  onCancelDelete: () => void;
  onConfirmDelete: () => void;
  /** 父行「清除已结束的子会话」确认：ids = 可清的直接子会话，kept = 将保留数。 */
  clearSubsTarget: { parent: SessionMeta; ids: string[]; kept: number } | null;
  onCancelClearSubs: () => void;
  onConfirmClearSubs: () => void;
}

/**
 * 侧栏的五个破坏性动作确认：一键归档、批量删除、归档区「删除所选」、
 * 归档区「清理已归档」、单条删除（含级联后代提示）。状态与动作仍由
 * AppShell 持有。
 */
export function SidebarConfirmModals({
  archiveAllConfirm,
  archiveCandidateCount,
  onCancelArchiveAll,
  onConfirmArchiveAll,
  bulkDeleteConfirm,
  selectedCount,
  onCancelBulkDelete,
  onConfirmBulkDelete,
  archivedDeleteConfirm,
  selectedArchivedCount,
  onCancelArchivedDelete,
  onConfirmArchivedDelete,
  clearArchivedConfirm,
  clearArchivedCount,
  onCancelClearArchived,
  onConfirmClearArchived,
  deleteTarget,
  descendantCount,
  onCancelDelete,
  onConfirmDelete,
  clearSubsTarget,
  onCancelClearSubs,
  onConfirmClearSubs,
}: SidebarConfirmModalsProps) {
  const t = useTranslations("shell");
  return (
    <>
      {/* P1-1 一键归档确认：候选 = Earlier 里 >14 天无活动且未归档的非置顶会话 */}
      {archiveAllConfirm && (
        <ConfirmModal
          title={t("bulk.confirmArchiveTitle")}
          message={t("bulk.confirmArchiveMessage", { count: archiveCandidateCount })}
          confirmLabel={t("bulk.confirmArchiveConfirm")}
          onConfirm={onConfirmArchiveAll}
          onCancel={onCancelArchiveAll}
        />
      )}

      {/* P1-4 批量删除确认：后端会跳过仍被引用的会话并在侧栏提示 */}
      {bulkDeleteConfirm && (
        <ConfirmModal
          title={t("bulk.confirmDeleteTitle")}
          message={t("bulk.confirmDeleteMessage", { count: selectedCount })}
          confirmLabel={t("bulk.confirmDeleteConfirm")}
          onConfirm={onConfirmBulkDelete}
          onCancel={onCancelBulkDelete}
        />
      )}

      {/* P0-2 归档区「删除所选」：只删选中的已归档子集，确认后清空检索。 */}
      {archivedDeleteConfirm && (
        <ConfirmModal
          title={t("bulk.confirmDeleteTitle")}
          message={t("bulk.confirmDeleteMessage", { count: selectedArchivedCount })}
          confirmLabel={t("bulk.confirmDeleteConfirm")}
          onConfirm={onConfirmArchivedDelete}
          onCancel={onCancelArchivedDelete}
        />
      )}

      {/* 归档区「清理已归档」：一次删光当前列表的全部已归档会话（被引用的
          由后端跳过并列在提示条），确认后清空检索。 */}
      {clearArchivedConfirm && (
        <ConfirmModal
          title={t("bulk.confirmClearTitle")}
          message={t("bulk.confirmClearMessage", { count: clearArchivedCount })}
          confirmLabel={t("bulk.confirmClearConfirm")}
          onConfirm={onConfirmClearArchived}
          onCancel={onCancelClearArchived}
        />
      )}

      {deleteTarget && (
        <ConfirmModal
          title={t("deleteModal.title")}
          message={`${t("deleteModal.message", {
            name: deleteTarget.title || t("session.untitled"),
          })}${
            descendantCount(deleteTarget.id) > 0
              ? ` ${t("deleteModal.cascade", { count: descendantCount(deleteTarget.id) })}`
              : ""
          }`}
          confirmLabel={t("deleteModal.confirm")}
          onConfirm={onConfirmDelete}
          onCancel={onCancelDelete}
        />
      )}

      {clearSubsTarget && (
        <ConfirmModal
          title={t("session.clearFinishedTitle", { count: clearSubsTarget.ids.length })}
          message={`${t("session.clearFinishedMessage")}${
            clearSubsTarget.kept > 0
              ? ` ${t("session.clearFinishedKept", { kept: clearSubsTarget.kept })}`
              : ""
          }`}
          confirmLabel={t("session.clearFinishedConfirm", { count: clearSubsTarget.ids.length })}
          onConfirm={onConfirmClearSubs}
          onCancel={onCancelClearSubs}
        />
      )}
    </>
  );
}
