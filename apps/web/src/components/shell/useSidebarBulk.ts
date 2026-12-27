"use client";

// useSidebarBulk — 侧栏多选清理（P1-4）的状态与批量动作（自 AppShell.tsx
// 机械拆出，行为逐字一致）：selectMode / selected / bulkBusy 与归档、取消
// 归档、删除共用的 runBulk、archiveAll，以及单条删除失败回报。

import { useCallback, useState } from "react";
import { useTranslations } from "next-intl";
import type { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import type { BulkSkippedItem } from "@/components/shell/SidebarBulkBar";

export function useSidebarBulk({
  g,
  pathname,
  router,
}: {
  g: ReturnType<typeof useGinno>;
  pathname: string;
  router: { push: (href: string) => void };
}) {
  const t = useTranslations("shell");
  // 多选清理（P1-4）：selectMode 下点行 = 勾选，不再打开会话。
  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [bulkBusy, setBulkBusy] = useState(false);
  // 删除被引用拒绝的会话（后端 skipped）：批量动作结束后仍留在侧栏提示。
  const [bulkNotice, setBulkNotice] = useState<BulkSkippedItem[]>([]);
  const [bulkError, setBulkError] = useState<string | null>(null);
  // 单条删除失败回报（removeSession 不再静默吞错）：被引用 → 复用批量删除
  // 的侧栏提示条（bulk.skipped 文案同样适用 count=1）；其他失败（网络等）
  // → 红色错误条。定义晚于 confirmDelete 但点击时才执行，无 TDZ 问题。
  const reportRemoveFailure = useCallback((
    id: string,
    title: string,
    r?: { ok: boolean; references?: string[] },
  ) => {
    if (r?.ok) return;
    if (r?.references?.length) {
      setBulkNotice([{ id, title, references: r.references }]);
    } else {
      setBulkError(t("bulk.deleteFailed"));
    }
  }, [t]);
  const [archiveAllConfirm, setArchiveAllConfirm] = useState(false);
  const [bulkDeleteConfirm, setBulkDeleteConfirm] = useState(false);
  // 已归档选中项的「删除所选」确认（只作用于归档子集，不动普通选中行）。
  const [archivedDeleteConfirm, setArchivedDeleteConfirm] = useState(false);
  // 归档区「清理已归档」确认：删光当前列表的全部已归档会话。
  const [clearArchivedConfirm, setClearArchivedConfirm] = useState(false);
  const toggleSelect = useCallback((id: string) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    }), []);
  const exitSelect = () => {
    setSelectMode(false);
    setSelected(new Set());
  };

  // P1-4 批量动作：归档/取消归档/删除共用。删除被引用时后端会跳过并回报
  // skipped —— 这里把标题和引用落成侧栏提示，其余情况清空旧提示。
  const runBulk = async (action: "archive" | "unarchive" | "delete", idsOverride?: string[]) => {
    const ids = idsOverride ?? [...selected];
    if (!ids.length || bulkBusy) return;
    // 删除后 store 会把行移除，先快照标题供 skipped 提示使用。
    const titles = new Map(g.sessions.map((s) => [s.id, s.title || t("session.untitled")]));
    // 正在看的会话**真的被删掉**时，reload 不会自动清 activeSessionId（单条
    // 删除走 removeSession 才清）——这里主动回首页，避免停在已不存在的会话上。
    // 被引用跳过（skipped）的会话不算。
    const currentId = g.activeSessionId;
    setBulkBusy(true);
    setBulkError(null);
    try {
      const r = await api.bulkSessions(action, ids);
      const deletedActive =
        action === "delete" && !!currentId && (r.done ?? []).includes(currentId);
      if (action === "delete" && r.skipped?.length) {
        setBulkNotice(
          r.skipped.map((k) => ({
            id: k.id,
            title: titles.get(k.id) ?? k.id,
            references: k.references,
          })),
        );
      } else {
        setBulkNotice([]);
      }
      exitSelect();
      await g.reloadSessions();
      if (deletedActive) {
        g.setActiveSession(null);
        if (pathname !== "/") router.push("/");
      }
    } catch {
      setBulkError(t("bulk.failed"));
    } finally {
      setBulkBusy(false);
    }
  };
  const archiveAll = async (archiveCandidates: { id: string }[]) => {
    const ids = archiveCandidates.map((s) => s.id);
    setArchiveAllConfirm(false);
    if (!ids.length || bulkBusy) return;
    setBulkBusy(true);
    setBulkError(null);
    try {
      await api.bulkSessions("archive", ids);
      setBulkNotice([]);
      await g.reloadSessions();
    } catch {
      setBulkError(t("bulk.failed"));
    } finally {
      setBulkBusy(false);
    }
  };

  return {
    selectMode, setSelectMode, selected, bulkBusy, bulkNotice, setBulkNotice, bulkError, setBulkError,
    reportRemoveFailure, toggleSelect, exitSelect, runBulk, archiveAll,
    archiveAllConfirm, setArchiveAllConfirm, bulkDeleteConfirm, setBulkDeleteConfirm,
    archivedDeleteConfirm, setArchivedDeleteConfirm, clearArchivedConfirm, setClearArchivedConfirm,
  };
}
