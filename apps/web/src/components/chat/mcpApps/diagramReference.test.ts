import { describe, expect, it } from "vitest";
import { diagramFile, needsDraftChoice, shortCopy } from "./diagramReference";
import { localDiagram } from "./workspace";

const a = localDiagram("s", "abcdef0123", "a.drawio", 2);
const b = localDiagram("s", "abcdef1123", "a.drawio");
const next = localDiagram("s", a.instanceId!, "a.drawio");

describe("diagram drafts", () => {
  it("extends colliding short IDs without using them for resolution", () => {
    expect(shortCopy(a.instanceId!, [a, b])).toBe("#abcdef0");
    expect(shortCopy(b.instanceId!, [a, b])).toBe("#abcdef1");
    const entry = { id: a.instanceId!, session_id: "s", name: "a.drawio", path: "a.drawio", kind: "text", diagram_mtime: 23 };
    expect(diagramFile([entry], "s", entry.id)?.mtime).toBe(23);
    expect(diagramFile([entry], "s", b.instanceId!)).toBeNull();
    expect(diagramFile([entry], "other", entry.id)).toBeNull();
    expect(diagramFile([{ ...entry, stale: true }], "s", entry.id)).toBeNull();
    expect(diagramFile([{ ...entry, diagram_mtime: null }], "s", entry.id)).toBeNull();
  });
  it("guards changed references, leaving plain chat and empty drafts alone", () => {
    expect(needsDraftChoice(a, b, true)).toBe(true);
    expect(needsDraftChoice(a, next, true)).toBe(true);
    expect(needsDraftChoice(a, a, true)).toBe(false);
    expect(needsDraftChoice(a, next, false)).toBe(false);
    expect(needsDraftChoice(a, undefined, true)).toBe(false);
    expect(needsDraftChoice(a, b, true, true)).toBe(false);
  });
});
