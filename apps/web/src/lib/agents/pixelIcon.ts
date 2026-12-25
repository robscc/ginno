// Store an 8×8 monochrome glyph in the existing portable icon name field.
export const blankIcon = "pixel-0000000000000000";

export function isPixelIcon(name?: string | null): name is `pixel-${string}` {
  return !!name && /^pixel-[0-9a-f]{16}$/.test(name);
}

export function pixelAt(icon: string, index: number) {
  return !!(parseInt(icon[6 + (index >> 2)], 16) & (8 >> (index % 4)));
}

export function paintPixel(icon: string, index: number, on: boolean) {
  if (pixelAt(icon, index) === on) return icon;
  const offset = 6 + (index >> 2);
  const next = parseInt(icon[offset], 16) ^ (8 >> (index % 4));
  return icon.slice(0, offset) + next.toString(16) + icon.slice(offset + 1);
}

// Existing names stay round-trippable. Even a gradient pixel icon fits in 32 characters.
export function iconDesign(icon: string) {
  return { gradient: icon.startsWith("gradient-"), glyph: icon.replace(/^gradient-/, "") || "duck" };
}
export function styledIcon(glyph: string, gradient: boolean) {
  return gradient ? `gradient-${glyph}` : glyph;
}
