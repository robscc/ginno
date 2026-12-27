import { useCallback, useEffect, useLayoutEffect, useRef, useState, type PointerEvent } from "react";

const MIN = 0.25;
const MAX = 8;
const STEP = 1.25;
const FIT = { scale: 1, x: 0, y: 0 };
type Point = { x: number; y: number };

function clampOffset(value: number, image: number, viewport: number) {
  const limit = Math.max(0, (image - viewport) / 2);
  return Math.min(limit, Math.max(-limit, value));
}

/** Scale relative to the fitted image. Offsets are in viewport pixels. */
export function useLightboxZoom(index: number, url?: string) {
  const dialog = useRef<HTMLDivElement>(null);
  const viewport = useRef<HTMLDivElement>(null);
  const image = useRef<HTMLImageElement>(null);
  const pointers = useRef(new Map<number, Point>());
  const [view, setView] = useState(FIT);

  const reset = useCallback(() => {
    pointers.current.clear();
    setView(FIT);
  }, []);
  useLayoutEffect(reset, [index, url, reset]);

  // Keep the point under the pointer stationary unless an image edge is reached.
  // offsetWidth/Height exclude the CSS transform, so repeated zooms don't drift.
  const move = useCallback((factor: number, anchor?: Point, dx = 0, dy = 0) => {
    const rect = viewport.current?.getBoundingClientRect();
    const img = image.current;
    if (!rect || !img) return;
    const width = img.offsetWidth, height = img.offsetHeight;
    const ax = anchor ? anchor.x - rect.left - rect.width / 2 : 0;
    const ay = anchor ? anchor.y - rect.top - rect.height / 2 : 0;
    setView(prev => {
      const scale = Math.min(MAX, Math.max(MIN, prev.scale * factor));
      const ratio = scale / prev.scale;
      const x = clampOffset(ax + (prev.x - ax) * ratio + dx, width * scale, rect.width);
      const y = clampOffset(ay + (prev.y - ay) * ratio + dy, height * scale, rect.height);
      return scale === prev.scale && x === prev.x && y === prev.y ? prev : { scale, x, y };
    });
  }, []);

  const zoomIn = useCallback(() => move(STEP), [move]);
  const zoomOut = useCallback(() => move(1 / STEP), [move]);

  useEffect(() => {
    const root = dialog.current, el = viewport.current;
    if (!root || !el || !image.current) return;
    // React's wheel handler is passive. Consume scrolling here so the transcript stays put.
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      if (!e.deltaY || !el.contains(e.target as Node)) return;
      const delta = e.deltaMode === 0 ? e.deltaY / 100 : Math.sign(e.deltaY);
      move(STEP ** -Math.max(-1, Math.min(1, delta)), { x: e.clientX, y: e.clientY });
    };
    root.addEventListener("wheel", wheel, { passive: false });
    const observer = new ResizeObserver(() => move(1));
    observer.observe(el);
    observer.observe(image.current);
    return () => {
      root.removeEventListener("wheel", wheel);
      observer.disconnect();
    };
  }, [move]);

  const onPointerDown = (e: PointerEvent<HTMLImageElement>) => {
    if (e.button !== 0 || pointers.current.size >= 2) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
  };
  const onPointerMove = (e: PointerEvent<HTMLImageElement>) => {
    const points = pointers.current;
    const prev = points.get(e.pointerId);
    if (!prev) return;
    const dx = e.clientX - prev.x, dy = e.clientY - prev.y;
    const next = { x: e.clientX, y: e.clientY };
    points.set(e.pointerId, next);
    if (points.size === 1) {
      move(1, undefined, dx, dy);
      return;
    }
    // For a pinch, zoom about the old midpoint and follow the new midpoint.
    const [a, b] = Array.from(points.values());
    const other = next === a ? b : a;
    const before = Math.hypot(prev.x - other.x, prev.y - other.y);
    const after = Math.hypot(e.clientX - other.x, e.clientY - other.y);
    if (before > 0) {
      move(after / before, { x: (prev.x + other.x) / 2, y: (prev.y + other.y) / 2 }, dx / 2, dy / 2);
    }
  };
  const release = (e: PointerEvent<HTMLImageElement>) => { pointers.current.delete(e.pointerId); };

  return {
    dialog, viewport, image, reset, move, view, zoomIn, zoomOut,
    atMin: view.scale <= MIN, atMax: view.scale >= MAX,
    gestures: {
      onPointerDown, onPointerMove, onPointerUp: release, onPointerCancel: release,
      onLostPointerCapture: release,
    },
  };
}
