"use client";

import { useEffect, useRef, useState, type CSSProperties } from "react";
import { useTranslations } from "next-intl";
import { drawFlatTrack, resizeFlatCanvas } from "./raceFlat";
import { lineUp, stepRace, TRACK_COLORS, type Bike } from "./raceTrack";
import type { RaceRider } from "./raceRoster";
import type { createRaceScene } from "./raceScene";
import styles from "./session-race.module.css";

type Props = {
  riders: readonly RaceRider[];
  selected: string | undefined;
  animate: boolean;
  onSelect: (id: string) => void;
};

export function RaceStage({ riders, selected, animate, onSelect }: Props) {
  const t = useTranslations("chat.race");
  const stage = useRef<HTMLDivElement>(null);
  const flatCanvas = useRef<HTMLCanvasElement>(null);
  const glCanvas = useRef<HTMLCanvasElement>(null);
  const markers = useRef(new Map<string, HTMLButtonElement>());
  const update = useRef<(riders: readonly RaceRider[], selected: string | undefined, animate: boolean) => void>();
  const [webgl, setWebgl] = useState(false);

  useEffect(() => {
    const host = stage.current!;
    const flat = flatCanvas.current!;
    const gl = glCanvas.current!;
    const context = flat.getContext("2d");
    let mounted = true;
    let scene: ReturnType<typeof createRaceScene> | undefined;
    let bikes: Bike[] = [];
    let active: string | undefined;
    let moving = false;
    let width = 0;
    let height = 0;
    let frame = 0;
    let previous: number | undefined;

    const place = (id: string, x: number, y: number) => {
      const marker = markers.current.get(id);
      if (!marker) return;
      marker.style.left = `${Math.max(16, Math.min(width - 16, x))}px`;
      marker.style.top = `${Math.max(24, Math.min(height - 4, y))}px`;
      marker.style.zIndex = String(Math.max(1, Math.min(80, Math.round(y / height * 80))));
    };
    const draw = () => {
      if (!width || !height) return;
      if (scene) scene.draw(bikes, active, place);
      else if (context) drawFlatTrack(context, width, height, bikes, active, place);
      for (const bike of bikes) bike.distance = 0;
    };
    const resize = () => {
      width = host.clientWidth;
      height = host.clientHeight;
      if (!width || !height) return;
      resizeFlatCanvas(flat, width, height);
      scene?.resize(width, height);
      draw();
    };
    const shouldAnimate = () => moving && document.visibilityState === "visible" && bikes.some(bike => bike.state === "running");
    const tick = (now: number) => {
      frame = 0;
      if (!shouldAnimate()) return;
      const elapsed = previous === undefined ? 0 : now - previous;
      if (previous === undefined || elapsed >= 32) {
        previous = now;
        stepRace(bikes, elapsed / 1000);
        draw();
      }
      frame = requestAnimationFrame(tick);
    };
    const syncClock = () => {
      if (!shouldAnimate()) {
        cancelAnimationFrame(frame);
        frame = 0;
        previous = undefined;
      } else if (!frame) {
        frame = requestAnimationFrame(tick);
      }
    };
    const fallback = () => {
      if (!scene) return;
      const old = scene;
      scene = undefined;
      old.dispose();
      setWebgl(false);
      draw();
    };

    update.current = (next, selection, enabled) => {
      if (next.length !== bikes.length || next.some((rider, index) =>
        rider.session.id !== bikes[index].id || rider.state !== bikes[index].state)) {
        bikes = lineUp(next.map(({ session, state }) => ({ id: session.id, state })));
      }
      active = selection;
      moving = enabled;
      draw();
      syncClock();
    };
    const observer = new ResizeObserver(resize);
    observer.observe(host);
    resize();
    document.addEventListener("visibilitychange", syncClock);
    gl.addEventListener("webglcontextlost", fallback);
    void import("./raceScene").then(({ createRaceScene }) => {
      if (!mounted) return;
      scene = createRaceScene(gl);
      resize();
      setWebgl(true);
    }).catch(fallback);
    return () => {
      mounted = false;
      update.current = undefined;
      observer.disconnect();
      cancelAnimationFrame(frame);
      document.removeEventListener("visibilitychange", syncClock);
      gl.removeEventListener("webglcontextlost", fallback);
      scene?.dispose();
    };
  }, []);

  useEffect(() => { update.current?.(riders, selected, animate); }, [riders, selected, animate]);

  return (
    <div ref={stage} className={styles.stage} data-testid="session-race-stage" data-renderer={webgl ? "webgl" : "2d"} data-scene="cycling">
      <canvas ref={flatCanvas} hidden={webgl} aria-hidden="true" />
      <canvas ref={glCanvas} hidden={!webgl} aria-hidden="true" />
      <div className={styles.markers} role="group" aria-label={t("track")}>
        {riders.map(({ session, state, number }) => (
          <button
            key={session.id}
            ref={node => { if (node) markers.current.set(session.id, node); else markers.current.delete(session.id); }}
            type="button"
            data-testid="session-race-rider"
            data-state={state}
            className={styles.marker}
            style={{ "--rider-color": TRACK_COLORS[state] } as CSSProperties}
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
