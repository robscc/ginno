import { afterEach, describe, expect, it, vi } from "vitest";
import {
  BUILTIN_SCENES, DEFAULT_SCENE_ID, ORBIT_MAX_ACTORS, pageFor, readSceneId, rememberScene, resolveScene, sceneLabel,
} from "./scenes/registry";
import { externalSceneDef, type RaceSceneDef } from "./scenes/types";
import { FRAME_DOCUMENT, WORKER_PRELUDE, WORKER_RUNTIME, capOf, errorTextOf, positionsOf, transformSceneCode } from "./scenes/external/protocol";
import { parseSceneList } from "@/lib/api/scenes";
import { fleet, type OrbitActor } from "./scenes/orbitScene";
import { createSystem } from "./scenes/orbitThree";
import type { SceneEntry } from "./scenes/types";

const states = ["running", "waiting", "failed", "finished", "idle"] as const;
const actors = (count: number): OrbitActor[] => Array.from({ length: count }, (_, index) => ({
  id: `a${index}`, number: index + 1, state: states[index % 5], selected: index === count - 1,
}));

afterEach(() => vi.unstubAllGlobals());

describe("today's session scenes", () => {
  it("registers unique built-in scenes with a usable default and bounded pages", () => {
    expect(BUILTIN_SCENES.map(scene => scene.id)).toEqual(["orbit"]);
    expect(new Set(BUILTIN_SCENES.map(scene => scene.nameKey)).size).toBe(BUILTIN_SCENES.length);
    expect(ORBIT_MAX_ACTORS).toBe(12);
    for (const scene of BUILTIN_SCENES) {
      expect(Number.isInteger(scene.maxActors) && scene.maxActors >= 1 && scene.maxActors <= 60).toBe(true);
      expect(Object.keys(scene.colors).sort()).toEqual([...states].sort());
    }
    expect(resolveScene(DEFAULT_SCENE_ID).id).toBe("orbit");
  });

  it("falls back to the built-in scene for an unknown, removed or unreadable choice", () => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value); },
    });
    expect(readSceneId()).toBe("orbit");
    rememberScene("orbit");
    expect(readSceneId()).toBe("orbit");
    expect(resolveScene(readSceneId()).id).toBe("orbit");
    // A well-formed external id stays remembered; it resolves to the default until its list arrives.
    store.set("ginno-today-race-scene", JSON.stringify("pixel-town"));
    expect(readSceneId()).toBe("pixel-town");
    expect(resolveScene(readSceneId()).id).toBe("orbit");
    expect(resolveScene(undefined).id).toBe("orbit");
    const pixel = externalSceneDef({ id: "pixel-town", name: "像素小镇", version: "1.0.0", maxActors: 9, renderer: "canvas2d" as const }, "");
    expect(resolveScene("pixel-town", [pixel])).toBe(pixel);
    expect(resolveScene("orbit", [pixel]).id).toBe("orbit");
    for (const broken of ["{", "null", "42", '"orbit', '"ORBIT"', '"../x"', '"a b"']) {
      store.set("ginno-today-race-scene", broken);
      expect(readSceneId()).toBe("orbit");
    }
    vi.stubGlobal("localStorage", { getItem() { throw new Error("denied"); } });
    expect(readSceneId()).toBe("orbit");
    expect(() => rememberScene("orbit")).not.toThrow();
    vi.stubGlobal("localStorage", undefined);
    expect(readSceneId()).toBe("orbit");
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

  it("projects every spacecraft exactly once inside every viewport", () => {
    const system = createSystem(false);
    for (const [w, h] of [[320, 205], [960, 480], [1400, 300]]) {
      system.resize(w, h);
      for (const n of [0, 1, 5, 12]) {
        system.update(actors(n));
        for (const dt of [0, .033, .1]) {
          const ids: string[] = [];
          system.advance(dt, (id, x, y) => {
            ids.push(id);
            expect(x).toBeGreaterThan(0);
            expect(x).toBeLessThan(w);
            expect(y).toBeGreaterThan(0);
            expect(y).toBeLessThan(h);
          });
          expect(ids.sort()).toEqual(actors(n).map(a => a.id).sort());
        }
      }
    }
    system.dispose();
    expect(system.world.children).toHaveLength(0);
  });

  it("keeps parked ships still and pauses at the last simulated position", () => {
    const system = createSystem(false);
    system.resize(800, 400);
    system.update(actors(5));
    const sample = (dt: number) => {
      const points = new Map<string, number[]>();
      system.advance(dt, (id, x, y) => points.set(id, [x, y]));
      return points;
    };
    const start = sample(0), moved = sample(.1);
    expect(moved.get("a0")).not.toEqual(start.get("a0"));
    expect(moved.get("a1")).not.toEqual(start.get("a1"));
    for (const id of ["a2", "a3", "a4"]) expect(moved.get(id)).toEqual(start.get(id));
    expect(sample(0)).toEqual(moved);
    system.update([]);
    expect(sample(0).size).toBe(0);
    system.dispose();
  });

  it("separates flying and parked craft, preserving uniform spacing within a lane", () => {
    const ships = fleet(actors(12));
    const moving = ships.filter(s => s.speed > 0);
    expect(moving).toHaveLength(3);
    expect(moving[1].phase - moving[0].phase).toBeCloseTo(Math.PI * 2 / 3);
    expect(ships.filter(s => !s.speed).every(s => s.radius !== moving[0].radius)).toBe(true);
  });

  it("uses an independent WebGL cover with no 2D drawing callback", () => {
    expect(resolveScene("orbit").Thumbnail).toBeDefined();
    expect(resolveScene("orbit").drawThumbnail).toBeUndefined();
  });

  it("labels built-ins by message key and external scenes by their manifest name", () => {
    const key = (name: string) => `t:${name}`;
    expect(sceneLabel(resolveScene("orbit"), key)).toBe("t:scenes.orbit.name");
    // The cycling scene is no longer built in, so the name belongs to an installed plugin.
    expect(resolveScene("cycling").id).toBe("orbit");
    const pixel = externalSceneDef({ id: "pixel-town", name: "像素小镇", version: "1.0.0", maxActors: 9, renderer: "canvas2d" as const }, "");
    expect(sceneLabel(pixel, key)).toBe("像素小镇");
    expect(pixel.source).toBe("external");
    expect(pixel.trackKey).toBe("externalTrack");
    expect(pixel.maxActors).toBe(9);
  });

  it("draws an external scene's cover from the roster without running its code", () => {
    const pixel = externalSceneDef({ id: "pixel-town", name: "像素小镇", version: "1.0.0", maxActors: 9, renderer: "canvas2d" as const }, "throw new Error('must not run')");
    const context = { fillStyle: "", fillRect: vi.fn(), beginPath: vi.fn(), arc: vi.fn(), stroke: vi.fn(), fill: vi.fn(), lineWidth: 0 };
    const entries: SceneEntry[] = actors(14).map(({ id, state }) => ({ id, state }));
    pixel.drawThumbnail(context as unknown as CanvasRenderingContext2D, 260, 140, entries);
    expect(context.fillRect).toHaveBeenCalledTimes(1);
    expect(context.arc).toHaveBeenCalledTimes(9);
    expect(context.fill).toHaveBeenCalledTimes(9);
    for (const [x, y, radius] of context.arc.mock.calls as number[][]) {
      expect(x - radius).toBeGreaterThanOrEqual(0);
      expect(x + radius).toBeLessThanOrEqual(260);
      expect(y - radius).toBeGreaterThanOrEqual(0);
      expect(y + radius).toBeLessThanOrEqual(140);
    }
  });
});

