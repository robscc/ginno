/**
 * Host↔sandbox protocol for external scenes (session-scene protocol v1).
 *
 * Layout: host → sandboxed iframe (opaque origin, CSP forbids network) → Worker
 * that runs the scene. The scene never runs in the app's realm: the worker has
 * no DOM, storage or host bridge, a busy loop is ended with terminate(), and the
 * only thing that comes back is one validated frame message per request.
 *
 * Everything here is pure so it can be unit-tested without a DOM.
 */

export interface Placed {
  x: number;
  y: number;
}

export const READY_TIMEOUT_MS = 5000;
export const FRAME_TIMEOUT_MS = 2000;
const DEFAULT_EXPORT = /\bexport[ \t]+default[ \t]+/g;

/** Turns the ES module into a classic worker script. Throws when the contract is not met. */
export function transformSceneCode(code: string): string {
  // Counted anywhere in the file, so two exports on one line cannot slip through.
  if ((code.match(DEFAULT_EXPORT) ?? []).length !== 1) throw new Error("the scene needs exactly one default export");
  // Any other module syntax (named export, static import) is a syntax error in a
  // classic worker script, so the worker fails to load instead of running half a scene.
  return code.replace(DEFAULT_EXPORT, "const __ginno_scene__ = ");
}

/** Runs before the scene code in the worker. */
export const WORKER_PRELUDE = String.raw`'use strict';
(() => {
  // Defense in depth only: the enforced boundary is the frame's CSP (no network
  // sources at all) and the worker realm itself (no DOM, storage or host bridge).
  // Locked on every prototype level so the scene cannot reach the originals.
  const names = ["fetch", "XMLHttpRequest", "WebSocket", "EventSource", "importScripts",
    "Worker", "SharedWorker", "WebTransport", "RTCPeerConnection", "caches", "indexedDB"];
  for (let object = self; object; object = Object.getPrototypeOf(object)) {
    for (const name of names) {
      if (!(name in object)) continue;
      try { Object.defineProperty(object, name, { value: undefined, writable: false, configurable: false }); } catch { /* frozen by the engine */ }
    }
  }
})();
`;

/** Runs after the scene code in the worker and drives it through its lifecycle. */
export const WORKER_RUNTIME = String.raw`
;(() => {
  const post = (message, transfer) => self.postMessage(message, transfer);
  if (typeof __ginno_scene__ !== "function") {
    post({ type: "error", message: "the default export is not a function" });
    return;
  }
  let scene;
  let canvas;
  let context;
  let placed = [];
  let width = 0;
  let height = 0;
  // The scene keeps one context object while the bitmap moves on every resize.
  const ctx = new Proxy({}, {
    get: (_target, key) => {
      const value = context[key];
      return typeof value === "function" ? value.bind(context) : value;
    },
    set: (_target, key, value) => {
      context[key] = value;
      return true;
    },
  });
  self.onmessage = event => {
    const message = event.data;
    if (!message || typeof message.type !== "string") return;
    try {
      switch (message.type) {
        case "mount": {
          scene = __ginno_scene__();
          scene.mount({ ctx, place: (id, x, y) => { placed.push([id, x, y]); } });
          post({ type: "ready" });
          break;
        }
        case "resize": {
          width = message.width;
          height = message.height;
          canvas = new OffscreenCanvas(Math.max(1, Math.round(width * message.dpr)), Math.max(1, Math.round(height * message.dpr)));
          context = canvas.getContext("2d");
          context.setTransform(message.dpr, 0, 0, message.dpr, 0, 0);
          scene.resize(width, height);
          break;
        }
        case "update":
          scene.update(message.actors);
          break;
        case "frame": {
          placed = [];
          scene.render(message.dt);
          const bitmap = canvas.transferToImageBitmap();
          post({ type: "frame", seq: message.seq, positions: placed, bitmap }, [bitmap]);
          break;
        }
        case "destroy":
          scene.destroy();
          self.close();
          break;
      }
    } catch (error) {
      post({ type: "error", message: String((error && error.message) || error) });
    }
  };
})();
`;

