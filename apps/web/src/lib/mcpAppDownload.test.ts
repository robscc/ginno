import { describe, expect, it } from "vitest";
import { appDownload } from "./mcpAppDownload";

const raw = { uri: "file:///diagram.drawio", text: "<mxfile/>", mimeType: "application/vnd.jgraph.mxfile" };
const payload = (resource: unknown) => ({ contents: [{ type: "resource", resource }] });

describe("draw.io session downloads", () => {
  it("uses the inline bytes and a filename only", async () => {
    const file = appDownload(payload(raw));
    expect(file?.name).toBe("diagram.drawio");
    expect(await file?.text()).toBe(raw.text);
    expect(appDownload(payload({ uri: "file:///selection.drawio.svg", text: "<svg/>", mimeType: "image/svg+xml" }))?.name)
      .toBe("selection.drawio.svg");
  });
  it("rejects paths, ambiguous resources and mismatched or oversized content", () => {
    for (const uri of ["file:///../x.drawio", "https://example.org/x.drawio", "file:///x.drawio.html", "file:///x%2Fy.drawio"]) {
      expect(appDownload(payload({ ...raw, uri }))).toBeUndefined();
    }
    expect(appDownload(payload({ ...raw, text: "画".repeat(3_000_000) }))).toBeUndefined();
    expect(appDownload(payload({ ...raw, mimeType: "text/html" }))).toBeUndefined();
    expect(appDownload(payload({ ...raw, blob: "AAAA" }))).toBeUndefined();
    expect(appDownload({ contents: [...payload(raw).contents, ...payload(raw).contents] })).toBeUndefined();
  });
});
