"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { ArrowLeft, Eye, Link2, Network, Pencil, Save } from "lucide-react";
import * as api from "@/lib/runtime";
import type { WikiPageDoc } from "@/lib/types";
import { Markdown } from "@/components/chat/Markdown";
import { clearDraft, draftKey, readDraft, stashDraft, type PageDraft } from "./pageDraft";
import { CitingAnswers } from "./CitingAnswers";
import { ConflictDiff } from "@/components/right/code/ConflictDiff";

export interface ViewTarget {
  path?: string;
  title?: string;
  vault?: string;
  reference?: boolean;
  draft?: boolean;
}

const sanitize = (text: string) => text.replace(/[<>:"/\\|?*\x00-\x1f]/g, "").replace(/\s+/g, " ").trim().slice(0, 80) || "untitled";

function pageBody(raw: string, title: string) {
  const body = raw.replace(/^---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*\r?\n?/, "").trimStart();
  const [head, ...lines] = body.split("\n");
  return /^#[ \t]+/.test(head) && head.replace(/^#[ \t]+/, "").trim() === title.trim() ? lines.join("\n") : body;
}

export function PageViewer({ target, onNavigate, onSaved, onClose, backLabel, onShowGraph, onFind, onOpenSession }: {
  target: ViewTarget | null;
  onNavigate: (ref: string) => void;
  onSaved: () => void;
  onClose: () => void;
  backLabel: string;
  onShowGraph?: () => void;
  onFind: (query: string) => void;
  onOpenSession: (sessionId: string, messageId?: string) => void;
}) {
  const t = useTranslations("kb.viewer");
  const [doc, setDoc] = useState<WikiPageDoc | null>(null);
  const [draft, setDraft] = useState<PageDraft>({ text: "" });
  const [path, setPath] = useState("");
  const [mode, setMode] = useState<"read" | "edit" | "preview">("read");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; ok?: boolean } | null>(null);
  const [conflict, setConflict] = useState<WikiPageDoc | null | undefined>();
  const [compare, setCompare] = useState(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const savePending = useRef(false);
  const loadSequence = useRef(0);
  const [key, setKey] = useState("");
  const [dirty, setDirty] = useState(false);
  const [durable, setDurable] = useState(true);
  const { path: targetPath, title: targetTitle, vault, reference } = target ?? {};



  useEffect(() => {
    loadSequence.current += 1;
    setDoc(null);
    setConflict(undefined);
    setCompare(false);
    setMessage(null);
    setLoading(false);
    if (!targetPath && !targetTitle) return;
    let active = true;
    setLoading(true);
    api.kbWikiPage(targetPath, targetTitle, vault).then(result => {
      if (!active) return;
      setDoc(result);
      if (!result.ok || (!result.exists && reference)) return;
      const label = targetTitle || targetPath || "";
      const initialPath = result.exists ? result.path
        : targetPath?.match(/\.(md|markdown)$/i) ? targetPath : `${sanitize(label)}.md`;
      const storageKey = draftKey(result.vault_id, initialPath);
      const saved = readDraft(storageKey);
      setKey(storageKey);
      setPath(saved?.path ?? initialPath);
      setDirty(!!saved);
      setDurable(true);
      setDraft(saved ?? { text: result.exists ? result.raw : `# ${label}\n\n`, version: result.version });
      setMode(result.exists ? "read" : "edit");
      if (saved && result.exists && saved.version !== result.version) setConflict(result);
    }).catch(() => {
      if (active) setMessage({ text: t("loadFailed") });
    }).finally(() => {
      if (active) setLoading(false);
    });
    return () => { active = false; };
  }, [targetPath, targetTitle, vault, reference, t]);

  function changeDraft(next: PageDraft) {
    setDraft(next);
    if (doc?.exists && next.text === doc.raw && next.version === doc.version) {
      clearDraft(key, draft);
      setDirty(false);
    } else {
      setDurable(stashDraft(key, next));
      setDirty(true);
    }
  }

  function discardDraft() {
    clearDraft(key, draft);
    const current = conflict || doc;
    if (!current) return;
    if (conflict) setDoc(conflict);
    setConflict(undefined);
    setDirty(false);
    if (!current.exists) { onClose(); return; }
    setDraft({ text: current.raw, version: current.version });
    setMode("read");
  }

  function insertLink() {
    const input = textarea.current;
    if (!input) return;
    const { selectionStart, selectionEnd } = input;
    const selected = draft.text.slice(selectionStart, selectionEnd);
    changeDraft({ ...draft, text: `${draft.text.slice(0, selectionStart)}[[${selected}]]${draft.text.slice(selectionEnd)}` });
    requestAnimationFrame(() => {
      input.focus();
      const caret = selectionStart + selected.length + 2;
      input.setSelectionRange(caret, caret);
    });
  }

  async function save() {
    if (!doc || savePending.current || conflict !== undefined) return;
    savePending.current = true;
    const sequence = loadSequence.current;
    setBusy(true);
    setMessage(null);
    try {
      const result = doc.exists
        ? await api.kbWikiPutPage(doc.path, draft.text, draft.version, doc.vault_id)
        : await api.kbWikiCreatePage(path.trim(), draft.text, doc.vault_id);
      if (result.ok) {
        const updated = result.page ?? await api.kbWikiPage(result.path || path, "", doc.vault_id);
        clearDraft(key, draft);
        if (loadSequence.current === sequence) {
          setDoc(updated);
          setKey(draftKey(updated.vault_id, updated.path));
          setDirty(false);
          setDraft({ text: updated.raw, version: updated.version });
          setMode("read");
          setMessage({ text: t(doc.exists ? "saved" : "created"), ok: true });
          onSaved();
        }
      } else if (loadSequence.current !== sequence) {
        return;
      } else if (result.code === "edit_conflict") {
        setConflict(result.current ?? null);
        setMode("edit");
      } else {
        setMessage({ text: result.code === "vault_changed" ? t("vaultChanged") : result.error || t("saveFailed") });
      }
    } catch {
      if (loadSequence.current === sequence) setMessage({ text: t("saveFailedNoRuntime") });
    } finally {
      savePending.current = false;
      setBusy(false);
    }
  }

  if (!target) return null;
  if (loading) return <p role="status" className="p-6 text-sm text-muted">{t("loading")}</p>;
  if (!doc || !doc.ok || (reference && !doc.exists)) return (
    <div className="rounded-xl border border-line bg-card p-5 text-sm">
      <p role="alert" className="text-txt">{doc?.code === "vault_changed" ? t("vaultChanged")
        : doc?.ok && reference ? t("missingSource") : message?.text || doc?.error || t("cannotLoad")}</p>
      {targetPath && <p className="mt-2 break-all text-muted">{targetPath}</p>}
      {reference && <button type="button" className="mt-3 text-violet underline" onClick={() => onFind(targetTitle || targetPath?.split("/").pop()?.replace(/\.(md|markdown)$/i, "") || "")}>
        {t("findSource")}
      </button>}
      <button type="button" className="ml-3 text-muted underline" onClick={onClose}>{backLabel}</button>
    </div>
  );

  const title = doc.title || targetTitle || path;
  const reading = mode === "read";
  const control = "inline-flex min-h-8 items-center gap-1 rounded-lg border border-line px-2.5 text-xs text-muted hover:text-txt disabled:opacity-50";
  return (
    <div className="flex h-full min-h-80 flex-col overflow-hidden rounded-xl border border-line bg-card">
      <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-2.5">
        <span className="min-w-0 flex-1 break-words text-sm font-semibold text-txt" title={doc.path || path}>{title}</span>
        {onShowGraph && reading && <button type="button" className={control} onClick={onShowGraph}>
          <Network aria-hidden className="h-3.5 w-3.5" />{t("showGraph")}
        </button>}
        <button type="button" disabled={busy} className={control} onClick={() => setMode(mode === "edit" ? "preview" : "edit")}>
          {mode === "edit" ? <Eye aria-hidden className="h-3.5 w-3.5" /> : <Pencil aria-hidden className="h-3.5 w-3.5" />}
          {t(mode === "edit" ? "preview" : reading && dirty ? "resumeDraft" : "edit")}
        </button>
        <button type="button" disabled={busy} onClick={onClose} className={control}>
          <ArrowLeft aria-hidden className="h-4 w-4" />{backLabel}
        </button>
      </div>
      {(target.draft || doc.source_session || doc.source_url) && (
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-2 text-xs text-muted">
          <span>{t(doc.compiled_page ? "compiledDraft" : doc.source_url ? "webArchive" : "rawDraft")}</span>
          {doc.compiled_page && <button type="button" className="text-violet underline" onClick={() => onNavigate(doc.compiled_page!)}>{t("openCompiled")}</button>}
          {doc.source_session && <button type="button" className="text-violet underline" onClick={() => onOpenSession(doc.source_session!)}>{t("openSession")}</button>}
        </div>
      )}
      {dirty && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-2 text-xs">
          <span role="status">{t(durable ? "stashed" : "stashFailed")}</span>
          <button type="button" className="text-muted underline" disabled={busy} onClick={discardDraft}>{t("discardDraft")}</button>
        </div>
      )}
      {conflict !== undefined && mode !== "read" && (
        <div role="alert" className="space-y-2 border-b border-line bg-panel/70 px-4 py-3 text-xs text-txt">
          <p>{t(conflict ? "conflict" : "fileGone")}</p>
          {conflict && (
            <details onToggle={event => setCompare(event.currentTarget.open)}>
              <summary className="cursor-pointer text-violet">{t("showDisk")}</summary>
              {compare && <ConflictDiff path={doc.path} mine={draft.text} theirs={conflict.raw} className="mt-2 h-44" />}
              <pre className="sr-only">{conflict.raw}</pre>
              <button type="button" className={`${control} mt-2`} onClick={() => {
                changeDraft({ ...draft, version: conflict.version });
                setDoc(conflict);
                setConflict(undefined);
              }}>{t("useDiskBase")}</button>
            </details>
          )}
        </div>
      )}
      {mode === "edit" ? (
        <div className="flex min-h-0 flex-1 flex-col gap-2 p-4">
          {!doc.exists && <label className="grid gap-1 text-xs text-muted">{t("savePath")}
            <input className="field font-mono" value={path} disabled={busy} onChange={event => { setPath(event.target.value); changeDraft({ ...draft, path: event.target.value }); }} />
          </label>}
          <div><button type="button" disabled={busy} className={control} onClick={insertLink}>
            <Link2 aria-hidden className="h-3.5 w-3.5" />{t("insertLink")}
          </button></div>
          <textarea ref={textarea} aria-label={t("markdownEditor")} value={draft.text} disabled={busy}
            onChange={event => changeDraft({ ...draft, text: event.target.value })} spellCheck={false}
            className="min-h-32 flex-1 resize-none rounded-lg border border-line bg-base/40 p-3 font-mono text-xs leading-relaxed text-txt" />
        </div>
      ) : (
        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          {reading && !!doc.tags.length && <div className="mb-3 flex flex-wrap gap-1">
            {doc.tags.map(tag => <span key={tag} className="rounded border border-line2 px-1.5 py-0.5 text-xs text-muted">#{tag}</span>)}
          </div>}
          {reading && doc.exists && doc.vault_id && !target.draft && <CitingAnswers
            key={`${doc.vault_id}:${doc.path}`} vault={doc.vault_id} path={doc.path} onOpen={onOpenSession} />}
          <Markdown text={pageBody(reading ? doc.raw : draft.text, title)} onWikilink={reading && !busy ? onNavigate : undefined} />
        </div>
      )}
      {(!reading || message) && (
        <div className="flex items-center gap-2 border-t border-line px-4 py-2.5 text-xs">
          {!reading && <button type="button" onClick={() => void save()} disabled={busy || !path.trim() || conflict !== undefined}
            className="inline-flex min-h-8 items-center gap-1.5 rounded-lg bg-violet px-3 text-white disabled:opacity-50">
            <Save aria-hidden className="h-3.5 w-3.5" />{t(doc.exists ? "save" : "create")}
          </button>}
          {message && <span role={message.ok ? "status" : "alert"} className={message.ok ? "text-green" : "text-red"}>{message.text}</span>}
        </div>
      )}
    </div>
  );
}
