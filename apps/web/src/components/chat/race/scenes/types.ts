import type { ComponentType } from "react";
import type { RaceRider, RaceState } from "../raceRoster";

/** Everything a stage receives from the host; a scene never touches sessions or activity itself. */
export interface SceneStageProps {
  riders: readonly RaceRider[];
  selected: string | undefined;
  animate: boolean;
  onSelect: (id: string) => void;
}

export interface SceneEntry {
  id: string;
  state: RaceState;
}

export type SceneThumbnail = (
  context: CanvasRenderingContext2D,
  width: number,
  height: number,
  entries: readonly SceneEntry[],
) => void;

/** A built-in animation for today's sessions (session-scene protocol v1, trusted side). */
export interface RaceSceneDef {
  id: string;
  /** Message key under `chat.race`. */
  nameKey: "scenes.cycling.name" | "scenes.orbit.name";
  /** Message key under `chat.race` naming the stage for assistive technology. */
  trackKey: "track" | "scenes.orbit.track";
  /** Sessions shown on one page of the stage. */
  maxActors: number;
  colors: Record<RaceState, string>;
  Stage: ComponentType<SceneStageProps>;
  drawThumbnail: SceneThumbnail;
}
