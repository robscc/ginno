import { describe, expect, it } from "vitest";
import type { ChatMsg } from "../streamCore";
import { isSpawnOnlyRow } from "./spawnRows";

const spawn = { kind: "subagent_spawn", sessionId: "s1", goal: "g" } as const;
const text = { kind: "text", text: "hi" } as const;

describe("spawn-only row filter", () => {
  it("hides system rows made only of spawn blocks", () => {
    const row: ChatMsg = { role: "system", id: "s", blocks: [spawn] };
    expect(isSpawnOnlyRow(row)).toBe(true);
  });

  it("keeps empty system rows visible", () => {
    const row: ChatMsg = { role: "system", id: "e", blocks: [] };
    expect(isSpawnOnlyRow(row)).toBe(false);
  });

  it("keeps mixed system rows and other roles visible", () => {
    expect(isSpawnOnlyRow({ role: "system", id: "m", blocks: [spawn, text] })).toBe(false);
    expect(isSpawnOnlyRow({ role: "assistant", id: "a", blocks: [] })).toBe(false);
    expect(isSpawnOnlyRow({ role: "user", id: "u", blocks: [text] })).toBe(false);
  });
});
