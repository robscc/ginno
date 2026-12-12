"use client";

import { useEffect, useRef, type CSSProperties } from "react";
import { useTranslations } from "next-intl";
import { resizeFlatCanvas } from "../raceFlat";
import { createOrbitScene, orbitColors } from "./orbitScene";
import type { RaceRider } from "../raceRoster";
import type { SceneStageProps } from "./types";
import styles from "../session-race.module.css";

/** Hosts the orbit scene: own clock, own canvas, markers in the DOM for keyboard and screen readers. */
export function OrbitStage({ riders, selected, animate, onSelect }: SceneStageProps) {
  const t = useTranslations("chat.race");
  const host = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const markers = useRef(new Map<string, HTMLButtonElement>());
  const update = useRef<(riders: readonly RaceRider[], selected: string | undefined, animate: boolean) => void>();

  useEffect(() => {
    const element = host.current!;
    const surface = canvas.current!;
    const context = surface.getContext("2d");
    let moving = false;
    let running = false;
    let width = 0;
    let frame = 0;
    let previous: number | undefined;
    const place = (id: string, x: number, y: number) => {
      const marker = markers.current.get(id);
      if (!marker) return;
      marker.style.left = `${x}px`;
      marker.style.top = `${y}px`;
      marker.style.zIndex = String(Math.max(1, Math.round(y / 100)));
    };
    // Without a 2D context the numbered markers still work; only the picture is missing.
    const scene = context ? createOrbitScene() : undefined;
    scene?.mount({ ctx: context!, place });

    const tick = (now: number) => {
      frame = 0;
      const elapsed = previous === undefined ? 0 : now - previous;
      // The first frame has no predecessor: start the clock instead of waiting forever for 32ms.
      if (previous === undefined || elapsed >= 32) {
        previous = now;
        scene?.render(Math.min(0.1, elapsed / 1000));
      }
      frame = requestAnimationFrame(tick);
    };
    const syncClock = () => {
      const active = moving && scene && document.visibilityState === "visible";
      if (!active) {
        running = false;
        cancelAnimationFrame(frame);
        frame = 0;
        previous = undefined;
      } else if (!running) {
        running = true;
        frame = requestAnimationFrame(tick);
      }
    };
    const resize = () => {
      width = element.clientWidth;
      const height = element.clientHeight;
      if (!width || !height) return;
      resizeFlatCanvas(surface, width, height);
      scene?.resize(width, height);
      scene?.render(0);
    };
    const observer = new ResizeObserver(resize);
    observer.observe(element);
    resize();
    document.addEventListener("visibilitychange", syncClock);

    update.current = (next, selection, enabled) => {
      scene?.update(next.map(({ session, state, number }) => ({
        id: session.id, state, number, selected: session.id === selection,
      })));
      scene?.render(0);
      moving = enabled;
      syncClock();
    };
    return () => {
      update.current = undefined;
      observer.disconnect();
      cancelAnimationFrame(frame);
      document.removeEventListener("visibilitychange", syncClock);
      scene?.destroy();
    };
  }, []);

  useEffect(() => { update.current?.(riders, selected, animate); }, [riders, selected, animate]);

  return (
    <div ref={host} className={styles.stage} data-testid="session-race-stage" data-renderer="2d" data-scene="orbit">
      <canvas ref={canvas} aria-hidden="true" />
      <div className={styles.markers} role="group" aria-label={t("scenes.orbit.track")}>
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
            onClick={() => onSelect(session.id)}
          >
            {String(number).padStart(2, "0")}
          </button>
        ))}
      </div>
    </div>
  );
}
