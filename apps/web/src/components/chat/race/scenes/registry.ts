import { RaceStage } from "../RaceStage";
import { drawFlatTrack } from "../raceFlat";
import { lineUp, RIDERS_PER_PAGE, TRACK_COLORS } from "../raceTrack";
import { OrbitStage } from "./OrbitStage";
import { createOrbitScene, orbitColors } from "./orbitScene";
import { ExternalStage } from "./external/ExternalStage";
import type { BuiltinNameKey, BuiltinSceneDef, RaceSceneDef, SceneEntry } from "./types";

export { externalSceneDef } from "./types";
export type { BuiltinSceneDef, ExternalSceneDef, RaceSceneDef } from "./types";

const cycling: BuiltinSceneDef = {
  id: "cycling",
  source: "builtin",
  nameKey: "scenes.cycling.name",
  trackKey: "track",
  maxActors: RIDERS_PER_PAGE,
  colors: TRACK_COLORS,
  Stage: RaceStage,
  drawThumbnail: (context, width, height, entries: readonly SceneEntry[]) => drawFlatTrack(context, width, height, lineUp(entries)),
};

export const ORBIT_MAX_ACTORS = 12;

/** Built-in scenes. The first one is the fallback for anything unknown or broken. */
export const BUILTIN_SCENES: readonly BuiltinSceneDef[] = [cycling, {
  id: "orbit",
  source: "builtin",
  nameKey: "scenes.orbit.name",
  trackKey: "scenes.orbit.track",
  maxActors: ORBIT_MAX_ACTORS,
  colors: orbitColors,
  Stage: OrbitStage,
  drawThumbnail(context, width, height, entries) {
    const scene = createOrbitScene();
    scene.mount({ ctx: context, place: () => {} });
    scene.resize(width, height);
    scene.update(entries.map(({ id, state }, index) => ({ id, state, number: index + 1, selected: false })));
    scene.render(0);
    scene.destroy();
  },
}];

export const DEFAULT_SCENE_ID = cycling.id;
const SCENE_KEY = "ginno-today-race-scene";
const ID = /^[a-z][a-z0-9-]{0,47}$/;

/** The named scene, searching built-ins first, then the given external scenes; the default when unknown. */
export function resolveScene(id: string | undefined, external: readonly RaceSceneDef[] = []): RaceSceneDef {
  return BUILTIN_SCENES.find(scene => scene.id === id) ?? external.find(scene => scene.id === id) ?? cycling;
}

/** Display name: a message key for built-ins, the manifest name for external scenes. */
export function sceneLabel<Key extends BuiltinNameKey>(scene: RaceSceneDef, t: (key: Key) => string): string {
  return scene.source === "builtin" ? t(scene.nameKey as Key) : scene.name;
}

/**
 * The remembered scene id. An external id is returned as remembered even
 * before the list has loaded (resolveScene falls back until it does); anything
 * malformed or unreadable yields the default.
 */
export function readSceneId(): string {
  try {
    if (typeof localStorage === "undefined") return DEFAULT_SCENE_ID;
    const value: unknown = JSON.parse(localStorage.getItem(SCENE_KEY) ?? "null");
    return typeof value === "string" && ID.test(value) ? value : DEFAULT_SCENE_ID;
  } catch {
    return DEFAULT_SCENE_ID;
  }
}

export function rememberScene(id: string): void {
  try { localStorage.setItem(SCENE_KEY, JSON.stringify(id)); } catch { /* storage unavailable */ }
}

/** The page of `list` (in `capacity` slices) holding `id`; `fallback` when the id is gone. */
export function pageFor<T extends { session: { id: string } }>(
  list: readonly T[], capacity: number, id: string | undefined, fallback: number,
): number {
  const index = id === undefined ? -1 : list.findIndex(row => row.session.id === id);
  return index === -1 ? fallback : Math.floor(index / capacity);
}
