// The clock advances in graphemes. Offsets exposed to DOM Ranges are UTF-16.
// Ordinary packets use one stop per grapheme. Group unusually large packets
// to catch up in the same time budget, and skip the old prefix of a full resync.
const MAX_STOPS = 160;
const MAX_TAIL = 1024;
const BASE_RATE = 24; // graphemes/second
const RESPONSE_MS = 120;

export class TypingPace {
  visible = 0;
  text = "";
  private stops: number[] = [];
  private rate = BASE_RATE;
  private credit = 0;
  private lastFrame = 0;
  private lastAdvance = -Infinity;

  constructor(private readonly segmenter: Intl.Segmenter) {}

  get pending() { return this.stops.length; }

  settle(text: string) {
    this.text = text;
    this.visible = text.length;
    this.stops = [];
    this.rate = BASE_RATE;
    this.credit = 0;
    this.lastAdvance = -Infinity;
  }

  append(text: string, now: number, floor = 0) {
    if (!text.startsWith(this.text)) { this.settle(text); return; }
    const wasIdle = !this.pending;
    this.text = text;
    // Include any new combining mark or ZWJ continuation in the previously
    // visible character, even when its code points arrived in different frames.
    const glyphs = this.segmenter.segment(text);
    const endOfGlyph = (at: number) => {
      const glyph = glyphs.containing(at)!;
      return glyph.index + glyph.segment.length;
    };
    const boundary = Math.max(this.visible, floor, text.length - MAX_TAIL);
    this.visible = boundary ? endOfGlyph(boundary - 1) : 0;
    if (wasIdle) {
      this.lastFrame = now;
      this.credit = 0;
      if (now - this.lastAdvance >= 100 && this.visible < text.length) {
        this.rate = BASE_RATE;
        this.visible = endOfGlyph(this.visible); // show the first glyph immediately
        this.lastAdvance = now;
      }
    }
    this.stops = [];
    const stride = Math.max(1, Math.ceil((text.length - this.visible) / MAX_STOPS));
    for (let offset = this.visible; offset < text.length;) {
      offset = endOfGlyph(Math.min(offset + stride, text.length) - 1);
      this.stops.push(offset);
    }
  }

  advance(now: number) {
    if (!this.pending) return;
    const ms = Math.min(64, Math.max(0, now - this.lastFrame));
    this.lastFrame = now;
    const target = BASE_RATE + this.pending * 6;
    // Ease velocity towards the backlog-dependent rate, carrying fractional
    // characters between frames so 120 Hz and 60 Hz have the same cadence.
    const before = this.rate;
    this.rate += (target - this.rate) * -Math.expm1(-ms / RESPONSE_MS);
    this.credit += (before + this.rate) * 0.5 * ms / 1000;
    const count = Math.min(this.pending, Math.floor(this.credit));
    if (count) {
      this.visible = this.stops[count - 1];
      this.stops.splice(0, count);
      this.credit -= count;
      this.lastAdvance = now;
    }
  }
}
