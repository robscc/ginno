import type { SceneEntry } from "./types";
import type { RaceState } from "../raceRoster";

export const orbitColors: Record<RaceState, string> = {
  running: "#1fa5b0", waiting: "#d0921c", failed: "#d64550", finished: "#5b7fd6", idle: "#8a8fa3",
};

export interface OrbitActor extends SceneEntry {
  number: number;
  selected: boolean;
}

export interface OrbitScene {
  mount(context: { ctx: CanvasRenderingContext2D; place: (id: string, x: number, y: number) => void }): void;
  resize(width: number, height: number): void;
  update(actors: readonly OrbitActor[]): void;
  /** `dt` in seconds; 0 redraws without advancing the simulation (pause, resize, thumbnails). */
  render(dt: number): void;
  destroy(): void;
}

const BACKGROUND = "#101a33";
const RING = "#33436b";

/** Cells laid out to match the stage's aspect ratio, so the planets stay round. */
export function orbitGrid(count: number, width: number, height: number) {
  const safeCount = Math.max(1, count);
  const columns = Math.max(1, Math.min(safeCount, Math.round(Math.sqrt(safeCount * width / Math.max(1, height)))));
  const rows = Math.ceil(safeCount / columns);
  return { columns, rows, dx: width / columns, dy: height / rows, radius: Math.min(width / columns, height / rows) * 0.3 };
}

/** One satellite per session: running ones travel, waiting ones bob, the rest hold still. */
export function createOrbitScene(): OrbitScene {
  let ctx: CanvasRenderingContext2D | undefined;
  let place: ((id: string, x: number, y: number) => void) | undefined;
  let actors: readonly OrbitActor[] = [];
  let width = 0;
  let height = 0;
  let time = 0;
  return {
    mount(context) { ctx = context.ctx; place = context.place; },
    resize(w, h) { width = w; height = h; },
    update(next) { actors = next; },
    render(dt) {
      if (!ctx || !place || !width || !height) return;
      const context = ctx;
      const report = place;
      time += dt;
      context.fillStyle = BACKGROUND;
      context.fillRect(0, 0, width, height);
      const { columns, dx, dy, radius } = orbitGrid(actors.length, width, height);
      actors.forEach(({ id, number, state, selected }, index) => {
        const cx = (index % columns + 0.5) * dx;
        const cy = (Math.floor(index / columns) + 0.5) * dy;
        const reach = radius * (state === "waiting" ? 1 + 0.1 * Math.sin(time * 2) : 1);
        const angle = number * 0.9 + (state === "running" ? time * 1.2 : 0);
        const x = cx + reach * Math.cos(angle);
        const y = cy + reach * Math.sin(angle);
        context.beginPath();
        context.arc(cx, cy, radius, 0, Math.PI * 2);
        context.strokeStyle = selected ? "#ffffff" : RING;
        context.lineWidth = selected ? 2 : 1;
        context.stroke();
        context.beginPath();
        context.arc(cx, cy, radius * 0.36, 0, Math.PI * 2);
        context.fillStyle = state === "failed" ? "#5a2530" : "#26355c";
        context.fill();
        context.beginPath();
        context.arc(x, y, 7, 0, Math.PI * 2);
        context.fillStyle = orbitColors[state];
        context.fill();
        report(id, x, y);
      });
    },
    destroy() { ctx = undefined; place = undefined; actors = []; },
  };
}
