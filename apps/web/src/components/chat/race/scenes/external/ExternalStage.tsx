"use client";

import { useEffect, useRef, useState, type CSSProperties } from "react";
import { useTranslations } from "next-intl";
import { BASE } from "@/lib/api/core";
import { resizeFlatCanvas } from "../../raceFlat";
import { orbitColors } from "../orbitScene";
import type { RaceRider } from "../../raceRoster";
import type { SceneStageProps } from "../types";
import styles from "../../session-race.module.css";
import {
  FRAME_DOCUMENT, FRAME_TIMEOUT_MS, READY_TIMEOUT_MS, WORKER_PRELUDE, WORKER_RUNTIME,
  capOf, errorTextOf, positionsOf, transformSceneCode,
} from "./protocol";

export type ExternalStageProps = SceneStageProps & { sceneId: string; code?: string };

type Incoming = Record<string, unknown>;

/**
 * Hosts an external scene inside the sandbox (see protocol.ts). The host owns
 * the clock, the canvas and the markers; the sandbox only answers with frames.
 * Any contract breach or timeout unmounts the sandbox and reports onFailure.
 */
export function ExternalStage({ riders, selected, animate, onSelect, onFailure, sceneId, code }: ExternalStageProps) {
  const loading = code === undefined;
  const t = useTranslations("chat.race");
  const host = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const sandbox = useRef<HTMLIFrameElement>(null);
  const markers = useRef(new Map<string, HTMLButtonElement>());
  const update = useRef<(riders: readonly RaceRider[], selected: string | undefined, animate: boolean) => void>();
  // Unmounting the iframe is what ends the sandbox: its worker dies with it.
  const [alive, setAlive] = useState(true);
  // The parent passes a fresh onFailure on every render; keep it out of the
  // sandbox effect's dependencies so the sandbox is not rebuilt each time.
  const reportFailure = useRef(onFailure);
  reportFailure.current = onFailure;

  useEffect(() => {
    if (code === undefined) return;
    const element = host.current!;
    const surface = canvas.current!;
    const frameWindow = sandbox.current?.contentWindow;
    const context = surface.getContext("2d");
    let workerSource: string;
    try {
      if (!context || !frameWindow) throw new Error("no canvas");
      workerSource = WORKER_PRELUDE + transformSceneCode(code) + WORKER_RUNTIME;
    } catch {
      reportFailure.current?.("the scene cannot start here");
      setAlive(false);
      return;
    }

    let dead = false;
    let booted = false;
    let ready = false;
    let inflight = false;
    let owed = false;
    let seq = 0;
    let moving = false;
    let running = false;
    let width = 0;
    let height = 0;
    let ids: readonly string[] = [];
    let actors: object[] | undefined;
    // The scene only ever sees these handles (a0, a1, …), never a session id or title.
    const handles = new Map<string, string>();
    const sessions = new Map<string, string>();
    const handleOf = (sessionId: string) => {
      let handle = handles.get(sessionId);
      if (handle === undefined) {
        handle = `a${handles.size}`;
        handles.set(sessionId, handle);
        sessions.set(handle, sessionId);
      }
      return handle;
    };
    let frame = 0;
    let previous: number | undefined;
    let frameTimer = 0;
    let readyTimer = 0;
    const send = (message: object) => frameWindow.postMessage(message, "*");

    const fail = (reason: string) => {
      if (dead) return;
      dead = true;
      running = false;
      window.clearTimeout(readyTimer);
      window.clearTimeout(frameTimer);
      cancelAnimationFrame(frame);
      window.removeEventListener("message", onMessage);
      setAlive(false);
      reportFailure.current?.(reason);
    };

    /** Asks the sandbox for one frame. One in flight at a time; later asks collapse into one catch-up. */
    const request = (dt: number) => {
      if (!ready || dead || !width) {
        owed = true;
        return;
      }
      if (inflight) {
        owed = true;
        return;
      }
      inflight = true;
      seq += 1;
      send({ type: "frame", seq, dt });
      frameTimer = window.setTimeout(() => fail("the scene stopped answering"), FRAME_TIMEOUT_MS);
    };

    const onMessage = (event: MessageEvent) => {
      if (event.source !== frameWindow || dead) return;
      const message = event.data as unknown;
      if (!message || typeof message !== "object") return;
      const type = (message as Incoming).type;

      if (type === "hello") {
        // The frame's listener now exists, so the scene can be loaded and mounted.
        if (booted) return;
        booted = true;
        send({ type: "boot", code: workerSource, probeUrl: new URL(`${BASE}/health`, window.location.href).href });
        send({ type: "mount" });
        // The roster arrived before the frame was up; hand it over with the handshake.
        if (actors) send({ type: "update", actors });
        return;
      }
      const cap = capOf(message);
      if (cap) {
        // Surfaces the sandbox's reach for diagnostics and the packaged isolation tests.
        element.dataset.sandboxOrigin = cap.origin;
        element.dataset.sandboxTauri = String(cap.tauri);
        element.dataset.sandboxNet = cap.net;
        return;
      }
      const error = errorTextOf(message);
      if (error !== null) {
        fail(`the scene reported an error: ${error}`);
        return;
      }
      if (type === "ready") {
        if (ready) return;
        ready = true;
        window.clearTimeout(readyTimer);
        resize();
        // The roster usually arrives before the sandbox is up, so this is the
        // moment the clock learns whether motion was already requested.
        syncClock();
        return;
      }
      if (!ready || type !== "frame" || (message as Incoming).seq !== seq || !inflight) return;
      inflight = false;
      window.clearTimeout(frameTimer);
      const bitmap = (message as { bitmap?: ImageBitmap }).bitmap;
      const positions = positionsOf(message, ids, width, height);
      if (!positions || !bitmap) {
        bitmap?.close();
        fail("the scene sent an invalid frame");
        return;
      }
      context.drawImage(bitmap, 0, 0, width, height);
      bitmap.close();
      for (const [handle, { x, y }] of positions) {
        const marker = markers.current.get(sessions.get(handle) ?? "");
        if (!marker) continue;
        marker.style.left = `${x}px`;
        marker.style.top = `${y}px`;
        marker.style.zIndex = String(Math.max(1, Math.round(y / 100)));
      }
      if (owed) {
        owed = false;
        request(0);
      }
    };

    const tick = (now: number) => {
      frame = 0;
      const elapsed = previous === undefined ? 0 : now - previous;
      // The first frame has no predecessor: start the clock instead of waiting forever.
      if (previous === undefined || elapsed >= 32) {
        previous = now;
        request(Math.min(0.1, elapsed / 1000));
      }
      frame = requestAnimationFrame(tick);
    };
    const syncClock = () => {
      const active = moving && ready && !dead && document.visibilityState === "visible";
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
      height = element.clientHeight;
      if (!width || !height) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      resizeFlatCanvas(surface, width, height);
      if (booted) send({ type: "resize", width, height, dpr });
      request(0);
    };

    window.addEventListener("message", onMessage);
    const observer = new ResizeObserver(resize);
    observer.observe(element);
    readyTimer = window.setTimeout(() => fail("the scene did not start"), READY_TIMEOUT_MS);
    resize();

    update.current = (next, selection, enabled) => {
      ids = next.map(({ session }) => handleOf(session.id));
      actors = next.map(({ session, state, number }) => ({
        id: handleOf(session.id), number, state, selected: session.id === selection,
      }));
      if (booted) send({ type: "update", actors });
      request(0);
      moving = enabled;
      syncClock();
    };
    return () => {
      dead = true;
      update.current = undefined;
      observer.disconnect();
      cancelAnimationFrame(frame);
      window.clearTimeout(readyTimer);
      window.clearTimeout(frameTimer);
      window.removeEventListener("message", onMessage);
      if (booted) send({ type: "destroy" });
    };
    // `code` is the only thing that defines a sandbox instance; it carries the scene id.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [code]);

  useEffect(() => { update.current?.(riders, selected, animate); }, [riders, selected, animate]);

  if (loading) {
    // Still downloading: a blank stage that keeps the roster clickable meanwhile.
    return <div className={styles.stage} data-testid="session-race-stage" data-renderer="sandbox" data-source="external"
      data-scene={sceneId} data-state="loading" />;
  }
  return (
    <div ref={host} className={styles.stage} data-testid="session-race-stage" data-renderer="sandbox"
      data-source="external" data-scene={sceneId}>
      <canvas ref={canvas} aria-hidden="true" />
      <div className={styles.markers} role="group" aria-label={t("externalTrack")}>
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
      {alive && (
        <iframe ref={sandbox} sandbox="allow-scripts" srcDoc={FRAME_DOCUMENT} title="" aria-hidden="true" tabIndex={-1}
          style={{ position: "absolute", width: 0, height: 0, border: 0, visibility: "hidden" }} />
      )}
    </div>
  );
}
