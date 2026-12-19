"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { useLocale, useTranslations } from "next-intl";
import { ArrowUpRight, ChevronLeft, ChevronRight, Pause, Play, X } from "lucide-react";
import { SESSION_ACTIVITY_CHANGED } from "@/lib/sessionActivity";
import { getExternalSceneCode, listExternalScenes, type ExternalSceneInfo } from "@/lib/api/scenes";
import { SCENE_REMOVED_EVENT } from "@/lib/sceneGallery";
import type { SessionMeta } from "@/lib/types";
import { resizeFlatCanvas } from "./raceFlat";
import {
  BUILTIN_SCENES as builtinScenes, DEFAULT_SCENE_ID, pageFor, readSceneId, rememberScene, resolveScene, sceneLabel,
  type RaceSceneDef,
} from "./scenes/registry";
import { ExternalStage } from "./scenes/external/ExternalStage";
import { externalSceneDef } from "./scenes/types";
import { SceneGalleryPanel } from "./gallery/SceneGalleryPanel";
import {
  allocateRaceNumbers, localRaceDay, numberRaceRiders, projectRace, raceStates,
  type RaceActivity, type RaceNumbers, type RaceRider, type RaceState,
} from "./raceRoster";
import styles from "./session-race.module.css";

const BIBS_KEY = "ginno-today-race-bibs";
const MOTION_QUERY = "(prefers-reduced-motion: reduce)";
type OpenSession = (session: SessionMeta, signal: AbortSignal) => Promise<void> | void;

function useRaceDay() {
  const [day, setDay] = useState(() => localRaceDay(new Date()));
  useEffect(() => {
    let timer = 0;
    const sync = () => {
      const day = localRaceDay(new Date());
      setDay(previous => previous.key === day.key && previous.start === day.start ? previous : day);
      window.clearTimeout(timer);
      timer = window.setTimeout(sync, day.end * 1000 - Date.now() + 100);
    };
    sync();
    window.addEventListener("focus", sync);
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("focus", sync);
      document.removeEventListener("visibilitychange", sync);
    };
  }, []);
  return day;
}

function readNumbers(): RaceNumbers {
  try {
    const value: RaceNumbers = JSON.parse(localStorage.getItem(BIBS_KEY) ?? "null");
    if (typeof value?.day === "string" && Array.isArray(value.ids) && value.ids.every(id => typeof id === "string")) {
      return { day: value.day, ids: [...new Set(value.ids)] };
    }
  } catch { /* storage unavailable */ }
  return { day: "", ids: [] };
}

