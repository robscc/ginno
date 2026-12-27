"use client";

// 自 ArtifactsPanel.tsx 拆出的产物悬浮检视卡（ArtifactMetaCard + Rect）：
// 展示注入用的 schema 摘要与来源，并支持更正名称 / 类型 / 摘要。实现原样
// 搬移；面板侧以 `export { ... } from "./ArtifactMetaCard"` 保持原导出面。
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import {
  AlertTriangle,
  Check,
  Copy,
  Download,
  ExternalLink,
  FileText,
  Loader2,
  Pencil,
  Trash2,
  X,
} from "lucide-react";
import * as api from "@/lib/runtime";
import { useGinno } from "@/lib/store";
import { hasOpenConfirmModal } from "@/components/ConfirmModal";
import { isDesktop } from "@/lib/desktop";
import { pushNotice } from "@/lib/notice";
import type { Artifact, ArtifactMeta } from "@/lib/types";
import { ICON, KIND_LABEL, ImageGroupRow, MetaRow, fmtBytes, FILE_KINDS, FILE_KIND_LABEL } from "./ArtifactsPanel";

export interface Rect {
  top: number;
  bottom: number;
  left: number;
}

/** Hover inspector for one artifact. Shows exactly what prompt injection
 *  would use (schema summary + provenance), and lets the user correct
 *  name / kinds / the summary — corrections persist and win over recomputation.
 *  Exported so other panels (e.g. TODO associations) can reuse the same card. */