describe("external scene code download", () => {
  it("keeps only well-formed, unique entries that do not shadow a built-in scene", () => {
    expect(parseSceneList(null)).toEqual([]);
    expect(parseSceneList({})).toEqual([]);
    expect(parseSceneList({ scenes: "x" })).toEqual([]);
    const valid = { id: "aquarium", name: "  生态鱼缸  ", version: "0.2.1", maxActors: 30 };
    const scene = parseSceneList({ scenes: [null, 7, valid] })[0];
    expect(scene).toEqual({ id: "aquarium", name: "生态鱼缸", version: "0.2.1", maxActors: 30, renderer: "canvas2d" });
    expect(Object.isFrozen(scene)).toBe(true);
    const dropped = [
      { ...valid, id: "Aquarium" }, { ...valid, id: "" }, { ...valid, id: "a b" }, { ...valid, id: "a".repeat(49) },
      { ...valid, id: "orbit" }, { ...valid, id: 3 },
      { ...valid, name: "   " }, { ...valid, name: "" }, { ...valid, name: "x".repeat(81) }, { ...valid, name: 1 },
      { ...valid, version: "1.0" }, { ...valid, version: "v1.0.0" }, { ...valid, version: 1 },
      { ...valid, maxActors: 0 }, { ...valid, maxActors: 61 }, { ...valid, maxActors: 12.5 }, { ...valid, maxActors: "3" },
    ];
    expect(parseSceneList({ scenes: dropped })).toEqual([]);
    expect(parseSceneList({ scenes: [valid, valid, { ...valid, id: "town" }] }).map(entry => entry.id)).toEqual(["aquarium", "town"]);
    // Protocol v2: a WebGL scene is accepted, an unknown renderer is not.
    expect(parseSceneList({ scenes: [{ ...valid, renderer: "webgl" }] })).toMatchObject([{ id: "aquarium", renderer: "webgl" }]);
    expect(parseSceneList({ scenes: [{ ...valid, renderer: "raytracer" }] })).toEqual([]);
  });
});

