import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { FileTypeIcon, fileIconSrc } from "./FileTypeIcon";

// Next exports static image metadata, while Vite normally returns a URL.
vi.mock("@/assets/fileicons/markdown.svg", () => ({
  default: { src: "/_next/static/media/markdown.123.svg", width: 32, height: 32 },
}));

describe("attachment icons", () => {
  it("renders the URL from Next static image metadata", () => {
    const html = renderToStaticMarkup(<FileTypeIcon name="报告.MD" kind="text" />);
    expect(html).toContain('src="/_next/static/media/markdown.123.svg"');
  });

  it.each([
    ["a.pdf", "pdf"], ["a.docx", "word"], ["a.xlsx", "excel"], ["a.pptx", "powerpoint"],
    ["a.py", "python"], ["a.zip", "zip"], ["a.png", "image"], ["a.mp3", "audio"], ["a.mp4", "video"],
  ])("selects the icon by extension for %s without registry metadata", (name, icon) => {
    expect(fileIconSrc(name, undefined)).toContain(`/${icon}.svg`);
  });

  it("falls back to kind, then an inline document icon", () => {
    expect(fileIconSrc("no-extension", "image")).toContain("/image.svg");
    expect(renderToStaticMarkup(<FileTypeIcon name="unknown.bin" />)).toContain("<svg");
  });
});
