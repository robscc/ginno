"use client";

import { useEffect, useRef, useState, type CSSProperties } from "react";
import { useTranslations } from "next-intl";
import { orbitColors, type OrbitActor } from "./orbitScene";
import type { SceneStageProps } from "./types";
import styles from "../session-race.module.css";

type Props = Pick<SceneStageProps, "riders"> & Partial<Omit<SceneStageProps, "riders">> & { compact?: boolean };
type Renderer = ReturnType<typeof import("./orbitThree").createOrbitRenderer>;

export function OrbitThumbnail({ riders }: Pick<Props, "riders">) {
  return <OrbitStage riders={riders} compact />;
}

export function OrbitStage({ riders, selected, animate = false, onSelect, compact = false }: Props) {
  const t = useTranslations("chat.race");
  const canvas = useRef<HTMLCanvasElement>(null);
  const markers = useRef(new Map<string, HTMLButtonElement>());
  const update = useRef<(actors: OrbitActor[], moving: boolean) => void>();
  const [close, setClose] = useState(false);
  const inspect = useRef<(enabled: boolean) => void>();
  const [mode, setMode] = useState<"loading" | "webgl" | "unavailable">("loading");
  useEffect(() => {
    const el = canvas.current!;
    let view: Renderer | undefined, previous: number | undefined;
    let disposed = false, moving = false, frame = 0, width = 0, height = 0;
    let actors: OrbitActor[] = [];
    let inspecting = false;
    const place = (id: string, x: number, y: number) => {
      const node = markers.current.get(id);
      if (!node) return;
      node.style.left = `${Math.max(18, Math.min(width - 18, x))}px`;
      node.style.top = `${Math.max(24, y - Math.min(50, height * .074, width * .047))}px`;
    };
    const stop = () => {
      cancelAnimationFrame(frame);
      frame = 0;
      previous = undefined;
    };
    const release = () => {
      stop();
      const old = view;
      view = undefined;
      old?.destroy();
    };
    const unavailable = () => {
      release();
      if (!disposed) setMode("unavailable");
    };
    function draw(dt: number) {
      if (!view || !width || !height) return;
      try { view.draw(dt, place); setMode("webgl"); } catch { unavailable(); }
    }
    function tick(now: number) {
      frame = 0;
      if (previous === undefined || now - previous >= 32) {
        draw(previous === undefined ? 0 : Math.min(.1, (now - previous) / 1000));
        previous = now;
      }
      sync();
    }
    function sync() {
      if (!view || !moving || document.hidden || !width || !height) stop();
      else if (!frame) frame = requestAnimationFrame(tick);
    }
    function resize() {
      width = el.clientWidth;
      height = el.clientHeight;
      if (width && height) {
        view?.resize(width, height);
        draw(0);
      }
      sync();
    }
    function lost(event: Event) { event.preventDefault(); unavailable(); }
    function start() {
      void import("./orbitThree").then(({ createOrbitRenderer }) => {
        if (disposed || view) return;
        view = createOrbitRenderer(el, compact);
        view.inspect(inspecting);
        view.update(actors);
        resize();
      }).catch(unavailable);
    }
    const observer = new ResizeObserver(resize);
    observer.observe(el);
    document.addEventListener("visibilitychange", sync);
    el.addEventListener("webglcontextlost", lost);
    el.addEventListener("webglcontextrestored", start);
    inspect.current = enabled => {
      inspecting = enabled;
      view?.inspect(enabled);
      resize();
    };
    update.current = (next, enabled) => {
      actors = next;
      moving = enabled;
      view?.update(next);
      draw(0);
      sync();
    };
    start();
    return () => {
      disposed = true;
      observer.disconnect();
      document.removeEventListener("visibilitychange", sync);
      el.removeEventListener("webglcontextlost", lost);
      el.removeEventListener("webglcontextrestored", start);
      update.current = undefined;
      inspect.current = undefined;
      release();
    };
  }, [compact]);
  useEffect(() => { inspect.current?.(close); }, [close]);
  useEffect(() => {
    update.current?.(riders.map(({ session, state, number }) => ({
      id: session.id, state, number, selected: session.id === selected,
    })), animate);
  }, [riders, selected, animate]);

  if (compact) return <canvas ref={canvas} className={styles.thumbnail} data-orbit-preview={mode} aria-hidden="true" />;
  return (
    <div className={styles.stage} data-testid="session-race-stage" data-renderer={mode} data-scene="orbit" data-view={close ? "ship" : "orbit"}>
      <canvas ref={canvas} aria-hidden="true" />
      {mode === "unavailable" && <span role="status" className={styles.orbitNotice}>{t("orbitUnavailable")}</span>}
      {mode === "webgl" && (
        <button className={styles.orbitView} type="button" onClick={() => setClose(value => !value)}>
          {close ? t("orbitBack") : t("orbitInspect")}
        </button>
      )}
      {close && mode === "webgl" && <span className={styles.shipHint}>{t("orbitHint")}</span>}
      <div hidden={close || mode !== "webgl"} className={styles.markers} role="group" aria-label={t("scenes.orbit.track")}>
        {riders.map(({ session, state, number }) => (
          <button
            key={session.id}
            ref={node => { if (node) markers.current.set(session.id, node); else markers.current.delete(session.id); }}
            type="button"
            data-testid="session-race-rider"
            data-state={state}
            className={styles.marker}
            style={{ "--rider-color": orbitColors[state] } as CSSProperties}
            aria-label={t("rider", { number, title: session.title || t("untitled"), status: t(`state.${state}`) })}
            aria-pressed={session.id === selected}
            onClick={() => onSelect?.(session.id)}
          >
            {String(number).padStart(2, "0")}
          </button>
        ))}
      </div>
    </div>
  );
}
