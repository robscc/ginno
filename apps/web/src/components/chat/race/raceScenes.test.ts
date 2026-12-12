import { afterEach, describe, expect, it, vi } from "vitest";
import { BUILTIN_SCENES, DEFAULT_SCENE_ID, ORBIT_MAX_ACTORS, pageFor, readSceneId, rememberScene, resolveScene } from "./scenes/registry";
import { createOrbitScene, orbitGrid, type OrbitActor } from "./scenes/orbitScene";
import type { SceneEntry } from "./scenes/types";

const states = ["running", "waiting", "failed", "finished", "idle"] as const;
const actors = (count: number): OrbitActor[] => Array.from({ length: count }, (_, index) => ({
  id: `a${index}`, number: index + 1, state: states[index % 5], selected: index === count - 1,
}));

function harness(width: number, height: number) {
  const calls: { id: string; x: number; y: number }[] = [];
  let last: { id: string; x: number; y: number }[] = [];
  const points = () => last.map(({ x, y }) => [x, y]);
  const context = { fillStyle: "", lineWidth: 0, fillRect: vi.fn(), beginPath: vi.fn(), arc: vi.fn(), stroke: vi.fn(), fill: vi.fn() };
  const scene = createOrbitScene();
  scene.mount({ ctx: context as unknown as CanvasRenderingContext2D, place: (id, x, y) => calls.push({ id, x, y }) });
  scene.resize(width, height);
  const placed = () => {
    last = calls.splice(0);
    const ids = last.map(call => call.id);
    expect(new Set(ids).size).toBe(ids.length);
    return ids;
  };
  return { scene, calls, context, placed, points };
}

afterEach(() => vi.unstubAllGlobals());

describe("today's session scenes", () => {
  it("registers unique built-in scenes with a usable default and bounded pages", () => {
    expect(BUILTIN_SCENES.map(scene => scene.id)).toEqual(["cycling", "orbit"]);
    expect(new Set(BUILTIN_SCENES.map(scene => scene.nameKey)).size).toBe(BUILTIN_SCENES.length);
    expect(ORBIT_MAX_ACTORS).toBe(12);
    for (const scene of BUILTIN_SCENES) {
      expect(Number.isInteger(scene.maxActors) && scene.maxActors >= 1 && scene.maxActors <= 60).toBe(true);
      expect(Object.keys(scene.colors).sort()).toEqual([...states].sort());
    }
    expect(resolveScene(DEFAULT_SCENE_ID).id).toBe("cycling");
  });

  it("falls back to the cycling scene for an unknown, removed or unreadable choice", () => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value); },
    });
    expect(readSceneId()).toBe("cycling");
    rememberScene("orbit");
    expect(readSceneId()).toBe("orbit");
    expect(resolveScene(readSceneId()).id).toBe("orbit");
    store.set("ginno-today-race-scene", JSON.stringify("pixel-town"));
    expect(readSceneId()).toBe("cycling");
    expect(resolveScene(undefined).id).toBe("cycling");
    for (const broken of ["{", "null", "42", '"orbit']) {
      store.set("ginno-today-race-scene", broken);
      expect(readSceneId()).toBe("cycling");
    }
    vi.stubGlobal("localStorage", { getItem() { throw new Error("denied"); } });
    expect(readSceneId()).toBe("cycling");
    expect(() => rememberScene("orbit")).not.toThrow();
    vi.stubGlobal("localStorage", undefined);
    expect(readSceneId()).toBe("cycling");
  });

  it("keeps the selected session on the page it moves to when the scene's page size changes", () => {
    const rows = Array.from({ length: 30 }, (_, index) => ({ session: { id: `s${index}` } }));
    expect(pageFor(rows, 18, "s20", 0)).toBe(1);
    expect(pageFor(rows, 12, "s20", 1)).toBe(1);
    expect(pageFor(rows, 12, "s13", 1)).toBe(1);
    expect(pageFor(rows, 12, "s5", 1)).toBe(0);
    expect(pageFor(rows, 18, "s5", 1)).toBe(0);
    expect(pageFor(rows.slice(0, 6), 12, "s5", 4)).toBe(0);
    expect(pageFor(rows, 12, "removed", 2)).toBe(2);
    expect(pageFor(rows, 12, undefined, 2)).toBe(2);
    expect(pageFor([], 12, undefined, 0)).toBe(0);
  });

  it("places every actor exactly once inside the canvas, at any size and count", () => {
    for (const [width, height] of [[320, 260], [960, 480], [1400, 300]]) {
      for (const count of [0, 1, 5, 18]) {
        const { scene, calls, context, placed } = harness(width, height);
        scene.update(actors(count));
        for (const dt of [0, 0.033, 0.1, 0]) {
          scene.render(dt);
          expect(placed()).toEqual(actors(count).map(actor => actor.id));
          for (const { x, y } of calls) {
            expect(Number.isFinite(x) && Number.isFinite(y)).toBe(true);
            expect(x).toBeGreaterThanOrEqual(0);
            expect(x).toBeLessThanOrEqual(width);
            expect(y).toBeGreaterThanOrEqual(0);
            expect(y).toBeLessThanOrEqual(height);
          }
        }
        // Three circles per actor (ring, core, satellite) over four frames, plus one background fill per frame.
        expect(context.fillRect).toHaveBeenCalledTimes(4);
        expect(context.arc).toHaveBeenCalledTimes(count * 12);
        scene.destroy();
      }
    }
    for (let count = 1; count <= 18; count++) {
      const { dx, dy } = orbitGrid(count, 960, 480);
      expect(Math.abs(dx - dy)).toBeLessThanOrEqual(960);
    }
  });

  it("only advances time through dt, so pause and resize redraw do not move satellites", () => {
    const { scene, placed, points } = harness(800, 400);
    scene.update(actors(3));
    scene.render(0);
    placed();
    const still = points();
    for (let frame = 0; frame < 3; frame++) {
      scene.render(0);
      expect(placed()).toHaveLength(3);
      expect(points()).toEqual(still);
    }
    scene.render(0.05);
    placed();
    const moved = points();
    // Running satellites travel; finished ones (index 3 mod 5 is not in this set) hold still.
    expect(moved[0]).not.toEqual(still[0]);
    expect(moved[2]).toEqual(still[2]);
  });

  it("forgets actors that leave the page and stays silent after destroy", () => {
    const { scene, placed } = harness(640, 320);
    scene.update(actors(4));
    scene.render(0);
    expect(placed()).toHaveLength(4);
    scene.update(actors(2));
    scene.render(0.016);
    expect(placed()).toEqual(["a0", "a1"]);
    scene.update([]);
    scene.render(0.016);
    expect(placed()).toEqual([]);
    scene.destroy();
    scene.update(actors(3));
    scene.render(0.016);
    expect(placed()).toEqual([]);
  });

  it("draws a static thumbnail through the same scene without reporting positions", () => {
    const orbit = resolveScene("orbit");
    const context = { fillStyle: "", lineWidth: 0, fillRect: vi.fn(), beginPath: vi.fn(), arc: vi.fn(), stroke: vi.fn(), fill: vi.fn() };
    const entries: SceneEntry[] = actors(12).map(({ id, state }) => ({ id, state }));
    orbit.drawThumbnail(context as unknown as CanvasRenderingContext2D, 260, 140, entries);
    expect(context.arc).toHaveBeenCalledTimes(36);
    expect(context.fillRect).toHaveBeenCalledTimes(1);
    context.arc.mockClear();
    orbit.drawThumbnail(context as unknown as CanvasRenderingContext2D, 260, 140, []);
    expect(context.arc).not.toHaveBeenCalled();
  });
});
