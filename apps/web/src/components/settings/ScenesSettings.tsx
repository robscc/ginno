"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { listExternalScenes, listSceneGallery, uninstallScene, type ExternalSceneInfo, type GalleryView } from "@/lib/api/scenes";
import {
  formatFetchedAt, formatInstalledAt, galleryErrorKey, SCENES_DIR, SCENE_REMOVED_EVENT, sceneSource,
  type GalleryErrorKey,
} from "@/lib/sceneGallery";
import { BUILTIN_SCENES, DEFAULT_SCENE_ID, readSceneId, rememberScene, sceneLabel } from "@/components/chat/race/scenes/registry";
import { cancelInstall, installScene, useSceneInstallations } from "@/components/chat/race/gallery/installationStore";
import { SceneGalleryPanel } from "@/components/chat/race/gallery/SceneGalleryPanel";
import styles from "./ScenesSettings.module.css";

type Row = {
  id: string; name: string; version: string | null; renderer: "canvas2d" | "webgl"; builtin: boolean;
  managed?: "gallery"; installedAt?: string;
};

type Reason = (key: GalleryErrorKey, code: string) => string;

const SOURCE_KEYS = { builtin: "sourceBuiltin", gallery: "sourceGallery", manual: "sourceManual" } as const;

/**
 * Settings → General → Scenes: what is installed, where it came from, update / uninstall, and the
 * gallery source with its last check (docs/design/scene-gallery.md). Uninstalling the scene the
 * race dialog is showing falls back to the built-in and clears the remembered choice.
 */