export function ArtifactMetaCard({
  artifact,
  rect,
  editing,
  setEditing,
  onClose,
  onPin,
  onRelinked,
}: {
  artifact: Artifact;
  rect: Rect;
  editing: boolean;
  setEditing: (v: boolean) => void;
  onClose: () => void;
  onPin?: () => void;
  onRelinked?: () => void;
}) {
  const g = useGinno();
  // i18n：t 元数据卡片框架文案（名称/路径/摘要内容是用户数据，不翻译），tc 通用按钮
  const t = useTranslations("right.artifacts");
  const tc = useTranslations("right.common");
  const tf = useTranslations("composer.fileFailure");
  const [meta, setMeta] = useState<ArtifactMeta | null>(null);
  const [loadError, setLoadError] = useState("");
  // edit draft + status
  const [draft, setDraft] = useState({ name: "", kind: "", schema: "", file_kind: "" });
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [savedFlash, setSavedFlash] = useState(false);
  const [copied, setCopied] = useState(false);
  const [relinkMeta, setRelinkMeta] = useState<ArtifactMeta | null>(null);
  const [relinking, setRelinking] = useState(false);
  const [relinkPath, setRelinkPath] = useState("");
  const [relinkError, setRelinkError] = useState("");
  const desktop = isDesktop();

  // 相对时间文案（common 域，按当前 locale 组装）
  const rel = (ts: number): string => {
    const d = Date.now() / 1000 - ts;
    if (d < 60) return tc("relNow");
    if (d < 3600) return tc("relMinutes", { n: Math.floor(d / 60) });
    if (d < 86400) return tc("relHours", { n: Math.floor(d / 3600) });
    if (d < 86400 * 30) return tc("relDays", { n: Math.floor(d / 86400) });
    return new Date(ts * 1000).toLocaleDateString();
  };
  // kind / file_kind → 当前语言文案（未登记的值原样回显）
  const kindLabel = (k: string): string => {
    const key = KIND_LABEL[k];
    return key ? t(key) : k;
  };
  const fileKindLabel = (k: string | undefined): string => {
    if (!k) return "—";
    const key = FILE_KIND_LABEL[k];
    return key ? t(key) : k;
  };

  async function load() {
    setLoadError("");
    try {
      const m = await api.getArtifactMetadata(artifact.id);
      if (!m.ok) throw new Error(m.error || t("meta.loadFailedShort"));
      setMeta(m);
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : t("meta.runtimeNotReady"));
    }
  }
  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [artifact.id]);

  // Escape: in edit mode → discard draft back to view; in view mode → close.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || hasOpenConfirmModal()) return;
      e.stopPropagation();
      if (saving) return;
      if (relinking) cancelRelink();
      else if (editing) setEditing(false);
      else onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [editing, relinking, saving, setEditing, onClose]);

  const enterEdit = () => {
    if (!meta) return;
    setDraft({
      name: meta.artifact?.name ?? "",
      kind: meta.artifact?.kind ?? "file",
      // Start from whatever currently gets injected (override or computed),
      // so a correction is an edit, not a rewrite from scratch.
      schema: meta.schema ?? "",
      file_kind: meta.file?.kind ?? "",
    });
    setSaveError("");
    setEditing(true);
  };

  const dirty =
    !!meta &&
    (draft.name !== (meta.artifact?.name ?? "") ||
      draft.kind !== (meta.artifact?.kind ?? "") ||
      draft.schema !== (meta.schema ?? "") ||
      draft.file_kind !== (meta.file?.kind ?? ""));

  async function save() {
    setSaving(true);
    setSaveError("");
    const patch: Record<string, string> = { name: draft.name, kind: draft.kind, schema: draft.schema };
    if (meta?.file) patch.file_kind = draft.file_kind;
    const r = await g.patchArtifact(artifact.id, patch);
    setSaving(false);
    if (!r.ok) {
      setSaveError(r.error || t("meta.saveFailed"));
      return;
    }
    setEditing(false);
    setSavedFlash(true);
    window.setTimeout(() => setSavedFlash(false), 1800);
    await load(); // reflect the canonical (trimmed/whitelisted) record + new provenance
  }

  function cancelRelink() {
    setRelinking(false);
    setRelinkMeta(null);
    setRelinkPath("");
    setRelinkError("");
  }

  async function startRelink() {
    onPin?.();
    setRelinkError("");
    setSaving(true);
    try {
      const details = await api.getArtifactMetadata(artifact.id, "default", { candidates: true });
      if (!details.ok || !details.artifact || details.exists) {
        setRelinkError(t("meta.relinkConflict"));
        return;
      }
      setRelinkMeta(details);
      setRelinking(true);
    } catch {
      setRelinkError(t("meta.relinkFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function browseForRelink() {
    try {
      const { open } = await import("@tauri-apps/plugin-dialog");
      const path = await open({ multiple: false, directory: false });
      if (typeof path === "string") setRelinkPath(path);
    } catch {
      setRelinkError(t("meta.relinkFailed"));
    }
  }

  async function submitRelink() {
    const expectedRef = relinkMeta?.artifact?.ref;
    if (!expectedRef || !relinkPath || saving) return;
    setSaving(true);
    setRelinkError("");
    try {
      const result = await g.patchArtifact(artifact.id, {
        relink: { path: relinkPath, expected_ref: expectedRef, expected_file_id: relinkMeta?.file?.id ?? null },
      });
      if (!result.ok) {
        const key = result.error === "relink_conflict" ? "relinkConflict"
          : result.error === "relink_target_in_use" ? "relinkTargetInUse"
          : result.error === "relink_invalid_target" ? "relinkInvalidTarget"
          : "relinkFailed";
        setRelinkError(t(`meta.${key}`));
        return;
      }
      cancelRelink();
      onRelinked?.();
      await load();
    } finally {
      setSaving(false);
    }
  }

  async function copyPath(p: string) {
    try {
      await navigator.clipboard.writeText(p);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      /* clipboard unavailable — ignore */
    }
  }

  // Flip above/below so the card never overflows the viewport vertically.
  const vh = typeof window !== "undefined" ? window.innerHeight : 900;
  const flip = rect.top > vh * 0.55;
  const maxW = Math.max(280, Math.min(380, rect.left - 32));
  const posStyle: React.CSSProperties = flip
    ? { right: window.innerWidth - rect.left + 10, bottom: vh - rect.bottom + 6, maxHeight: rect.bottom - 16 }
    : { right: window.innerWidth - rect.left + 10, top: Math.max(8, rect.top - 6), maxHeight: vh - rect.top - 16 };

  const Ic = ICON[artifact.kind] || FileText;
  const isFile = artifact.kind === "file" || artifact.kind === "image";

  return (
    <div
      className="meta-pop-in fixed z-50 flex flex-col overflow-hidden rounded-xl border border-line bg-panel shadow-2xl"
      style={{ ...posStyle, width: maxW }}
      role="dialog"
      aria-label={t("meta.cardLabel", { name: artifact.name })}
    >
      {/* header */}
      <div className="flex items-center gap-2 border-b border-line px-3.5 py-2.5">
        <Ic className="h-4 w-4 shrink-0 text-violet" />
        {editing ? (
          <input
            value={draft.name}
            onChange={(e) => setDraft((d) => ({ ...d, name: e.target.value }))}
            className="min-w-0 flex-1 rounded border border-line2 bg-base/60 px-1.5 py-0.5 text-sm text-txt outline-none focus:border-violet"
            placeholder={t("meta.namePlaceholder")}
          />
        ) : (
          <span className="min-w-0 flex-1 truncate text-sm font-semibold text-txt">{artifact.name}</span>
        )}
        <span className="shrink-0 rounded-full bg-violet/15 px-2 py-0.5 text-[10px] text-violet">
          {editing ? (
            <select
              value={draft.kind}
              onChange={(e) => setDraft((d) => ({ ...d, kind: e.target.value }))}
              className="bg-transparent text-[10px] outline-none"
            >
              {Object.entries(KIND_LABEL).map(([k, key]) => (
                <option key={k} value={k} className="bg-panel text-txt">
                  {t(key)}
                </option>
              ))}
            </select>
          ) : (
            kindLabel(artifact.kind)
          )}
        </span>
        {savedFlash && <Check className="h-3.5 w-3.5 shrink-0 text-emerald-400" />}
        {!editing && (
          <button
            onClick={enterEdit}
            disabled={!meta}
            title={t("meta.editTitle")}
            className="shrink-0 rounded-md p-1 text-muted hover:bg-card2 hover:text-txt disabled:opacity-40"
          >
            <Pencil className="h-3.5 w-3.5" />
          </button>
        )}
        <button
          onClick={onClose}
          title={tc("close")}
          className="shrink-0 rounded-md p-1 text-muted hover:bg-card2 hover:text-txt"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="flex-1 space-y-3 overflow-y-auto px-3.5 py-3">
        {loadError && <div className="selectable text-xs text-red">{t("meta.loadFailed", { e: loadError })}</div>}
        {!meta && !loadError && (
          <div className="space-y-2 py-1">
            <div className="h-3 w-2/3 animate-pulse rounded bg-card2" />
            <div className="h-3 w-1/2 animate-pulse rounded bg-card2" />
            <div className="h-16 w-full animate-pulse rounded bg-card2" />
          </div>
        )}

        {meta && (
          <>
            {/* missing-file warning — the first thing to verify */}
            {isFile && meta.exists === false && artifact.origin !== "remote" && (
              <div className="flex items-center gap-2 rounded-lg border border-yellow/40 bg-yellow/10 px-2.5 py-1.5 text-[11px] text-yellow">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                {t("meta.fileMissing")}
              </div>
            )}

            {isFile && meta.exists === false && artifact.origin !== "remote" && onPin && !editing && (
              <div className="space-y-2">
                {!relinking ? (
                  <button type="button" onClick={() => void startRelink()} disabled={saving}
                    className="rounded border border-line2 px-2 py-1 text-xs text-txt disabled:opacity-40">
                    {t("meta.relinkStart")}
                  </button>
                ) : (
                  <fieldset disabled={saving} className="space-y-2 rounded border border-line px-2 py-1.5 text-xs">
                    <legend className="px-1 text-txt">{t("meta.relinkChoose")}</legend>
                    {relinkMeta?.relink_candidates?.map((path) => (
                      <label key={path} className="flex items-start gap-2">
                        <input type="radio" name={`relink-${artifact.id}`} checked={relinkPath === path}
                          onChange={() => setRelinkPath(path)} />
                        <span className="break-all text-txt">{path}</span>
                      </label>
                    ))}
                    {!relinkMeta?.relink_candidates?.length && <p className="text-muted">{t("meta.relinkNoCandidates")}</p>}
                    {desktop && (
                      <button type="button" onClick={() => void browseForRelink()}
                        className="rounded border border-line2 px-2 py-1 text-txt">
                        {t("meta.relinkBrowse")}
                      </button>
                    )}
                    {relinkPath && !relinkMeta?.relink_candidates?.includes(relinkPath) && (
                      <p className="break-all text-txt">{relinkPath}</p>
                    )}
                    <div className="flex gap-2">
                      <button type="button" onClick={cancelRelink} className="rounded border border-line2 px-2 py-1 text-muted">
                        {tc("cancel")}
                      </button>
                      <button type="button" disabled={!relinkPath} onClick={() => void submitRelink()}
                        className="rounded bg-violet px-2 py-1 text-white disabled:opacity-40">
                        {t("meta.relinkSubmit")}
                      </button>
                    </div>
                  </fieldset>
                )}
                {relinkError && <p role="alert" className="text-xs text-red">{relinkError}</p>}
              </div>
            )}

            <div className="space-y-1.5">
              <MetaRow label={t("meta.path")}>
                <span className="flex items-center gap-1">
                  <code
                    className="min-w-0 flex-1 truncate font-mono text-[11px] text-muted"
                    title={meta.file?.path || artifact.ref || "—"}
                  >
                    {meta.file?.path || artifact.ref || "—"}
                  </code>
                  {(meta.file?.path || artifact.ref) && (
                    <button
                      onClick={() => void copyPath(meta.file?.path || artifact.ref)}
                      title={t("meta.copyPath")}
                      className="shrink-0 rounded p-0.5 text-faint hover:bg-card2 hover:text-txt"
                    >
                      {copied ? (
                        <Check className="h-3 w-3 text-emerald-400" />
                      ) : (
                        <Copy className="h-3 w-3" />
                      )}
                    </button>
                  )}
                </span>
              </MetaRow>
              {isFile && meta.file && (
                <>
                  <MetaRow label={t("meta.size")}>
                    <span className="text-[11px] text-muted">
                      {fmtBytes(meta.file.size)}
                      {meta.file.mime ? ` · ${meta.file.mime}` : ""}
                    </span>
                  </MetaRow>
                  <MetaRow label={t("meta.detectedType")}>
                    {editing ? (
                      <select
                        value={draft.file_kind}
                        onChange={(e) => setDraft((d) => ({ ...d, file_kind: e.target.value }))}
                        className="rounded border border-line2 bg-base/60 px-1 py-0.5 text-[11px] text-txt outline-none focus:border-violet"
                      >
                        {FILE_KINDS.map((k) => (
                          <option key={k} value={k} className="bg-panel text-txt">
                            {fileKindLabel(k)}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <span className="text-[11px] text-muted">{fileKindLabel(meta.file.kind)}</span>
                    )}
                  </MetaRow>
                </>
              )}
              <MetaRow label={t("meta.session")}>
                <span className="font-mono text-[11px] text-muted">
                  {artifact.session_id ? artifact.session_id.slice(0, 8) : "—"}
                </span>
              </MetaRow>
              <MetaRow label={t("meta.added")}>
                <span className="text-[11px] text-muted">{rel(artifact.created)}</span>
              </MetaRow>
            </div>

            {/* schema summary — what actually lands in the model context */}
            <div className="rounded-lg border border-line bg-card/50">
              <div className="flex items-center gap-2 border-b border-line px-2.5 py-1.5">
                <span className="text-[11px] font-medium text-txt">{t("meta.schemaSummary")}</span>
                {meta.schema ? (
                  <span
                    className={`rounded-full px-1.5 py-px text-[10px] ${
                      meta.schema_source === "override"
                        ? "bg-emerald-500/15 text-emerald-400"
                        : "bg-card2 text-faint"
                    }`}
                  >
                    {meta.schema_source === "override" ? t("meta.manualOverride") : t("meta.autoComputed")}
                  </span>
                ) : (
                  <span className="rounded-full bg-card2 px-1.5 py-px text-[10px] text-faint">
                    {t("meta.schemaNone")}
                  </span>
                )}
              </div>
              {editing ? (
                <textarea
                  value={draft.schema}
                  onChange={(e) => setDraft((d) => ({ ...d, schema: e.target.value }))}
                  rows={5}
                  placeholder={t("meta.schemaPlaceholder")}
                  className="w-full resize-y bg-transparent px-2.5 py-2 font-mono text-[11px] leading-relaxed text-txt outline-none"
                />
              ) : (
                <div className="max-h-32 overflow-y-auto px-2.5 py-2">
                  {meta.schema ? (
                    <pre className="whitespace-pre-wrap break-all font-mono text-[11px] leading-relaxed text-muted">
                      {meta.schema}
                    </pre>
                  ) : (
                    <span className="text-[11px] text-faint">{t("meta.noSchema")}</span>
                  )}
                </div>
              )}
              <div className="border-t border-line px-2.5 py-1.5 text-[10px] leading-snug text-faint">
                {editing ? t("meta.editHint") : t("meta.viewHint")}
              </div>
            </div>
          </>
        )}
      </div>

      {/* edit footer */}
      {editing && (
        <div className="flex items-center gap-2 border-t border-line px-3.5 py-2">
          {saveError && <span className="selectable min-w-0 flex-1 truncate text-[11px] text-red">{saveError}</span>}
          <div className="ml-auto flex gap-2">
            <button
              onClick={() => setEditing(false)}
              disabled={saving}
              className="rounded-lg border border-line2 px-3 py-1 text-xs text-muted hover:text-txt disabled:opacity-40"
            >
              {tc("cancel")}
            </button>
            <button
              onClick={() => void save()}
              disabled={saving || !dirty}
              title={!dirty ? t("meta.noChanges") : undefined}
              className="flex items-center gap-1 rounded-lg bg-violet px-3 py-1 text-xs font-medium text-white hover:opacity-90 disabled:opacity-40"
            >
              {saving && <Loader2 className="h-3 w-3 animate-spin" />}
              {t("meta.save")}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
