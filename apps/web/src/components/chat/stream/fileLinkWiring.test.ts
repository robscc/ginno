/** Source assertions for file links in read-only surfaces (node has no DOM;
 *  see TasksOverviewPanel.test.tsx). The real click is covered by the packaged
 *  UI case in tests/e2e/test_packaged_ui_settings_schedule.py. */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const read = (relative: string) =>
  readFileSync(fileURLToPath(new URL(relative, import.meta.url)), "utf8");

const VIEWS = [
  "../ScheduleRunView.tsx",
  "../../pin/PinStream.tsx",
  "../../workflow/studio/DevSessionDrawer.tsx",
];

describe("file links in read-only surfaces", () => {
  it.each(VIEWS)("%s opens file links in the preview modal", (file) => {
    const source = read(file);
    expect(source).toMatch(/useFileLinkPreview\(/);
    // Every message renderer in the view is wired, not just the first one.
    const renderers = source.match(/<InnerBlocks\b|<AssistantBubble\b/g) ?? [];
    const wired = source.match(/onFileLink=\{onFileLink\}\s+fileLinkMode="preview"/g) ?? [];
    expect(wired.length, source).toBe(renderers.length);
    expect(wired.length).toBeGreaterThan(0);
  });

  it("names the preview as the destination in the tooltip", () => {
    const markdown = read("../Markdown.tsx");
    expect(markdown).toMatch(/fileLinkMode === "preview" \? "markdown\.openFilePreview" : "markdown\.openFileLink"/);
  });

  it("shares the ref chip's registration and failure classification", () => {
    expect(read("../blocks.tsx")).toMatch(/registerFileForPreview\(sid, refId, name\)/);
    expect(read("../blocks.tsx")).not.toMatch(/ensureFileRegistered\(/);
  });
});