export function ScenesSettings() {
  const t = useTranslations("settings.general.scenes");
  const tRace = useTranslations("chat.race");
  const locale = useLocale();
  const [scenes, setScenes] = useState<ExternalSceneInfo[] | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [gallery, setGallery] = useState<GalleryView | "unavailable" | null>(null);
  const [message, setMessage] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [pending, setPending] = useState<Row | null>(null);
  const [galleryOpen, setGalleryOpen] = useState(false);
  const attempts = useSceneInstallations();
  const confirm = useRef<HTMLDialogElement>(null);
  const reason = useReasonText();

  const load = useCallback(async () => {
    try {
      setScenes(await listExternalScenes());
      setLoadFailed(false);
    } catch {
      setLoadFailed(true);
    }
  }, []);
  const loadGallery = useCallback(async () => {
    try {
      setGallery(await listSceneGallery());
    } catch {
      setGallery("unavailable");
    }
  }, []);
  useEffect(() => { void load(); void loadGallery(); }, [load, loadGallery]);

  const rows: Row[] = [
    ...BUILTIN_SCENES.map(scene => ({ id: scene.id, name: sceneLabel(scene, tRace), version: null, renderer: "webgl" as const, builtin: true })),
    ...(scenes ?? []).map(scene => ({ ...scene, version: scene.version, builtin: false })),
  ];
  const updates = new Map(gallery && gallery !== "unavailable" ? gallery.items.filter(item => item.state === "update").map(item => [item.id, item]) : []);
  const checked = gallery && gallery !== "unavailable" ? formatFetchedAt(gallery.fetchedAt, locale) : null;

  useEffect(() => {
    if (!pending) return;
    const el = confirm.current;
    if (!el) return;
    el.showModal();
    return () => { el.close(); };
  }, [pending]);

  async function runUpdate(id: string) {
    const result = await installScene(id);
    if (result?.job?.state === "succeeded") await Promise.all([load(), loadGallery()]);
  }

  async function uninstall(row: Row) {
    setPending(null);
    try {
      await uninstallScene(row.id);
    } catch (error) {
      const code = (error as { code?: string }).code ?? "UNKNOWN";
      setProblem(t("uninstallFailed", { reason: reason(galleryErrorKey({ code, message: "" }), code) }));
      return;
    }
    const inUse = readSceneId() === row.id;
    if (inUse) {
      rememberScene(DEFAULT_SCENE_ID);
      window.dispatchEvent(new CustomEvent(SCENE_REMOVED_EVENT, { detail: { id: row.id } }));
    }
    setProblem(null);
    setMessage(t(inUse ? "uninstalledFallback" : "uninstalled", { name: row.name }));
    await Promise.all([load(), loadGallery()]);
  }

  return (
    <div data-testid="settings-scenes">
      {scenes === null && !loadFailed && <p className={styles.state} role="status">{t("loading")}</p>}
      {loadFailed && <p className={styles.state} role="alert">{t("loadFailed")}</p>}
      {scenes && (
        <div className={styles.tableWrap}>
          <table className={styles.table}>
            <thead>
              <tr><th>{t("name")}</th><th>{t("version")}</th><th>{t("source")}</th><th>{t("installedAt")}</th><th>{t("actions")}</th></tr>
            </thead>
            <tbody>
              {rows.map(row => {
                const attempt = attempts[row.id];
                const running = attempt?.pending || attempt?.job?.state === "running";
                const update = updates.get(row.id);
                const source = sceneSource(row, DEFAULT_SCENE_ID);
                return (
                  <tr key={row.id} data-testid="settings-scene-row" data-scene={row.id} data-source={source}>
                    <td><span className={styles.name}>{row.name}<span className={styles.renderer}>{tRace(`gallery.rendererLong.${row.renderer}`)}</span></span></td>
                    <td>{row.version ?? t("never")}{update && update.version !== row.version ? ` → ${update.version}` : ""}</td>
                    <td>{t(SOURCE_KEYS[source])}</td>
                    <td>{row.installedAt ? formatInstalledAt(row.installedAt, locale) ?? row.installedAt : t("never")}</td>
                    <td>
                      <span className={styles.actions}>
                        {running ? <>
                          <span role="status">{tRace("gallery.action.busy")}</span>
                          <button type="button" className={styles.button} onClick={() => void cancelInstall(row.id)}>{tRace("gallery.action.cancel")}</button>
                        </> : row.builtin ? <span className={styles.faint}>{t("never")}</span> : (
                          <>
                            {update && <button type="button" className={styles.button} data-testid="settings-scene-update" onClick={() => void runUpdate(row.id)}>{t("update")}</button>}
                            <button type="button" className={styles.button} data-variant="danger" data-testid="settings-scene-uninstall" onClick={() => setPending(row)}>{t("uninstall")}</button>
                          </>
                        )}
                      </span>
                      {attempt?.problem && <p className={styles.problem} role="alert">{reason(galleryErrorKey(attempt.problem), attempt.problem.code)}</p>}
                      {attempt?.job?.state === "failed" && attempt.job.error && (
                        <p className={styles.problem} role="alert">{reason(galleryErrorKey(attempt.job.error), attempt.job.error.code)}</p>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className={styles.source} data-testid="settings-scene-source">
        {gallery && gallery !== "unavailable" && gallery.source && (
          <span>{t("gallerySource")}<a href={gallery.source} target="_blank" rel="noopener noreferrer">{gallery.source}</a></span>
        )}
        <span>{gallery === "unavailable" ? t("galleryUnavailable") : gallery ? (checked ? t("lastChecked", { time: checked }) : t("neverChecked")) : ""}</span>
      </p>
      <div className={styles.toolbar}>
        <button type="button" className={styles.button} data-variant="primary" data-testid="settings-scene-browse" onClick={() => setGalleryOpen(true)}>{t("browse")}</button>
      </div>
      <p className={styles.path}><strong>{t("dirLabel")}</strong> <code>{SCENES_DIR}</code> <span>{t("dirHint")}</span></p>
      {message && <p className={styles.message} role="status">{message}</p>}
      {problem && <p className={styles.problem} role="alert">{problem}</p>}

      <dialog ref={confirm} className={styles.confirm} aria-labelledby="scenes-confirm-title" data-testid="settings-scene-confirm"
        onCancel={event => { event.preventDefault(); setPending(null); }}>
        {pending && (
          <form method="dialog" onSubmit={event => { event.preventDefault(); void uninstall(pending); }}>
            <h3 id="scenes-confirm-title">{t("uninstallTitle", { name: pending.name })}</h3>
            <p>{t(readSceneId() === pending.id ? "uninstallInUse" : "uninstallBody")}</p>
            <div className={styles.confirmRow}>
              <button type="button" className={styles.button} onClick={() => setPending(null)}>{t("cancel")}</button>
              <button type="submit" className={styles.button} data-variant="danger">{t("confirm")}</button>
            </div>
          </form>
        )}
      </dialog>
      {galleryOpen && (
        <SceneGalleryPanel onClose={() => setGalleryOpen(false)} onChanged={() => { void load(); void loadGallery(); }} />
      )}
    </div>
  );
}

function useReasonText(): Reason {
  const t = useTranslations("chat.race.gallery");
  return useCallback((key, code) => (key === "unknown" ? t("errors.unknown", { code }) : t(`errors.${key}`)), [t]);
}
