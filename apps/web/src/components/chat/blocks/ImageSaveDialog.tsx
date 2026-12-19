"use client";

import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { FolderOpen } from "lucide-react";
import { useTranslations } from "next-intl";
import {
  cancelImageSave, imageSaveError, imageSaveFolder, loadChatImage, revealSavedImage, writeChatImage,
  type ChatImageSource, type ImageSaveFolder, type ImageSaveMode,
} from "@/lib/desktopImageSave";
import { pushNotice } from "@/lib/notice";

type LoadedImage = Awaited<ReturnType<typeof loadChatImage>>;
const errorCodes = ["imageMissing", "readFailed", "directoryUnavailable", "invalidName", "writeFailed",
  "unsupportedImage", "imageTooLarge", "cannotReplace", "tooManyCopies", "revealFailed", "shellUpdateRequired"] as const;
const buttonClass = "min-h-9 rounded-md border border-line2 px-3 py-1.5 text-sm transition-colors hover:bg-card2 disabled:opacity-50";
const primaryClass = "min-h-9 rounded-md bg-violet px-3 py-1.5 text-sm font-medium text-white transition-colors hover:brightness-110 disabled:opacity-50";

export function ImageSaveDialog({ source, trigger, onClose }: {
  source: ChatImageSource;
  trigger: HTMLElement;
  onClose: () => void;
}) {
  const t = useTranslations("chat.imageSave");
  const titleId = useId();
  const nameId = useId();
  const descId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const nameInput = useRef<HTMLInputElement>(null);
  const copyButton = useRef<HTMLButtonElement>(null);
  const folderRef = useRef<ImageSaveFolder | null>(null);
  const mounted = useRef(false);
  const [folderLoading, setFolderLoading] = useState(true);
  const [folder, setFolder] = useState<ImageSaveFolder | null>(null);
  const [image, setImage] = useState<LoadedImage | null>(null);
  const [name, setName] = useState("");
  const [conflict, setConflict] = useState<string | null>(null);
  const [error, setError] = useState<ReturnType<typeof imageSaveError> | null>(null);
  const [choosing, setChoosing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [readAttempt, setReadAttempt] = useState(0);
  const busy = useRef(false);

  const pickTitle = t("pickTitle");
  const fallback = t("fallbackName");
  useEffect(() => {
    const el = dialog.current;
    el?.showModal();
    mounted.current = true;
    return () => {
      mounted.current = false;
      el?.close();
      if (folderRef.current) void cancelImageSave(folderRef.current.id).catch(() => {});
      folderRef.current = null;
      if (trigger.isConnected) trigger.focus();
    };
  }, [trigger]);

  useEffect(() => {
    let live = true;
    void imageSaveFolder(pickTitle).then(next => {
      if (!live) {
        if (next) void cancelImageSave(next.id).catch(() => {});
        return;
      }
      folderRef.current = next;
      setFolder(next);
    }).catch(err => { if (live) setError(imageSaveError(err)); })
      .finally(() => { if (live) setFolderLoading(false); });
    return () => { live = false; };
  }, [pickTitle]);

  useEffect(() => {
    const controller = new AbortController();
    void loadChatImage(source, controller.signal).then(loaded => {
      if (controller.signal.aborted) return;
      setImage(loaded);
      const now = new Date();
      const pad = (n: number) => String(n).padStart(2, "0");
      const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
      setName(loaded.stem || `${fallback}-${stamp}`);
    }).catch(err => { if (!controller.signal.aborted) setError(imageSaveError(err)); });
    return () => controller.abort();
  }, [source, readAttempt, fallback]);

  useEffect(() => {
    if (conflict) copyButton.current?.focus();
    else if (image) { nameInput.current?.focus(); nameInput.current?.select(); }
  }, [conflict, image]);

  async function chooseFolder() {
    if (busy.current) return;
    busy.current = true;
    setChoosing(true);
    try {
      const next = await imageSaveFolder(pickTitle, folderRef.current?.id ?? null);
      if (!next) return;
      if (!mounted.current) { void cancelImageSave(next.id).catch(() => {}); return; }
      folderRef.current = next;
      setFolder(next);
      if (image) setError(null);
    } catch (err) {
      if (mounted.current) setError(imageSaveError(err));
    } finally {
      busy.current = false;
      if (mounted.current) setChoosing(false);
    }
  }

  async function save(mode: ImageSaveMode) {
    if (!image || !folder || busy.current) return;
    const stem = (mode === "new" ? name : conflict ?? name).trim();
    if (!stem) { setError(imageSaveError({ code: "invalidName" })); return; }
    busy.current = true;
    setSaving(true);
    setError(null);
    try {
      const result = await writeChatImage(folder, image, stem, mode);
      folderRef.current = null;
      pushNotice("success", t("saved", { folder: result.folder, name: result.name }), {
        inbox: false, kind: "image-save",
        action: { label: t("reveal"), onClick: () => {
          void revealSavedImage(folder.id).catch(() => pushNotice("error", t("errors.revealFailed"), { inbox: false, kind: "image-save" }));
        } },
      });
      if (mounted.current) onClose();
    } catch (err) {
      if (!mounted.current) return;
      const info = imageSaveError(err);
      if (info.code === "fileExists") setConflict(stem);
      else { setConflict(null); setError(info); }
    } finally {
      busy.current = false;
      if (mounted.current) setSaving(false);
    }
  }

  const errorCode = errorCodes.find(code => code === error?.code) ?? "writeFailed";
  const errorMessage = error && t(`errors.${errorCode}`);
  return createPortal(
    <dialog
      ref={dialog}
      aria-labelledby={titleId}
      aria-describedby={conflict ? descId : undefined}
      onClick={e => e.stopPropagation()}
      onCancel={e => { e.preventDefault(); if (!busy.current) { if (conflict) setConflict(null); else onClose(); } }}
      onKeyDown={e => { if (["Escape", "ArrowLeft", "ArrowRight"].includes(e.key)) e.stopPropagation(); }}
      className="m-auto w-[492px] max-w-[calc(100%_-_24px)] max-h-[calc(100dvh_-_24px)] overflow-auto rounded-xl border border-line2 bg-card p-0 text-txt shadow-2xl backdrop:bg-black/60"
    >
      <h2 id={titleId} className="border-b border-line px-5 py-3.5 text-[1rem] font-semibold text-txt">{conflict ? t("conflictTitle") : t("title")}</h2>
      {conflict && folder && image ? (
        <>
          <p id={descId} className="break-all px-5 py-4 text-sm text-muted">{t("conflict", { name: `${conflict}.${image.extension}` })}</p>
          <div className="flex flex-wrap justify-end gap-2 border-t border-line px-5 py-3.5">
            <button type="button" className={buttonClass} disabled={saving} onClick={() => setConflict(null)}>{t("rename")}</button>
            <button type="button" className={`${buttonClass} text-red`} disabled={saving} onClick={() => void save("replace")}>{t("replace")}</button>
            <button type="button" ref={copyButton} className={primaryClass} disabled={saving} onClick={() => void save("copy")}>{saving ? t("saving") : t("copy")}</button>
          </div>
        </>
      ) : (
        <form onSubmit={e => { e.preventDefault(); void save("new"); }}>
          <div className="grid gap-3.5 px-5 py-4 text-sm">
            <div>
              <label htmlFor={nameId} className="mb-1 block font-medium">{t("name")}</label>
              <div className="flex overflow-hidden rounded-md border border-line2 bg-base focus-within:ring-2 focus-within:ring-violet">
                <input id={nameId} ref={nameInput} value={name} onChange={e => { setName(e.target.value); if (error?.code === "invalidName") setError(null); }} required maxLength={110} disabled={!image || choosing || saving} className="min-w-0 flex-1 bg-transparent px-2.5 py-2 outline-none" />
                {image && <span className="self-center border-l border-line2 px-2.5 text-muted">.{image.extension}</span>}
              </div>
            </div>
            <div>
              <div className="mb-1 font-medium">{t("location")}</div>
              <button type="button" className={`${buttonClass} flex w-full items-center gap-2 text-left`} disabled={folderLoading || choosing || saving || error?.code === "shellUpdateRequired"} onClick={() => void chooseFolder()} aria-label={t("pickTitle")}>
                <FolderOpen size={16} className="shrink-0" aria-hidden />
                <span className="min-w-0 flex-1 break-all">{folder?.path || t("pickTitle")}</span>
                {folder && <span className="shrink-0 text-muted">{t("change")}</span>}
              </button>
            </div>
            {!image && !error && <p role="status" className="text-muted">{t("reading")}</p>}
            {saving && <p role="status" className="text-muted">{t("saving")}</p>}
            {errorMessage && (
              <div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-md bg-red/10 px-2.5 py-2 text-red">
                <span className="break-words">{errorMessage}{error?.detail ? ` ${error.detail}` : ""}</span>
                {!image && <button type="button" className={buttonClass} onClick={() => { setError(null); setReadAttempt(n => n + 1); }}>{t("retry")}</button>}
              </div>
            )}
          </div>
          <div className="flex flex-wrap justify-end gap-2 border-t border-line px-5 py-3.5">
            <button type="button" className={buttonClass} disabled={saving || choosing} onClick={onClose}>{t("cancel")}</button>
            <button type="submit" className={primaryClass} disabled={!folder || !image || saving || choosing}>{t("save")}</button>
          </div>
        </form>
      )}
    </dialog>, document.body,
  );
}
