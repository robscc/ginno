import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { AgentIcon } from "@/components/icons";
import { buildSavePayload, identityDraftOf } from "@/lib/agents/agentDirectory";
import { blankIcon, iconDesign, isPixelIcon, paintPixel, pixelAt, styledIcon } from "@/lib/agents/pixelIcon";
import type { AgentConfig } from "@/lib/types";
import { glyphs } from "./IconDesigner";

describe("agent icon studio", () => {
  it("all 36 library names resolve to distinct icons, preserving the legacy duck fallback", () => {
    const icons = glyphs.map(name => renderToStaticMarkup(<AgentIcon name={name} />));
    expect(new Set(icons).size).toBe(36);
    expect(icons.join("")).not.toContain("data-agent-duck");
    expect(renderToStaticMarkup(<AgentIcon name="unknown" />)).toContain("data-agent-duck");
  });

  it("all pixel positions paint and erase independently", () => {
    let pixels = blankIcon;
    for (let i = 0; i < 64; ++i) {
      expect(pixelAt(pixels, i)).toBe(false);
      pixels = paintPixel(pixels, i, true);
      expect(pixelAt(pixels, i)).toBe(true);
      expect(paintPixel(pixels, i, true)).toBe(pixels);
    }
    expect(pixels).toBe("pixel-ffffffffffffffff");
    for (let i = 63; i >= 0; --i) pixels = paintPixel(pixels, i, false);
    expect(pixels).toBe(blankIcon);
    expect(isPixelIcon("pixel-fffffffffffffffg")).toBe(false);
  });

  it("persists gradient and V1 pixels through the normal revisioned payload without pinning a seed provider", () => {
    const agent = { id: "dev", revision: 5, name: "Dev", provider: "custom", provider_explicit: false } as AgentConfig;
    const glyph = paintPixel(paintPixel(blankIcon, 0, true), 63, true);
    for (const gradient of [false, true]) {
      const icon = styledIcon(glyph, gradient);
      const identity = { ...identityDraftOf(agent), icon, color: "cyan" };
      const payload = buildSavePayload({ agent, identity, subTypes: null, subDraft: {}, tools: [], connectorsDeny: [] });
      expect(payload).toMatchObject({ icon, color: "cyan", expected_revision: 5 });
      expect(payload).not.toHaveProperty("provider");
      expect(iconDesign(icon)).toEqual({ glyph, gradient });
      expect(icon.length).toBeLessThanOrEqual(32);
      const html = renderToStaticMarkup(<AgentIcon name={icon} />);
      expect(html.match(/<rect /g)).toHaveLength(2);
      expect(html.includes("linear-gradient")).toBe(gradient);
    }
  });
});
