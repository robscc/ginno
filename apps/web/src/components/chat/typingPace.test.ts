import { describe, expect, it } from "vitest";
import { TypingPace } from "./typingPace";

const graphemes = new Intl.Segmenter(undefined, { granularity: "grapheme" });

describe("live typing pace", () => {
  it("shows the first glyph immediately and eases into a burst", () => {
    const clock = new TypingPace(graphemes);
    const text = "字".repeat(120);
    clock.append(text, 0);
    expect(clock.visible).toBe(1);
    const samples = [clock.visible];
    for (let ms = 16; ms <= 960; ms += 16) {
      clock.advance(ms);
      if (ms % 48 === 0) samples.push(clock.visible);
    }
    expect(samples[2] - samples[1]).toBeGreaterThan(samples[1] - samples[0]);
    expect(samples).toEqual([...samples].sort((a, b) => a - b));
    expect(clock.visible).toBe(text.length);
    expect(clock.pending).toBe(0);
  });

  it("paces by elapsed time across refresh rates", () => {
    function after200ms(hz: number) {
      const clock = new TypingPace(graphemes);
      clock.append("字".repeat(120), 0);
      for (let frame = 1; frame <= hz / 5; frame++) clock.advance(frame * 1000 / hz);
      return clock.visible;
    }
    expect(Math.abs(after200ms(60) - after200ms(120))).toBeLessThanOrEqual(2);
  });

  it("keeps emoji, flags and combining marks intact across appends", () => {
    const clock = new TypingPace(graphemes);
    clock.append("👩", 0);
    const text = "👩‍💻🇨🇳e\u0301你好";
    clock.append(text, 1);
    const ends = Array.from(graphemes.segment(text), g => g.index + g.segment.length);
    expect(clock.visible).toBe("👩‍💻".length);
    for (let ms = 8; ms < 500; ms += 8) {
      clock.advance(ms);
      expect(ends).toContain(clock.visible);
    }
    expect(clock.visible).toBe(text.length);
  });

  it("bounds catch-up and displays corrections and settled snapshots immediately", () => {
    const clock = new TypingPace(graphemes);
    clock.append("字".repeat(600), 0);
    expect(clock.visible).toBe(1);
    expect(clock.pending).toBeLessThanOrEqual(160);
    clock.append("字".repeat(10_000), 16);
    expect(clock.pending).toBeLessThanOrEqual(160);
    clock.append("重连后校正的正文", 10);
    expect(clock.visible).toBe(clock.text.length);
    clock.append(`${clock.text}新增文字`, 20);
    clock.settle(clock.text);
    expect(clock.pending).toBe(0);
    expect(clock.visible).toBe(clock.text.length);
  });
});