function useRefreshRaceSessions(reloadSessions: () => Promise<void>) {
  useEffect(() => {
    let alive = true;
    let pending = false;
    let queued = false;
    function refresh() {
      if (!alive || document.visibilityState === "hidden") return;
      if (pending) { queued = true; return; }
      pending = true;
      void reloadSessions().finally(() => {
        pending = false;
        if (!queued) return;
        queued = false;
        refresh();
      });
    }
    refresh();
    const timer = window.setInterval(refresh, 5000);
    window.addEventListener(SESSION_ACTIVITY_CHANGED, refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      alive = false;
      window.clearInterval(timer);
      window.removeEventListener(SESSION_ACTIVITY_CHANGED, refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [reloadSessions]);
}

// Keep the sandbox outside the cover button. Only a validated still frame survives
// the preview, so an idle homepage holds no plugin worker or WebGL context.
function WebGLCover({ scene, riders, code, expanded }: {
  scene: RaceSceneDef; riders: readonly RaceRider[]; code?: string; expanded: boolean;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [state, setState] = useState<"loading" | "ready" | "failed">("loading");
  const capture = useCallback((source: HTMLCanvasElement) => {
    const target = canvas.current;
    const context = target?.getContext("2d");
    if (!target || !context) return setState("failed");
    target.width = source.width;
    target.height = source.height;
    context.drawImage(source, 0, 0);
    setState("ready");
  }, []);
  if (state === "failed") return <SceneThumbnail scene={scene} riders={riders} />;
  return <>
    <canvas className={`${styles.thumbnail} ${styles.preview}`} ref={canvas} aria-hidden="true" data-preview={state} />
    {!expanded && code && state === "loading" && createPortal(
      <ExternalStage sceneId={scene.id} renderer="webgl" code={code} riders={riders} selected={undefined}
        animate={false} onSelect={() => {}} onFailure={() => setState("failed")} onSnapshot={capture} />,
      document.body,
    )}
  </>;
}

function SceneThumbnail({ scene, riders }: { scene: RaceSceneDef; riders: readonly RaceRider[] }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const el = canvas.current;
    const drawThumbnail = scene.drawThumbnail;
    if (!el || !drawThumbnail) return;
    const context = el.getContext("2d");
    if (!context) return;
    const entries = riders.slice(0, scene.maxActors).map(({ session, state }) => ({ id: session.id, state }));
    const draw = () => {
      const width = el.clientWidth;
      const height = el.clientHeight;
      if (!width || !height) return;
      resizeFlatCanvas(el, width, height);
      drawThumbnail(context, width, height, entries);
    };
    const observer = new ResizeObserver(draw);
    observer.observe(el);
    draw();
    return () => observer.disconnect();
  }, [scene, riders]);
  if (scene.Thumbnail) return <scene.Thumbnail riders={riders.slice(0, scene.maxActors)} />;
  return <canvas ref={canvas} className={styles.thumbnail} aria-hidden="true" />;
}

export function SessionRace({ sessions, activity, reloadSessions, onOpen }: {
  sessions: readonly SessionMeta[];
  activity: RaceActivity;
  reloadSessions: () => Promise<void>;
  onOpen: OpenSession;
}) {
  const t = useTranslations("chat.race");
  const locale = useLocale();
  const day = useRaceDay();
  const [remembered, setRemembered] = useState(readNumbers);
  const [expanded, setExpanded] = useState(false);
  const [sceneId, setSceneId] = useState(readSceneId);
  // External scenes: the list comes from the runtime, each scene's code is fetched when it is chosen.
  const [external, setExternal] = useState<ExternalSceneInfo[]>([]);
  const [codes, setCodes] = useState<Readonly<Record<string, string>>>({});
  const [sceneNotice, setSceneNotice] = useState(false);
  const externalScenes = useMemo(() => external.map(info => externalSceneDef(info, codes[info.id])), [external, codes]);
  // A remembered external id resolves to the default until its list has loaded.
  const scene = resolveScene(sceneId, externalScenes);
  const scenes = useMemo(() => [...builtinScenes, ...externalScenes], [externalScenes]);
  const changeScene = useCallback((id: string) => { setSceneNotice(false); setSceneId(id); rememberScene(id); }, []);
  const sceneFailed = useCallback(() => { changeScene(DEFAULT_SCENE_ID); setSceneNotice(true); }, [changeScene]);
  // Re-read on every open (and after the gallery installed or removed something); a failure keeps the built-ins.
  const [sceneListVersion, reloadSceneList] = useState(0);
  useEffect(() => {
    let live = true;
    listExternalScenes().then(list => { if (live) setExternal(list); }, () => { /* runtime without the endpoint */ });
    return () => { live = false; };
  }, [expanded, sceneListVersion]);
  // Settings may uninstall the scene this dialog is showing: go back to the built-in.
  useEffect(() => {
    const removed = (event: Event) => {
      const id = (event as CustomEvent<{ id?: unknown }>).detail?.id;
      if (typeof id === "string" && id === sceneId) changeScene(DEFAULT_SCENE_ID);
    };
    window.addEventListener(SCENE_REMOVED_EVENT, removed);
    return () => window.removeEventListener(SCENE_REMOVED_EVENT, removed);
  }, [sceneId, changeScene]);
  useEffect(() => {
    const info = external.find(entry => entry.id === sceneId);
    if (!info || (!expanded && info.renderer !== "webgl") || codes[info.id] !== undefined) return;
    let live = true;
    getExternalSceneCode(info.id).then(
      code => { if (live) setCodes(current => ({ ...current, [info.id]: code })); },
      () => { if (live) setCodes(current => ({ ...current, [info.id]: "" })); },
    );
    return () => { live = false; };
  }, [expanded, external, sceneId, codes]);
  const trigger = useRef<HTMLButtonElement>(null);
  const { runningIds, waitingMap, compactingIds, blockedGoalIds, activityStatus } = activity;
  const rows = useMemo(() => projectRace(sessions, { runningIds, compactingIds, blockedGoalIds, waitingMap, activityStatus }, day),
    [sessions, runningIds, compactingIds, blockedGoalIds, waitingMap, activityStatus, day]);
  const numbers = useMemo(() => allocateRaceNumbers(remembered, day.key, rows), [remembered, day.key, rows]);
  const riders = useMemo(() => numberRaceRiders(rows, numbers), [rows, numbers]);
  useRefreshRaceSessions(reloadSessions);
  useEffect(() => {
    if (numbers === remembered) return;
    setRemembered(numbers);
    try { localStorage.setItem(BIBS_KEY, JSON.stringify(numbers)); } catch { /* storage unavailable */ }
  }, [numbers, remembered]);

  const preview = scene.source === "external" && scene.renderer === "webgl";
  const visible = riders.slice(0, scene.maxActors);
  const counts: Partial<Record<RaceState, number>> = {};
  for (const rider of riders) counts[rider.state] = (counts[rider.state] ?? 0) + 1;
  const date = new Intl.DateTimeFormat(locale, { month: "short", day: "numeric" }).format(day.start * 1000);

  return (
    <>
      <button
        type="button" ref={trigger} className={styles.cover} data-scene={scene.id} aria-haspopup="dialog" aria-expanded={expanded}
        data-testid="session-race-cover" onClick={() => setExpanded(true)}
      >
        <span className={styles.coverCopy}>
          <span className={styles.coverDate}>{date}</span>
          <span className={styles.coverTitle}>{t("title")}</span>
          <span className={styles.coverStats}>
            <span data-testid="session-race-total">{t("total", { count: riders.length })}</span>
            {raceStates.map(state => counts[state] ? (
              <span key={state} className={styles.coverCount} style={{ "--rider-color": scene.colors[state] } as CSSProperties}>
                {t("statusCount", { count: counts[state], status: t(`state.${state}`) })}
              </span>
            ) : null)}
          </span>
          {activityStatus === "stale" && <span className={styles.stale}>{t("stale")}</span>}
        </span>
        {preview && codes[scene.id] !== "" ? (
          <WebGLCover expanded={expanded} scene={scene} code={codes[scene.id]} riders={visible}
            key={JSON.stringify([scene.id, ...visible.map(r => [r.session.id, r.state, r.number])])} />
        ) : <SceneThumbnail scene={scene} riders={riders} />}
        <span className={styles.coverAction} aria-hidden="true"><ArrowUpRight size={16} /></span>
      </button>
      {expanded && trigger.current && (
        <RaceDialog riders={riders} date={date} activityStatus={activityStatus} trigger={trigger.current}
          onClose={() => setExpanded(false)} onOpen={onOpen} scene={scene} scenes={scenes}
          onSceneChange={changeScene} onSceneFailure={sceneFailed} sceneNotice={sceneNotice}
          onScenesChanged={() => reloadSceneList(value => value + 1)} />
      )}
    </>
  );
}

function RaceDialog({ riders, date, activityStatus, trigger, onClose, onOpen, scene, scenes, onSceneChange, onSceneFailure, sceneNotice, onScenesChanged }: {
  riders: readonly RaceRider[];
  date: string;
  activityStatus: RaceActivity["activityStatus"];
  trigger: HTMLButtonElement;
  onClose: () => void;
  onOpen: OpenSession;
  scene: RaceSceneDef;
  scenes: readonly RaceSceneDef[];
  onSceneChange: (id: string) => void;
  onSceneFailure: () => void;
  sceneNotice: boolean;
  /** The gallery installed or removed a scene: the caller reloads /api/scenes. */
  onScenesChanged: () => void;
}) {
  const t = useTranslations("chat.race");
  const builtin = useMemo(() => scenes.filter(option => option.source === "builtin"), [scenes]);
  const installed = useMemo(() => scenes.filter(option => option.source !== "builtin"), [scenes]);
  const [galleryOpen, setGalleryOpen] = useState(false);
  const locale = useLocale();
  const timeFormat = useMemo(() => new Intl.DateTimeFormat(locale, {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  }), [locale]);
  const titleId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const request = useRef<AbortController>();
  const [filter, setFilter] = useState<RaceState | "all">("all");
  const [page, setPage] = useState(0);
  const [selection, select] = useState<string>();
  const [paused, setPaused] = useState(() => matchMedia(MOTION_QUERY).matches);
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState(false);
  // The exit transition plays before the parent unmounts the dialog.
  const [closing, setClosing] = useState(false);
  const closingRef = useRef<{ timer: number; el: HTMLDialogElement; done: () => void } | null>(null);
  const filtered = useMemo(() => riders.filter(rider => filter === "all" || rider.state === filter), [riders, filter]);
  const pages = Math.max(1, Math.ceil(filtered.length / scene.maxActors));
  const currentPage = Math.min(page, pages - 1);
  const visible = useMemo(() => filtered.slice(currentPage * scene.maxActors, (currentPage + 1) * scene.maxActors), [filtered, currentPage, scene.maxActors]);
  const selected = visible.find(rider => rider.session.id === selection) ?? visible[0];
  const hasMotion = visible.some(rider => rider.state === "running") && activityStatus === "ready";

  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    close.current?.focus();
    const media = matchMedia(MOTION_QUERY);
    const change = (event: MediaQueryListEvent) => { if (event.matches) setPaused(true); };
    media.addEventListener("change", change);
    return () => {
      request.current?.abort();
      media.removeEventListener("change", change);
      el.close();
      if (trigger.isConnected) trigger.focus({ preventScroll: true });
    };
  }, [trigger]);

  useEffect(() => {
    if (!closing) return;
    const el = dialog.current;
    const name = el ? getComputedStyle(el).animationName : "";
    if (!el || !name || name === "none") {
      onClose();
      return;
    }
    const pending = closingRef.current!;
    // animationend bubbles from children; only the dialog's own exit counts.
    const finish = (event?: Event) => {
      if (event && event.target !== el) return;
      window.clearTimeout(pending.timer);
      pending.el.removeEventListener("animationend", finish);
      if (closingRef.current === pending) onClose();
    };
    pending.done = finish;
    el.addEventListener("animationend", finish);
    pending.timer = window.setTimeout(finish, 450);
    return () => {
      // Unmounted or re-rendered by a data refresh: never leave a stray timer.
      if (closingRef.current?.done === finish) {
        window.clearTimeout(pending.timer);
        el.removeEventListener("animationend", finish);
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [closing]);

  function closeWithMotion() {
    if (closingRef.current) return;
    const pending = { timer: 0, el: dialog.current!, done: () => {} };
    closingRef.current = pending;
    setClosing(true);
  }

  function selectRider(id: string) {
    if (opening) return;
    setError(false);
    select(id);
    const target = list.current;
    const row = target && Array.from(target.children).find(node => (node as HTMLElement).dataset.sessionId === id);
    if (!target || !row) return;
    const outer = target.getBoundingClientRect();
    const inner = row.getBoundingClientRect();
    if (inner.top < outer.top) target.scrollTop += inner.top - outer.top;
    if (inner.bottom > outer.bottom) target.scrollTop += inner.bottom - outer.bottom;
  }

  async function openSelected() {
    if (!selected || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setOpening(true);
    setError(false);
    try {
      await onOpen(selected.session, controller.signal);
      if (!controller.signal.aborted) closeWithMotion();
    } catch {
      if (!controller.signal.aborted) setError(true);
    } finally {
      request.current = undefined;
      if (!controller.signal.aborted) setOpening(false);
    }
  }

  return createPortal(
    <dialog ref={dialog} aria-labelledby={titleId} className={styles.dialog} data-testid="session-race-dialog"
      data-closing={closing ? "" : undefined}
      onKeyDown={event => { if (event.key === "Escape") { event.stopPropagation(); closeWithMotion(); } }}
      onCancel={event => { event.preventDefault(); closeWithMotion(); }}>
      <div className={styles.dialogHeader}>
        <div><h2 id={titleId}>{t("title")}</h2><p>{date} · {t("total", { count: riders.length })}</p></div>
        {/* The scene switch keeps the filter, pause state and selection; the page follows the selection. */}
        <div className={styles.scenePickerWrap}>
          <select className={styles.scenePicker} aria-label={t("scene")} data-testid="session-race-scene" value={scene.id} disabled={opening}
            onChange={event => {
              const next = scenes.find(option => option.id === event.target.value) ?? scenes[0];
              onSceneChange(next.id);
              setPage(pageFor(filtered, next.maxActors, selection ?? selected?.session.id, currentPage));
            }}>
            {/* Two groups: the built-ins, then what is installed under $GINNO_HOME/scenes. The entry to the
                gallery sits next to the select rather than as a last <option>: packaged UI tests count
                these options (test_packaged_ui_session_race.py). */}
            <optgroup label={t("gallery.groupBuiltin")}>
              {builtin.map(option => <option key={option.id} value={option.id} data-source={option.source}>{sceneLabel(option, t)}</option>)}
            </optgroup>
            {installed.length > 0 && (
              <optgroup label={t("gallery.groupInstalled")}>
                {installed.map(option => <option key={option.id} value={option.id} data-source={option.source}>{sceneLabel(option, t)}</option>)}
              </optgroup>
            )}
          </select>
          <button type="button" className={styles.scenePickerMore} disabled={opening} data-testid="session-race-gallery"
            onClick={() => setGalleryOpen(true)}>{t("gallery.more")}</button>
        </div>
        <button ref={close} type="button" className={styles.iconButton} aria-label={t("close")} onClick={closeWithMotion}><X size={20} /></button>
      </div>
      {activityStatus === "stale" && <p className={styles.dialogStale} role="status">{t("stale")}</p>}
      {sceneNotice && <p className={styles.dialogStale} role="status" data-testid="session-race-scene-failed">{t("sceneFailed")}</p>}
      <div className={styles.dialogGrid}>
        <section className={styles.trackPane} aria-label={t(scene.trackKey)}>
          <scene.Stage key={scene.id} riders={visible} selected={selected?.session.id} animate={!paused && hasMotion} onSelect={selectRider} onFailure={onSceneFailure} />
          {hasMotion && (
            <button type="button" className={styles.motionButton} onClick={() => setPaused(value => !value)}>
              {paused ? <Play size={13} /> : <Pause size={13} />}{t(paused ? "play" : "pause")}
            </button>
          )}
        </section>
        <section className={styles.roster} aria-label={t("sessions")}>
          <header className={styles.rosterHeader}>
            <h3>{t("sessions")}</h3>
            <select aria-label={t("filter")} value={filter} disabled={opening} onChange={event => {
              setFilter(event.target.value as RaceState | "all"); setPage(0); select(undefined); setError(false);
            }}>
              <option value="all">{t("all")}</option>
              {raceStates.map(state => <option key={state} value={state}>{t(`state.${state}`)}</option>)}
            </select>
          </header>
          <ul ref={list} className={styles.list}>
            {visible.map(({ session, state, number }) => (
              <li key={session.id} data-session-id={session.id}>
                <button type="button" className={styles.listRow} disabled={opening} onClick={() => selectRider(session.id)}
                  data-testid="session-race-row" data-state={state} aria-pressed={selected?.session.id === session.id}
                  style={{ "--rider-color": scene.colors[state] } as CSSProperties}>
                  <span className={styles.number}>{String(number).padStart(2, "0")}</span>
                  <span className={styles.rowText}><strong title={session.title}>{session.title || t("untitled")}</strong>
                    <small>{t(`state.${state}`)}{session.type === "scheduled" ? ` · ${t("scheduled")}` : ""}</small></span>
                </button>
              </li>
            ))}
          </ul>
          {!selected && <p className={styles.empty}>{t(activityStatus === "loading" ? "loading" : filter === "all" ? "empty" : "noMatches")}</p>}
          {pages > 1 && (
            <div className={styles.pagination}>
              <button type="button" className={styles.iconButton} disabled={currentPage === 0 || opening} aria-label={t("previous")}
                onClick={() => setPage(currentPage - 1)}><ChevronLeft size={16} /></button>
              <span>{t("page", { current: currentPage + 1, total: pages })}</span>
              <button type="button" className={styles.iconButton} disabled={currentPage + 1 === pages || opening} aria-label={t("next")}
                onClick={() => setPage(currentPage + 1)}><ChevronRight size={16} /></button>
            </div>
          )}
          {selected && <div className={styles.selection}>
            <strong>{selected.session.title || t("untitled")}</strong>
            <small>{t("lastActivity", { time: timeFormat.format(selected.at * 1000) })}</small>
            {error && <p role="alert">{t("openFailed")}</p>}
            <button type="button" className={styles.openSession} disabled={opening} onClick={() => void openSelected()}>
              {t(opening ? "opening" : selected.session.type === "scheduled" ? "openSchedule" : "openSession")}
              <ArrowUpRight size={15} aria-hidden="true" />
            </button>
          </div>}
        </section>
      </div>
      {galleryOpen && (
        // Inside the modal dialog: everything outside a showModal() dialog is inert.
        <SceneGalleryPanel container={dialog.current} onClose={() => setGalleryOpen(false)} onChanged={onScenesChanged}
          onUse={id => {
            // The gallery only installs; switching is the user's explicit "use" click.
            setGalleryOpen(false);
            const next = scenes.find(option => option.id === id);
            onSceneChange(id);
            if (next) setPage(pageFor(filtered, next.maxActors, selection ?? selected?.session.id, currentPage));
          }} />
      )}
    </dialog>, document.body,
  );
}
