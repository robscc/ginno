import { BASE, json } from "./core";

/** An external scene listed by the runtime (session-scene protocol v1). */
export interface ExternalSceneInfo {
  id: string;
  name: string;
  version: string;
  maxActors: number;
  /** canvas2d (protocol v1) draws with a 2D context; webgl (v2) owns an offscreen canvas, e.g. through Three.js. */
  renderer: "canvas2d" | "webgl";
}

const ID = /^[a-z][a-z0-9-]{0,47}$/;
const BUILT_IN = new Set(["orbit"]);
const RENDERERS = ["canvas2d", "webgl"];

/** Keeps only well-formed, unique, non-shadowing entries; anything else is dropped. */
export function parseSceneList(value: unknown): ExternalSceneInfo[] {
  const list = (value as { scenes?: unknown } | null)?.scenes;
  if (!Array.isArray(list)) return [];
  const seen = new Set<string>();
  const scenes: ExternalSceneInfo[] = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const { id, name, version, maxActors } = item as Record<string, unknown>;
    if (typeof id !== "string" || !ID.test(id) || BUILT_IN.has(id) || seen.has(id)) continue;
    if (typeof name !== "string" || !name.trim() || name.length > 80) continue;
    if (typeof version !== "string" || !/^\d+\.\d+\.\d+$/.test(version)) continue;
    if (!Number.isInteger(maxActors) || (maxActors as number) < 1 || (maxActors as number) > 60) continue;
    const renderer = (item as Record<string, unknown>).renderer ?? "canvas2d";
    if (!RENDERERS.includes(renderer as string)) continue;
    seen.add(id);
    scenes.push(Object.freeze({
      id, name: name.trim(), version, maxActors: maxActors as number, renderer: renderer as ExternalSceneInfo["renderer"],
    }));
  }
  return scenes;
}

/** GET /api/scenes — external scenes under $GINNO_HOME/scenes. */
export async function listExternalScenes(): Promise<ExternalSceneInfo[]> {
  return parseSceneList(await json(`${BASE}/scenes`));
}

/** GET /api/scenes/{id}/code — the scene module as text. Never evaluated here. */
export async function getExternalSceneCode(id: string): Promise<string> {
  const response = await fetch(`${BASE}/scenes/${encodeURIComponent(id)}/code`);
  if (!response.ok) throw new Error(`scene code ${response.status}`);
  return response.text();
}
