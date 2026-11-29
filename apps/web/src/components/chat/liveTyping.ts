import { TypingPace } from "./typingPace";

// Paint only the live tail. The full Markdown DOM stays selectable/searchable,
// and advancing the pen never re-runs Markdown, syntax highlighting or React.
function inkRange(name: string, root: Element) {
  const ink = CSS.highlights.get(name) ?? new Highlight();
  ink.priority = -1; // a user's selection and Find highlights take precedence
  const range = document.createRange();
  range.setStart(root, 0);
  range.collapse(true);
  ink.add(range);
  CSS.highlights.set(name, ink);
  return {
    range,
    remove() {
      ink.delete(range);
      if (!ink.size) CSS.highlights.delete(name);
    },
  };
}

type TextRun = { node: Text; start: number };

function readTail(root: HTMLElement, from: number) {
  const text = root.textContent ?? "";
  const nodes: TextRun[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let start = text.length;
  let node = walker.lastChild() as Text | null;
  while (node && (!nodes.length || start > from)) {
    if (node.parentElement?.closest("pre,table,button,svg,[aria-hidden='true']")) break;
    start -= node.length;
    if (node.length) nodes.push({ node, start });
    node = walker.previousNode() as Text | null;
  }
  return { text, nodes, start };
}

export function attachLiveTyping(root: HTMLElement, caret: HTMLElement, animateFirst: boolean) {
  if (!globalThis.CSS?.highlights || typeof Highlight === "undefined" || typeof Intl.Segmenter !== "function") return;
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  const pace = new TypingPace(new Intl.Segmenter(undefined, { granularity: "grapheme" }));
  const pending = inkRange("ginno-typing-pending", root);
  const soft = inkRange("ginno-typing-soft", root);
  const warm = inkRange("ginno-typing-warm", root);
  const point = document.createRange();
  let tail: ReturnType<typeof readTail> = { text: "", nodes: [], start: 0 };
  let strokes: { start: number; at: number }[] = [];
  let frame = 0;
  let suspended = false;

  function setPoint(range: Range, side: "setStart" | "setEnd", at: number) {
    const run = tail.nodes.find(item => item.start < at) ?? tail.nodes.at(-1);
    if (run) range[side](run.node, Math.min(run.node.length, Math.max(0, at - run.start)));
  }

  function clear() {
    cancelAnimationFrame(frame);
    frame = 0;
    strokes = [];
    pace.settle(tail.text);
    for (const { range } of [pending, soft, warm]) {
      range.setStart(root, 0);
      range.collapse(true);
    }
    caret.hidden = true;
  }

  function draw(now: number, moved: boolean) {
    const end = pace.visible;
    strokes = strokes.filter(stroke => now - stroke.at < 95);
    const dim = strokes.find(stroke => now - stroke.at < 42)?.start ?? end;
    setPoint(pending.range, "setStart", end);
    setPoint(pending.range, "setEnd", tail.text.length);
    setPoint(soft.range, "setStart", dim);
    setPoint(soft.range, "setEnd", end);
    setPoint(warm.range, "setStart", strokes[0]?.start ?? end);
    setPoint(warm.range, "setEnd", dim);
    if (moved) {
      setPoint(point, "setStart", end);
      point.collapse(true);
      const tip = point.getBoundingClientRect();
      const box = root.getBoundingClientRect();
      caret.hidden = !tip.height;
      caret.style.transform = `translate(${tip.left - box.left}px, ${tip.top - box.top + tip.height * 0.14}px)`;
      caret.style.height = `${tip.height * 0.72}px`;
    }
    if (!frame && (pace.pending || strokes.length)) frame = requestAnimationFrame(tick);
  }

  function tick(now: number) {
    frame = 0;
    const from = pace.visible;
    pace.advance(now);
    if (pace.visible > from) strokes.push({ start: from, at: now });
    draw(now, pace.visible !== from);
  }

  function update(animate: boolean) {
    if (motion.matches || document.hidden) {
      suspended = true;
      clear();
      return;
    }
    // A DOM update can precede the media/visibility change event. Text that
    // was already shown while motion was suspended must never disappear.
    const append = animate && !suspended;
    suspended = false;
    tail = readTail(root, strokes[0]?.start ?? pace.visible);
    if (!tail.nodes.length) { clear(); return; }
    const now = performance.now();
    const before = pace.visible;
    if (append && tail.text.startsWith(pace.text)) {
      pace.append(tail.text, now, tail.start);
      // A large burst skips its old prefix. Only soften the fresh edge.
      if (pace.visible > before && pace.visible - before < 16) strokes.push({ start: before, at: now });
    } else {
      strokes = [];
      pace.settle(tail.text);
    }
    draw(now, true);
  }

  const observer = new MutationObserver(() => update(true));
  // The caret is empty; moving it only changes attributes, which we do not observe.
  observer.observe(root, { characterData: true, childList: true, subtree: true });
  const reset = () => update(false);
  motion.addEventListener("change", reset);
  document.addEventListener("visibilitychange", reset);
  const resize = new ResizeObserver(() => {
    if (!motion.matches && !document.hidden && tail.nodes.length) draw(performance.now(), true);
  });
  resize.observe(root);
  update(animateFirst);
  return () => {
    observer.disconnect();
    motion.removeEventListener("change", reset);
    document.removeEventListener("visibilitychange", reset);
    resize.disconnect();
    clear();
    pending.remove(); soft.remove(); warm.remove();
  };
}
