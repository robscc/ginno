"use client";

/** Settings → 会话文件. Every session owns a files directory
 * (`~/.ginno/projects/<slug>/sessions/<session_id>/`) that is created with the
 * session and PRESERVED when the session is deleted. This module lists those
 * directories (including orphaned ones whose session was deleted) and lets you
 * browse, reveal, and delete files / whole directories. */

import { useCallback, useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { ChevronDown, ChevronRight, FileText, Folder, FolderOpen, Loader2, Trash2 } from "lucide-react";
import * as api from "@/lib/runtime";
import type { SessionDirEntry, SessionDirSummary } from "@/lib/types";
import { ConfirmModal } from "../ConfirmModal";

function fmtBytes(n: number): string {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < u.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(v >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
}
function fmtTime(ts: number): string {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (x: number) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

type ConfirmTarget =
  | { kind: "file"; slug: string; sid: string; path: string; label: string; parentKey: string }
  | { kind: "dir"; slug: string; sid: string; path: string; label: string }
  | { kind: "orphans" };

// Stale-while-revalidate: the directory scan is the slow part of this page, so
// re-entering it paints the last result immediately and refreshes in the
// background (the server also caches per-dir stats for 30s).
let cachedDirs: SessionDirSummary[] | null = null;

export function SessionFilesSettings() {
  const t = useTranslations("settings.sessionFiles");
  const [dirs, setDirs] = useState<SessionDirSummary[]>(cachedDirs ?? []);
  const [loading, setLoading] = useState(cachedDirs === null);
  const [listings, setListings] = useState<Record<string, SessionDirEntry[]>>({});
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const [confirm, setConfirm] = useState<ConfirmTarget | null>(null);
  const [msg, setMsg] = useState("");

  const key = (slug: string, sid: string, sub: string) => `${slug}/${sid}|${sub}`;

  // 孤儿目录(会话已删、文件残留):一键清理按钮的显示条件与确认文案数据。
  const orphans = dirs.filter((d) => d.orphaned);
  const orphanBytes = orphans.reduce((acc, d) => acc + (d.total_bytes || 0), 0);

  const load = useCallback(async () => {
    try {
      const r = await api.listSessionFileDirs();
      const rows = r.sessions || [];
      cachedDirs = rows;
      setDirs(rows);
    } catch {
      /* ignore */
    } finally {
      setLoading(false);
    }
  }, []);

  // Re-fetch every currently-open listing (after a delete mutates the tree).
  const reloadOpen = useCallback(async () => {
    await load();
    const entries = Object.entries(open);
    for (const [k, isOpen] of entries) {
      if (!isOpen) continue;
      const [head, sub] = k.split("|");
      const [slug, sid] = head.split("/");
      try {
        const r = await api.listSessionDirFiles(slug, sid, sub || undefined);
        setListings((p) => ({ ...p, [k]: r.entries || [] }));
      } catch {
        /* ignore */
      }
    }
  }, [load, open]);

  useEffect(() => {
    load();
  }, [load]);

  async function toggle(slug: string, sid: string, sub: string) {
    const k = key(slug, sid, sub);
    if (open[k]) {
      setOpen((p) => ({ ...p, [k]: false }));
      return;
    }
    if (!listings[k]) {
      try {
        const r = await api.listSessionDirFiles(slug, sid, sub || undefined);
        setListings((p) => ({ ...p, [k]: r.entries || [] }));
      } catch {
        setListings((p) => ({ ...p, [k]: [] }));
      }
    }
    setOpen((p) => ({ ...p, [k]: true }));
  }

  // 参数改名 target：避免遮蔽外层的 t（useTranslations）
  async function doDelete(target: ConfirmTarget) {
    setConfirm(null);
    // 一键清理孤儿目录:后端按目录清理(活跃会话不受影响),结果按条反馈。
    if (target.kind === "orphans") {
      try {
        const r = await api.cleanupOrphanSessionDirs();
        if (r.removed.length === 0 && r.failed.length === 0) {
          setMsg(t("cleanupNothing"));
        } else if (r.failed.length > 0) {
          setMsg(t("cleanupPartial", { ok: r.removed.length, failed: r.failed.length }));
        } else {
          setMsg(t("cleanupDone", { n: r.removed.length, size: fmtBytes(r.freed_bytes) }));
        }
        await load();
      } catch {
        setMsg(t("deleteFailed"));
      }
      return;
    }
    try {
      if (target.kind === "file") {
        const r = await api.deleteSessionFile(target.slug, target.sid, target.path);
        setMsg(r.ok ? t("deleted", { name: target.label }) : r.error || t("deleteFailed"));
      } else {
        const r = await api.deleteSessionDir(target.slug, target.sid, target.path || undefined);
        setMsg(r.ok ? t("deleted", { name: target.label }) : r.error || t("deleteFailed"));
      }
      await reloadOpen();
    } catch {
      setMsg(t("deleteFailed"));
    }
  }

  function reveal(slug: string, sid: string, path: string) {
    api.revealSessionFile(slug, sid, path).catch(() => {});
  }

  // Render the entries of one directory level; recurses into subdirectories.
  // ``orphaned`` = the session was deleted; only then are files deletable.
  function renderLevel(slug: string, sid: string, sub: string, depth: number, orphaned: boolean) {
    const k = key(slug, sid, sub);
    const entries = listings[k];
    if (!open[k] || !entries) return null;
    if (!entries.length)
      return (
        <div className="py-1 text-xs text-faint" style={{ paddingLeft: depth * 18 + 26 }}>
          {t("emptyDir")}
        </div>
      );
    return (
      <div>
        {entries.map((e) => {
          const subPath = sub ? `${sub}/${e.name}` : e.name;
          if (e.type === "dir") {
            const isOpen = !!open[key(slug, sid, subPath)];
            return (
              <div key={subPath}>
                <button
                  onClick={() => toggle(slug, sid, subPath)}
                  className="flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-left text-xs text-muted hover:bg-line2/40"
                  style={{ paddingLeft: depth * 18 + 8 }}
                >
                  {isOpen ? (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                  )}
                  <Folder className="h-3.5 w-3.5 shrink-0 text-amber" />
                  <span className="truncate">{e.name}</span>
                </button>
                {renderLevel(slug, sid, subPath, depth + 1, orphaned)}
              </div>
            );
          }
          return (
            <div
              key={subPath}
              className="group flex items-center gap-1.5 rounded-md px-2 py-1 text-xs text-muted hover:bg-line2/40"
              style={{ paddingLeft: depth * 18 + 26 }}
            >
              <FileText className="h-3.5 w-3.5 shrink-0 text-faint" />
              <span className="min-w-0 flex-1 truncate">{e.name}</span>
              <span className="shrink-0 text-[10px] text-faint">{fmtBytes(e.size)}</span>
              <button
                title={t("revealTitle")}
                onClick={() => reveal(slug, sid, subPath)}
                className="shrink-0 rounded px-1 text-[10px] text-faint opacity-0 transition-opacity hover:text-txt group-hover:opacity-100"
              >
                {t("reveal")}
              </button>
              {orphaned && (
                <button
                  title={t("deleteFileTitle")}
                  onClick={() =>
                    setConfirm({ kind: "file", slug, sid, path: subPath, label: e.name, parentKey: k })
                  }
                  className="shrink-0 rounded p-0.5 text-faint opacity-0 transition-opacity hover:text-red group-hover:opacity-100"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
          );
        })}
      </div>
    );
  }

  return (
    <div className="px-8 py-7">
      <div className="flex items-center gap-3">
        <h2 className="text-lg font-semibold text-txt">{t("title")}</h2>
        {/* 一键清理:所有「会话已删但文件残留」的目录(2026-10-21)。有孤儿
            才显示——干净状态下不出按钮。 */}
        {orphans.length > 0 && (
          <button
            onClick={() => setConfirm({ kind: "orphans" })}
            className="ml-auto flex items-center gap-1.5 rounded-md border border-amber/40 bg-amber/10 px-2.5 py-1 text-xs text-amber transition-colors hover:bg-amber/20"
            title={t("cleanupTitle")}
          >
            <Trash2 className="h-3.5 w-3.5" />
            {t("cleanupButton", { n: orphans.length, size: fmtBytes(orphanBytes) })}
          </button>
        )}
      </div>
      <p className="mt-1 text-sm text-muted">{t("description")}</p>

      {dirs.length === 0 && loading ? (
        <div
          role="status"
          className="mt-6 flex items-center justify-center gap-2 rounded-xl border border-line bg-card p-6 text-sm text-muted"
        >
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
          {t("loading")}
        </div>
      ) : dirs.length === 0 ? (
        <div className="mt-6 rounded-xl border border-line bg-card p-6 text-center text-sm text-faint">
          {t("empty")}
        </div>
      ) : (
        <div className="mt-4 space-y-2">
          {dirs.map((d) => {
            const rootKey = key(d.project_slug, d.session_id, "");
            const isOpen = !!open[rootKey];
            return (
              <div key={rootKey} className="rounded-xl border border-line bg-card p-3">
                <div className="flex items-center gap-2">
                  <button
                    onClick={() => toggle(d.project_slug, d.session_id, "")}
                    className="flex min-w-0 flex-1 items-center gap-2 text-left"
                  >
                    {isOpen ? (
                      <ChevronDown className="h-4 w-4 shrink-0 text-muted" />
                    ) : (
                      <ChevronRight className="h-4 w-4 shrink-0 text-muted" />
                    )}
                    <FolderOpen className="h-4 w-4 shrink-0" style={{ color: "#38bdf8" }} />
                    <span className="truncate text-sm text-txt">
                      {d.title || t("untitled")}
                    </span>
                    <span className="truncate font-mono text-[10px] text-faint">{d.session_id}</span>
                    {d.orphaned && (
                      <span className="shrink-0 rounded-full bg-amber/15 px-2 py-0.5 text-[10px] font-medium text-amber">
                        {t("deletedSession")}
                      </span>
                    )}
                  </button>
                  <span className="shrink-0 text-[11px] text-faint">
                    {t("filesCount", { count: d.file_count, size: fmtBytes(d.total_bytes), time: fmtTime(d.mtime) })}
                  </span>
                  <button
                    title={t("revealTitle")}
                    onClick={() => reveal(d.project_slug, d.session_id, "")}
                    className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-muted hover:text-txt"
                  >
                    {t("openButton")}
                  </button>
                  {d.orphaned ? (
                    <button
                      title={t("deleteDirTitle")}
                      onClick={() =>
                        setConfirm({
                          kind: "dir",
                          slug: d.project_slug,
                          sid: d.session_id,
                          path: "",
                          label: d.title || d.session_id,
                        })
                      }
                      className="shrink-0 rounded p-1 text-muted hover:text-red"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  ) : (
                    <span
                      title={t("inUseTitle")}
                      className="shrink-0 rounded-full bg-line2/60 px-2 py-0.5 text-[10px] text-faint"
                    >
                      {t("inUse")}
                    </span>
                  )}
                </div>
                {renderLevel(d.project_slug, d.session_id, "", 0, d.orphaned)}
              </div>
            );
          })}
        </div>
      )}

      {msg && <div className="mt-3 text-xs text-muted">{msg}</div>}

      {confirm && (
        <ConfirmModal
          title={
            confirm.kind === "orphans"
              ? t("confirmTitleOrphans")
              : confirm.kind === "file"
                ? t("confirmTitleFile")
                : t("confirmTitleDir")
          }
          message={
            confirm.kind === "orphans"
              ? t("confirmOrphans", { n: orphans.length, size: fmtBytes(orphanBytes) })
              : confirm.kind === "file"
                ? t("confirmFile", { name: confirm.label })
                : t("confirmDir", { name: confirm.label })
          }
          confirmLabel={t("deleteLabel")}
          onConfirm={() => doDelete(confirm)}
          onCancel={() => setConfirm(null)}
        />
      )}
    </div>
  );
}
