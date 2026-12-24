"use client";

import { useCallback, useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { useTranslations } from "next-intl";
import { ExternalLink, Image as ImageIcon, RefreshCw, X } from "lucide-react";
import { openLinkExternal } from "@/lib/api/knowledge";
import { listSceneGallery, scenePreviewUrl, type GalleryItem, type GalleryProblem, type GalleryView } from "@/lib/api/scenes";
import {
  formatBytes, galleryErrorKey, primaryAction, stageView, takeoverOffered,
  type GalleryErrorKey, type InstallAttempt,
} from "@/lib/sceneGallery";
import { cancelInstall, installScene, useSceneInstallations } from "./installationStore";
import styles from "./gallery.module.css";

const PROTOCOL_SUPPORTED = 1;
/** How often the dialog re-reads while the runtime clones the source in the background. */
const REFRESH_POLL_MS = 1200;

export function SceneGalleryPanel({ container, onClose, onUse, onChanged, initialSelection }: {
  /** Where to mount: the race <dialog> (a modal dialog makes everything outside it inert) or <body>. */
  container?: HTMLElement | null;
  onClose: () => void;
  /** "使用此场景": switch the race to the scene. Absent where there is nothing to switch (settings). */
  onUse?: (id: string) => void;
  /** A job just finished: the caller reloads whatever scene lists it shows. */
  onChanged?: () => void;
  initialSelection?: string;
}) {
  const t = useTranslations("chat.race.gallery");
  const titleId = useId();
  const modal = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const [view, setView] = useState<GalleryView | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadProblem, setLoadProblem] = useState<GalleryProblem | null>(null);
  const [selectedId, select] = useState<string | undefined>(initialSelection);
  const [announcement, setAnnouncement] = useState("");
  const attempts = useSceneInstallations();

  const load = useCallback(async (refresh = false) => {
    setLoading(true);
    try {
      const next = await listSceneGallery({ refresh });
      setView(next);
      setLoadProblem(null);
    } catch (error) {
      // The endpoint refused (older runtime, bad source): keep showing what we had, if anything.
      setLoadProblem({ code: (error as { code?: string }).code ?? "UNREACHABLE", message: error instanceof Error ? error.message : "" });
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  // Stale-while-revalidate: the runtime answers at once from the clone on disk and
  // keeps cloning in the background (``refreshing: true``). Poll until it settles so
  // the list updates in place instead of the dialog sitting on a spinner for the
  // whole minute-long git clone.
  const refreshing = view?.refreshing === true;
  useEffect(() => {
    if (!refreshing) return;
    let stopped = false;
    let timer: number | undefined;
    const tick = async () => {
      try {
        const next = await listSceneGallery();
        if (stopped) return;
        setView(next);
        setLoadProblem(null);
        if (next.refreshing) timer = window.setTimeout(() => void tick(), REFRESH_POLL_MS);
      } catch {
        // Keep showing what we have; the next open picks the clone up again.
      }
    };
    timer = window.setTimeout(() => void tick(), REFRESH_POLL_MS);
    return () => {
      stopped = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [refreshing]);

  // Focus the close button on open; hand focus back to the trigger on close.
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const el = modal.current!;
    el.showModal();
    closeRef.current?.focus();
    return () => {
      el.close();
      if (previous?.isConnected) previous.focus({ preventScroll: true });
    };
  }, []);

  const items = view?.items ?? [];
  const selected = items.find(item => item.id === selectedId)
    // Default to what wants attention: an update, else the first scene that can be installed.
    ?? items.find(item => item.state === "update") ?? items.find(item => item.state === "installable") ?? items[0];

  // Announce job transitions for screen readers (the visible step label has role="status" too).
  const reasons = useReasonText();
  const runningSignature = items.map(item => `${item.id}:${attempts[item.id]?.job?.state ?? ""}`).join("|");
  useEffect(() => {
    for (const item of items) {
      const job = attempts[item.id]?.job;
      if (!job) continue;
      const stages = job.stages;
      const stage = stages.activate === "failed" ? "activate" : stages.validate === "failed" ? "validate" : "fetch";
      if (job.state === "succeeded") setAnnouncement(t("progress.installed", { name: item.name }));
      else if (job.state === "failed") setAnnouncement(t("progress.failed", { stage: t(`stage.${stage}`), reason: reasons(galleryErrorKey(job.error), job.error?.code ?? "") }));
      else if (job.state === "cancelled") setAnnouncement(t("progress.cancelled"));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runningSignature]);

  async function start(item: GalleryItem, takeover = false) {
    const result = await installScene(item.id, { takeover });
    if (result?.job?.state === "succeeded") {
      await load();
      onChanged?.();
    }
  }

  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      // The race dialog behind would otherwise close as well.
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key !== "Tab") return;
    const focusable = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'));
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
  }

  const body = (
    <dialog ref={modal} aria-labelledby={titleId} data-testid="scene-gallery"
      className={container ? styles.panel : `${styles.panel} ${styles.inBody}`} onKeyDown={onKeyDown}
      onCancel={event => { event.preventDefault(); event.stopPropagation(); onClose(); }}
      onClick={event => {
        if (event.target !== event.currentTarget) return;
        const { left, right, top, bottom } = event.currentTarget.getBoundingClientRect();
        if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) onClose();
      }}>
      <header className={styles.header}>
        <div className={styles.headerText}>
          <h3 id={titleId}>{t("title")}</h3>
          {view?.label && <p>{t("sourceLine", { label: view.label })}</p>}
        </div>
        <button type="button" className={styles.button} onClick={() => void load(true)} disabled={loading || refreshing}>
          <RefreshCw size={13} aria-hidden="true" />{t(loading || refreshing ? "refreshing" : "refresh")}
        </button>
        <button ref={closeRef} type="button" className={styles.iconButton} aria-label={t("close")} onClick={onClose}><X size={18} /></button>
      </header>
      {view?.stale && <p className={styles.notice} role="status">{t("stale")}</p>}
      {view?.refreshing && <p className={styles.notice} role="status">{t("updating")}</p>}
      {view?.skipped.length ? <p className={styles.notice} role="status">{t("skipped", { count: view.skipped.length })}</p> : null}
      {loadProblem && !items.length && <p className={styles.notice} role="alert">{t("loadFailed", { reason: reasons(galleryErrorKey(loadProblem), loadProblem.code) })}</p>}
      {view?.error && !items.length && !loadProblem && <p className={styles.notice} role="alert">{reasons(galleryErrorKey(view.error), view.error.code)}</p>}
      <div className={styles.body}>
        <ul className={styles.list} aria-label={t("listLabel")}>
          {loading && !items.length && <li className={styles.state} role="status">{t("loading")}</li>}
          {!loading && !items.length && !loadProblem && !view?.error && <li className={styles.state}>{t("empty")}</li>}
          {items.map(item => (
            <GalleryCard key={item.id} item={item} selected={item.id === selected?.id} onSelect={() => select(item.id)}
              attempt={attempts[item.id]} onStart={start} reasonText={reasons} />
          ))}
        </ul>
        {selected && (
          <GalleryDetail item={selected} view={view} attempt={attempts[selected.id]} onStart={start} onUse={onUse} reasonText={reasons} />
        )}
      </div>
      <div className={styles.srOnly} role="status" aria-live="polite">{announcement}</div>
    </dialog>
  );
  return createPortal(body, container ?? document.body);
}

type ReasonText = (key: GalleryErrorKey, code: string) => string;

/** Message lookup for error keys; `unknown` carries the raw code so nothing is swallowed. */
function useReasonText(): ReasonText {
  const t = useTranslations("chat.race.gallery");
  return useCallback((key, code) => (key === "unknown" ? t("errors.unknown", { code }) : t(`errors.${key}`)), [t]);
}

function GalleryCard({ item, selected, onSelect, attempt, onStart, reasonText }: {
  item: GalleryItem; selected: boolean; onSelect: () => void; attempt: InstallAttempt | undefined;
  onStart: (item: GalleryItem, takeover?: boolean) => Promise<void>; reasonText: ReasonText;
}) {
  const t = useTranslations("chat.race.gallery");
  const action = primaryAction(item, attempt);
  const problem = attempt?.problem ?? attempt?.job?.error ?? null;
  return (
    <li>
      <div className={styles.card} data-selected={selected ? "true" : undefined} data-testid="scene-gallery-card" data-state={item.state}>
        <button type="button" className={styles.pick} onClick={onSelect} aria-pressed={selected} aria-label={t("selectItem", { name: item.name })}>
          <span className={styles.thumb} aria-hidden="true">
            <ImageIcon size={24} />
            {item.preview && <img src={scenePreviewUrl(item.id)} alt="" loading="lazy" onError={event => { event.currentTarget.hidden = true; }} />}
          </span>
          <span className={styles.copy}>
            <span className={styles.title}>
              {item.name}
              <span className={styles.chip}>{t(`renderer.${item.renderer}`)}</span>
              {item.state === "incompatible" && <span className={styles.chip} data-tone="err">{t("status.incompatible")}</span>}
              {item.state === "conflict" && <span className={styles.chip} data-tone="err">{t("status.conflict")}</span>}
              {item.state === "update" && <span className={styles.chip} data-tone="warn">{t("status.update")}</span>}
              {item.state === "installed" && <span className={styles.chip} data-tone={item.managed === "manual" ? undefined : "ok"}>{t(item.managed === "manual" ? "status.manual" : "status.installed")}</span>}
            </span>
            {item.description && <span className={styles.desc}>{item.description}</span>}
            <span className={styles.meta}>
              <span>{t("version", { version: item.installed && item.installedVersion ? item.installedVersion : item.version })}</span>
              {item.state === "update" && <span className={styles.badgeUpdate}>{t("latestVersion", { version: item.version })}</span>}
              <span>{formatBytes(item.bytes) ?? t("unknownSize")}</span>
              {item.author && <span>{item.author}</span>}
            </span>
          </span>
        </button>
        {(attempt?.job || problem) && (
          <div className={styles.footer}>
            {attempt?.job ? <JobLine job={attempt.job} name={item.name} reasonText={reasonText} />
              : problem ? <p className={styles.problem} role="alert">{reasonText(galleryErrorKey(problem), problem.code)}</p> : null}
            {attempt?.job?.state === "running" && <CancelButton id={item.id} />}
          </div>
        )}
        <div className={styles.footer}>
          <span />
          <span className={styles.actions}>
            {item.state === "update" && action !== "busy" && (
              <button type="button" className={styles.button} onClick={() => void onStart(item)}>{t("action.update", { version: item.version })}</button>
            )}
            <ActionButton item={item} action={action} onStart={onStart} />
          </span>
        </div>
      </div>
    </li>
  );
}

function ActionButton({ item, action, onStart }: { item: GalleryItem; action: ReturnType<typeof primaryAction>; onStart: (item: GalleryItem, takeover?: boolean) => Promise<void> }) {
  const t = useTranslations("chat.race.gallery");
  if (action === "busy") return <button type="button" className={styles.button} disabled>{t("action.busy")}</button>;
  if (action === "incompatible") return <button type="button" className={styles.button} disabled title={t("detail.needsNewer", { required: item.minHostApi })}>{t("action.incompatible")}</button>;
  const label = action === "retry" ? t("action.retry") : action === "update" ? t("action.update", { version: item.version }) : t(`action.${action}`);
  return (
    <button type="button" className={styles.button} data-variant="primary" data-testid="scene-gallery-primary" onClick={() => void onStart(item)}>{label}</button>
  );
}

function CancelButton({ id }: { id: string }) {
  const t = useTranslations("chat.race.gallery");
  return <button type="button" className={styles.button} onClick={() => void cancelInstall(id)}>{t("action.cancel")}</button>;
}

function JobLine({ job, name, reasonText }: { job: InstallAttempt["job"] & object; name: string; reasonText: ReasonText }) {
  const t = useTranslations("chat.race.gallery");
  const stages = stageView(job);
  const failed = stages.find(stage => stage.state === "failed");
  const running = stages.find(stage => stage.state === "running");
  return (
    <>
      <div className={styles.steps} aria-hidden="true" data-testid="scene-gallery-steps">
        {stages.map(stage => <i key={stage.stage} data-state={stage.state} />)}
      </div>
      <p className={styles.stepsLabel} data-tone={failed ? "err" : undefined} role="status">
        {job.state === "failed" || job.state === "cancelled"
          ? job.error?.code === "CANCELLED" || job.state === "cancelled" ? t("progress.cancelled")
            : t("progress.failed", { stage: t(`stage.${(failed ?? running)?.stage ?? "fetch"}`), reason: reasonText(galleryErrorKey(job.error), job.error?.code ?? "") })
          : job.state === "succeeded"
            ? t(job.kind === "update" ? "progress.updated" : "progress.installed", { name })
            : t("progress.running", { stage: t(`stage.${(running ?? stages[0]).stage}`) })}
      </p>
    </>
  );
}

function GalleryDetail({ item, view, attempt, onStart, onUse, reasonText }: {
  item: GalleryItem; view: GalleryView | null; attempt: InstallAttempt | undefined;
  onStart: (item: GalleryItem, takeover?: boolean) => Promise<void>; onUse?: (id: string) => void; reasonText: ReasonText;
}) {
  const t = useTranslations("chat.race.gallery");
  const action = primaryAction(item, attempt);
  const problem = attempt?.problem ?? null;
  const takeover = takeoverOffered(item, problem);
  const local = !item.installed
    ? item.state === "incompatible" ? t("detail.state.incompatible") : t("detail.state.notInstalled")
    : item.managed === "manual" ? t("detail.state.manual")
      : item.state === "update" ? t("detail.state.updateAvailable", { version: item.installedVersion ?? "" }) : t("status.installed");
  return (
    <aside className={styles.detail} aria-label={t("detail.title")} data-testid="scene-gallery-detail">
      <h4>{item.name}</h4>
      {item.description && <p>{item.description}</p>}
      <dl className={styles.facts}>
        <dt>{t("detail.version")}</dt>
        <dd>{item.state === "update" ? `${item.installedVersion} → ${item.version}` : item.version}</dd>
        <dt>{t("detail.renderer")}</dt>
        <dd>{t(`rendererLong.${item.renderer}`)}</dd>
        <dt>{t("detail.size")}</dt>
        <dd>{formatBytes(item.bytes) ?? t("unknownSize")}</dd>
        <dt>{t("detail.author")}</dt>
        <dd>{[item.author || "—", item.license || null].filter(Boolean).join(" · ")}</dd>
        <dt>{t("detail.protocol")}</dt>
        <dd>{item.minHostApi > PROTOCOL_SUPPORTED ? t("detail.protocolUnsupported", { required: item.minHostApi, supported: PROTOCOL_SUPPORTED }) : String(item.minHostApi)}</dd>
        <dt>{t("detail.localState")}</dt>
        <dd>{local}</dd>
      </dl>
      <div className={styles.detailActions}>
        {action === "use" && onUse
          ? <>
            <button type="button" className={styles.button} data-variant="primary" data-testid="scene-gallery-use" onClick={() => onUse(item.id)}>{t("action.use")}</button>
            {item.state === "update" && <button type="button" className={styles.button} onClick={() => void onStart(item)}>{t("action.update", { version: item.version })}</button>}
          </>
          : <ActionButton item={item} action={action} onStart={onStart} />}
        {action === "busy" && <CancelButton id={item.id} />}
        {takeover && (
          <>
            <button type="button" className={styles.button} data-variant="primary" data-testid="scene-gallery-takeover" onClick={() => void onStart(item, true)}>{t("detail.takeover")}</button>
          </>
        )}
        {view?.source && /^https?:\/\//.test(view.source) && (
          <a className={styles.button} href={view.source} target="_blank" rel="noopener noreferrer" onClick={event => { event.preventDefault(); openLinkExternal(view.source); }}>
            {t("detail.sourceLink")}<ExternalLink size={12} aria-hidden="true" />
          </a>
        )}
      </div>
      {item.state === "incompatible" && <p className={styles.hint}>{t("detail.needsNewer", { required: item.minHostApi })}</p>}
      {item.state === "conflict" && <p className={styles.hint}>{t("errors.conflict")}</p>}
      {problem && <p className={styles.problem} role="alert">{reasonText(galleryErrorKey(problem), problem.code)}</p>}
      {attempt?.job && <div className={styles.detailJob}><JobLine job={attempt.job} name={item.name} reasonText={reasonText} /></div>}
      <div className={styles.trust}><b>{t("detail.trustTitle")}</b>{t("detail.trustBody")}</div>
    </aside>
  );
}