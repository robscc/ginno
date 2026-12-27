import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { grantFor, isRemembered, setRemembered } from "./appGrants";

const ui = { server: "launchboard", resourceUri: "ui://launchboard/board.html", tool: "show_board",
  html: "<html>demo</html>", appVersion: "a".repeat(64), sourceVersion: "b".repeat(64) };
const saved = new Map<string, string>();

beforeEach(() => {
  saved.clear();
  vi.stubGlobal("window", new EventTarget());
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => saved.get(key) ?? null,
    setItem: (key: string, value: string) => saved.set(key, value),
    removeItem: (key: string) => saved.delete(key),
  });
});
afterEach(() => vi.unstubAllGlobals());

describe("MCP App command approval", () => {
  it("covers all tools from the same application until revoked", () => {
    const grant = grantFor(ui);
    expect(isRemembered(grant)).toBe(false);
    expect(setRemembered(grant, true)).toBe(true);
    for (const tool of ["show_board", "move_task", "later_added_tool"]) {
      expect(isRemembered(grantFor({ ...ui, tool }))).toBe(true);
    }
    expect(saved.size).toBe(1);
    expect(setRemembered(grantFor({ ...ui, tool: "other" }), false)).toBe(true);
    expect(isRemembered(grant)).toBe(false);
  });
  it("does not transfer across servers, resources, or replaced content", () => {
    setRemembered(grantFor(ui), true);
    for (const delta of [{ server: "other" }, { resourceUri: "ui://other/app" },
      { sourceVersion: "c".repeat(64) }, { appVersion: "d".repeat(64) },
      { resourceUri: undefined }, { appVersion: undefined }, { sourceVersion: "" }]) {
      expect(isRemembered(grantFor({ ...ui, ...delta }))).toBe(false);
    }
    const replacement = grantFor({ ...ui, appVersion: "d".repeat(64) });
    setRemembered(replacement, true);
    setRemembered(grantFor(ui), false);
    expect(isRemembered(replacement)).toBe(true);
  });
  it("falls back to confirmation on storage errors and invalid values", () => {
    const grant = grantFor(ui)!;
    saved.set(grant.key, "true");
    expect(isRemembered(grant)).toBe(false);
    vi.stubGlobal("localStorage", undefined);
    expect(isRemembered(grant)).toBe(false);
    expect(setRemembered(grant, true)).toBe(false);
  });
});
