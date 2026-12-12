import type { SceneEntry } from "./types";
import type { RaceState } from "../raceRoster";

export const orbitColors: Record<RaceState, string> = {
  running: "#1fa5b0", waiting: "#d0921c", failed: "#d64550", finished: "#5b7fd6", idle: "#8a8fa3",
};
export interface OrbitActor extends SceneEntry {
  number: number;
  selected: boolean;
}

export const TAU = Math.PI * 2;
export const lanes = [3.45, 5.05];
// The fleet and the rings share an inclined orbital plane. Parked craft stay
// on a separate orbit so a moving ship never passes through a stationary one.
export function fleet(actors: readonly OrbitActor[]) {
  const active = actors.filter(a => a.state === "running");
  const parked = actors.filter(a => a.state !== "running");
  const groups = active.length > parked.length ? [parked, active] : [active, parked];
  return groups.flatMap((group, lane) => group.map((actor, i) => ({
    ...actor, radius: lanes[lane], phase: TAU * i / group.length + (lane ? .56 : -.68),
    speed: actor.state === "running" ? 2.4 / Math.pow(lanes[lane], 1.5) : 0,
  })));
}