/** Boots inside the sandboxed iframe: spawns the scene worker and relays messages. */
export const FRAME_BOOT = String.raw`(() => {
  "use strict";
  const send = (message, transfer) => parent.postMessage(message, "*", transfer);
  let worker = null;
  addEventListener("message", event => {
    if (event.source !== parent) return;
    const message = event.data;
    if (!message || typeof message.type !== "string") return;
    if (message.type === "boot") {
      start(message.code, message.probeUrl);
      return;
    }
    if (worker) worker.postMessage(message);
  });
  function start(code, probeUrl) {
    if (worker) return;
    // Diagnostic only: origin and host-bridge visibility are facts, but "net" merely says whether this
    // frame's own fetch completed — a request can be sent and still fail to read its response. The
    // enforced boundaries are the CSP above, the worker's locks and the sidecar's origin guard; the
    // packaged tests assert those from the server's log. probeUrl is only ever used here.
    const cap = {
      type: "cap",
      origin: self.origin,
      tauri: "__TAURI_INTERNALS__" in self || "__TAURI__" in self || "ipc" in self,
      net: "unknown",
    };
    const report = () => send(Object.assign({}, cap));
    report();
    fetch(probeUrl).then(() => { cap.net = "open"; report(); }, () => { cap.net = "blocked"; report(); });
    try {
      worker = new Worker(URL.createObjectURL(new Blob([code], { type: "text/javascript" })));
    } catch (error) {
      send({ type: "error", message: "the scene worker could not start: " + error });
      return;
    }
    worker.onmessage = event => {
      const message = event.data;
      if (message && message.type === "frame" && message.bitmap) send(message, [message.bitmap]);
      else send(message);
    };
    worker.onerror = event => send({ type: "error", message: "the scene script failed to load: " + (event.message || "syntax error") });
  }
  // Handshake: the host waits for this before it sends anything, so no message is lost.
  send({ type: "hello" });
})();
`;

/** The sandbox document. Its policy is the enforced network boundary for the frame and its worker. */
export const FRAME_DOCUMENT = `<!doctype html><html><head><meta charset="utf-8">`
  + `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; worker-src blob:">`
  + `</head><body><script>${FRAME_BOOT}</script></body></html>`;

export type SandboxNet = "unknown" | "open" | "blocked";

export interface SandboxCap {
  origin: string;
  tauri: boolean;
  net: SandboxNet;
}

/** Reads the sandbox's self-description, or null when it is not one (diagnostic, not a proof of isolation). */
export function capOf(message: unknown): SandboxCap | null {
  if (!message || typeof message !== "object") return null;
  const { type, origin, tauri, net } = message as Record<string, unknown>;
  if (type !== "cap" || typeof origin !== "string" || typeof tauri !== "boolean") return null;
  if (net !== "unknown" && net !== "open" && net !== "blocked") return null;
  return { origin, tauri, net };
}

/** Reads an error report's text (bounded), or null. */
export function errorTextOf(message: unknown): string | null {
  if (!message || typeof message !== "object" || (message as { type?: unknown }).type !== "error") return null;
  const text = (message as { message?: unknown }).message;
  return typeof text === "string" ? text.slice(0, 200) : "unknown error";
}

/**
 * Validates a frame message against what the host asked for. Any deviation — a
 * missing, extra or duplicated actor, a non-finite or off-canvas coordinate, a
 * missing bitmap — makes the whole frame null, and the host drops the scene.
 */
export function positionsOf(
  message: unknown, expected: readonly string[], width: number, height: number,
): Map<string, Placed> | null {
  if (!message || typeof message !== "object") return null;
  const { type, positions, bitmap } = message as Record<string, unknown>;
  if (type !== "frame" || !Array.isArray(positions) || positions.length !== expected.length) return null;
  if (!bitmap || typeof (bitmap as ImageBitmap).width !== "number" || typeof (bitmap as ImageBitmap).close !== "function") return null;
  const wanted = new Set(expected);
  const found = new Map<string, Placed>();
  for (const entry of positions) {
    if (!Array.isArray(entry) || entry.length !== 3) return null;
    const [id, x, y] = entry as [unknown, unknown, unknown];
    if (typeof id !== "string" || !wanted.has(id) || found.has(id)) return null;
    if (typeof x !== "number" || typeof y !== "number" || !Number.isFinite(x) || !Number.isFinite(y)) return null;
    if (x < 0 || x > width || y < 0 || y > height) return null;
    found.set(id, { x, y });
  }
  return found.size === expected.length ? found : null;
}
