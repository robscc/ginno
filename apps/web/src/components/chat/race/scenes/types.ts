import { createElement, type ComponentType } from "react";
import type { ExternalSceneInfo } from "@/lib/api/scenes";
import type { RaceRider, RaceState } from "../raceRoster";
import { ExternalStage } from "./external/ExternalStage";

/** Everything a stage receives from the host; a scene never touches sessions or activity itself. */
export interface SceneStageProps {
  riders: readonly RaceRider[];
  selected: string | undefined;
  animate: boolean;
  onSelect: (id: string) => void;
  /** A scene that cannot continue (crash, timeout, contract breach) reports why and the host replaces it. */
  onFailure?: (reason: string) => void;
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

interface SceneBase {
  /** Stable id; also the storage key of the remembered choice. */
  id: string;
  /** Sessions shown on one page of the stage. */
  maxActors: number;
  colors: Record<RaceState, string>;
  Stage: ComponentType<SceneStageProps>;
  drawThumbnail?: SceneThumbnail;
  Thumbnail?: ComponentType<Pick<SceneStageProps, "riders">>;
}

export type BuiltinNameKey = "scenes.orbit.name";

/** An animation that ships with the app and runs in the app's realm (trusted code). */
export interface BuiltinSceneDef extends SceneBase {
  source: "builtin";
  /** Message key under `chat.race`. */
  nameKey: BuiltinNameKey;
  /** Message key under `chat.race` naming the stage for assistive technology. */
  trackKey: "scenes.orbit.track";
}

/** An animation from `$GINNO_HOME/scenes`; its code only ever runs inside the sandbox. */
export interface ExternalSceneDef extends SceneBase {
  source: "external";
  drawThumbnail: SceneThumbnail;
  name: string;
  trackKey: "externalTrack";
  /** Which sandbox variant hosts this scene's code. */
  /** Which sandbox variant hosts this scene's code. */
  renderer: "canvas2d" | "webgl";
}

export type RaceSceneDef = BuiltinSceneDef | ExternalSceneDef;

/** A downloaded external scene as a scene definition. `code` undefined means still loading. */
export function externalSceneDef(
  info: ExternalSceneInfo,
  code: string | undefined,
  Stage: ComponentType<SceneStageProps & { sceneId: string; renderer: "canvas2d" | "webgl"; code?: string }> = ExternalStage,
): ExternalSceneDef {
  return {
    id: info.id, source: "external", name: info.name, trackKey: "externalTrack",
    renderer: info.renderer, maxActors: info.maxActors,
    // One shared state palette keeps the meaning of a colour the same in every scene.
    colors: {
      running: "#1fa5b0", waiting: "#d0921c", failed: "#d64550", finished: "#5b7fd6", idle: "#8a8fa3",
    },
    Stage: (props: SceneStageProps) => createElement(Stage, { ...props, sceneId: info.id, renderer: info.renderer, code }),
    // External code never runs in the app realm, so the cover shows the roster abstractly.
    drawThumbnail(context, width, height, entries) {
      context.fillStyle = "#18223c";
      context.fillRect(0, 0, width, height);
      const shown = entries.slice(0, info.maxActors);
      const columns = Math.max(1, Math.min(shown.length, Math.round(Math.sqrt(shown.length * width / Math.max(1, height)))));
      const rows = Math.max(1, Math.ceil(shown.length / columns));
      shown.forEach(({ state }, index) => {
        context.beginPath();
        context.arc((index % columns + 0.5) * (width / columns), (Math.floor(index / columns) + 0.5) * (height / rows),
          Math.min(10, Math.min(width / columns, height / rows) / 4), 0, Math.PI * 2);
        context.fillStyle = state === "running" ? "#1fa5b0" : state === "waiting" ? "#d0921c" : state === "failed" ? "#d64550"
          : state === "finished" ? "#5b7fd6" : "#8a8fa3";
        context.fill();
      });
    },
  };
}