describe("external scene sandbox protocol", () => {
  const bitmap = () => ({ width: 10, close: vi.fn() });
  const frame = (positions: unknown, extra: Record<string, unknown> = {}) => ({ type: "frame", seq: 3, positions, bitmap: bitmap(), ...extra });

  it("rewrites exactly one default export, and leaves bundled v2 scenes to self.ginnoScene", () => {
    const code = "const a = 1;\nexport default function create() { return a }\n";
    expect(transformSceneCode(code)).toBe("const a = 1;\nconst __ginno_scene__ = function create() { return a }\n");
    expect(transformSceneCode("export default { render() {} }")).toBe("const __ginno_scene__ = { render() {} }");
    expect(transformSceneCode("\texport\tdefault\tcreate;")).toBe("\tconst __ginno_scene__ = create;");
    // Two default exports on one line cannot hide: both are counted.
    expect(() => transformSceneCode("export default a; export default b;")).toThrow(/more than one default export/);
    // A minifier rewrites `export default` to `export{x as default}`, so a v2 bundle carries none
    // and assigns the factory itself; the worker runtime then checks for self.ginnoScene.
    const bundled = "var createScene=()=>({render(){}});self.ginnoScene=createScene;";
    expect(transformSceneCode(bundled)).toBe(bundled);
    expect(transformSceneCode("")).toBe("");
    // Module syntax the transform does not understand is left in place: it is a
    // syntax error in a classic worker, which fails to load instead of running.
    const imported = transformSceneCode("import x from 'y';\nexport default x;");
    expect(imported).toContain("import x from 'y';");
    expect(WORKER_RUNTIME).toMatch(/typeof self\.ginnoScene === "function"/);
  });

  it("accepts only a frame that places every expected actor once, on the canvas, with a bitmap", () => {
    const good = frame([["a", 0, 400], ["b", 800, 0]]);
    expect([...(positionsOf(good, ["a", "b"], 800, 400) ?? [])].map(([id, at]) => [id, at.x, at.y])).toEqual([["a", 0, 400], ["b", 800, 0]]);
    expect(positionsOf(frame([]), [], 800, 400)?.size).toBe(0);
    expect(positionsOf(frame([], { bitmap: undefined }), [], 800, 400)).toBeNull();
    const both = ["a", "b"];
    const bad: [string, unknown, string[]][] = [
      ["not an object", null, both],
      ["another message type", { type: "ready", positions: [], bitmap: bitmap() }, both],
      ["no positions", { type: "frame", seq: 3, bitmap: bitmap() }, both],
      ["positions not an array", frame({ length: 0 }), both],
      ["one actor missing", frame([["a", 1, 1]]), both],
      ["one actor extra", frame([["a", 1, 1], ["b", 1, 1], ["c", 1, 1]]), both],
      ["an actor twice", frame([["a", 1, 1], ["a", 2, 2]]), both],
      ["an unknown actor", frame([["a", 1, 1], ["z", 1, 1]]), both],
      ["a numeric id", frame([["a", 1, 1], [2, 1, 1]]), both],
      ["a short entry", frame([["a", 1, 1], ["b", 1]]), both],
      ["a long entry", frame([["a", 1, 1], ["b", 1, 1, 1]]), both],
      ["a string coordinate", frame([["a", "1", 1], ["b", 1, 1]]), both],
      ["NaN", frame([["a", Number.NaN, 1], ["b", 1, 1]]), both],
      ["Infinity", frame([["a", 1, Number.POSITIVE_INFINITY], ["b", 1, 1]]), both],
      ["negative x", frame([["a", -1, 1], ["b", 1, 1]]), both],
      ["beyond the width", frame([["a", 800.5, 1], ["b", 1, 1]]), both],
      ["negative y", frame([["a", 1, -0.5], ["b", 1, 1]]), both],
      ["beyond the height", frame([["a", 1, 1], ["b", 1, 401]]), both],
      ["no bitmap", { type: "frame", seq: 3, positions: [] }, []],
      ["a bitmap-like object without close", frame([], { bitmap: { width: 10 } }), []],
      ["a frame for actors when none are expected", frame([["a", 1, 1]]), []],
    ];
    for (const [name, message, expected] of bad) expect(positionsOf(message, expected, 800, 400), name).toBeNull();
  });

  it("reads capability reports and bounded error text, and nothing else", () => {
    expect(capOf({ type: "cap", origin: "null", tauri: false, net: "blocked" })).toEqual({ origin: "null", tauri: false, net: "blocked" });
    expect(capOf({ type: "cap", origin: "http://127.0.0.1:8787", tauri: true, net: "open" })).toEqual({ origin: "http://127.0.0.1:8787", tauri: true, net: "open" });
    for (const bad of [null, "cap", { type: "ready" }, { type: "cap", origin: 1, tauri: false, net: "blocked" }, { type: "cap", origin: "null", tauri: "no", net: "blocked" }, { type: "cap", origin: "null", tauri: false, net: "anything" }]) {
      expect(capOf(bad)).toBeNull();
    }
    expect(errorTextOf({ type: "error", message: "boom" })).toBe("boom");
    expect(errorTextOf({ type: "error", message: "x".repeat(500) })).toHaveLength(200);
    expect(errorTextOf({ type: "error", message: 42 })).toBe("unknown error");
    expect(errorTextOf({ type: "error" })).toBe("unknown error");
    expect(errorTextOf({ type: "cap", message: "not an error" })).toBeNull();
    expect(errorTextOf(undefined)).toBeNull();
  });

  it("keeps the sandbox document's policy as strict as the design assumes", () => {
    // The policy is the enforced network boundary for the frame and its worker.
    expect(FRAME_DOCUMENT).toContain('http-equiv="Content-Security-Policy"');
    expect(FRAME_DOCUMENT).toMatch(/content="default-src 'none'; script-src 'unsafe-inline'; worker-src blob:"/);
    // Exactly one script tag: the boot code cannot terminate its own tag early.
    expect(FRAME_DOCUMENT.match(/<\/script/g)).toHaveLength(1);
    expect(FRAME_DOCUMENT.match(/<script/g)).toHaveLength(1);
    // The scene never runs in the frame, only in a worker the frame spawns.
    expect(WORKER_PRELUDE + WORKER_RUNTIME).not.toMatch(/\bimport\s*\(|eval\(|new Function\b/);
  });
});
