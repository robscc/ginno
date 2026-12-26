"use client";

import { useCallback, useEffect, useRef, useState } from "react";

function clamp(v: number, min: number, max: number) {
  return Math.min(max, Math.max(min, v));
}

/**
 * Persisted panel width, namespaced in localStorage (e.g. "ginno:studio-rail-w").
 * Starts at defaultWidth so SSR and the first client render agree — the stored
 * value is read after mount (avoids a hydration mismatch on the inline style)
 * and every write is clamped to [min, max]. When storage is unavailable
 * (private mode, blocked site data) the value simply degrades to in-memory.
 *
 * `max` may be a number or a getter `() => number`, evaluated lazily at read /
 * clamp time. The getter form lets a panel that can grow with the window (e.g.
 * the code tab, capped at min(50vw, 1100px)) resolve its ceiling per drag
 * without the caller threading window listeners. Callers that pass a plain
 * number are unaffected.
 */
export function usePanelWidth(
  storageKey: string,
  defaultWidth: number,
  min: number,
  max: number | (() => number),
): [number, (v: number | ((prev: number) => number)) => void] {
  const [width, setWidth] = useState(defaultWidth);

  // Mirror `max` into a ref and read it lazily. An inline getter changes
  // identity every render; depending on it directly would re-run the hydrate
  // effect below on each render and clobber an in-progress drag.
  const maxRef = useRef(max);
  maxRef.current = max;
  const readMax = useCallback(() => {
    const m = maxRef.current;
    return typeof m === "function" ? m() : m;
  }, []);

  // Read the stored value once it's safe to touch localStorage (client only).
  useEffect(() => {
    try {
      const raw = window.localStorage.getItem(storageKey);
      if (raw != null) {
        const n = Number(raw);
        if (Number.isFinite(n)) setWidth(clamp(n, min, readMax()));
      }
    } catch {
      // storage unavailable: keep the default
    }
  }, [storageKey, min, readMax]);

  // Accepts an updater so drag handlers never apply a delta onto a stale
  // width when two pointermove events land in one batch. The persist inside
  // the updater is idempotent (same key, same value on StrictMode re-runs).
  const set = useCallback(
    (v: number | ((prev: number) => number)) => {
      setWidth((prev) => {
        const next = clamp(typeof v === "function" ? v(prev) : v, min, readMax());
        try {
          window.localStorage.setItem(storageKey, String(next));
        } catch {
          // private mode / blocked storage: in-memory only
        }
        return next;
      });
    },
    [storageKey, min, readMax],
  );

  return [width, set];
}

type PanelResizerProps = {
  /** "vertical" = a vertical strip dragged horizontally (adjusts a column). */
  orientation?: "vertical" | "horizontal";
  /** Delta in px since the last move (or the keyboard step, ±16). */
  onDrag: (d: number) => void;
  /** Pointer drag started (not fired for keyboard steps). */
  onDragStart?: () => void;
  /** Pointer drag finished normally (pointerup / lost capture): commit here. */
  onDragEnd?: () => void;
  /** Pointer drag aborted (pointercancel / unmount): discard the preview. */
  onDragCancel?: () => void;
  /** Double-click: restore the panel's default width. */
  onReset?: () => void;
  ariaLabel: string;
  /** Extra classes on the handle root, e.g. "hidden xl:block" so the handle
      follows the same breakpoint that controls its panel's existence. */
  className?: string;
};

/**
 * A thin draggable edge between panels. Transparent at rest, a violet line on
 * hover/drag; pointer-captured so fast drags never escape the handle, and
 * keyboard-adjustable (Arrow keys, ±16px) as a focusable separator.
 */
export function PanelResizer({
  orientation = "vertical",
  onDrag,
  onDragStart,
  onDragEnd,
  onDragCancel,
  onReset,
  ariaLabel,
  className,
}: PanelResizerProps) {
  const vertical = orientation === "vertical";
  const [dragging, setDragging] = useState(false);
  const active = useRef(false);
  const pointerId = useRef<number | null>(null);
  const lastPos = useRef(0);
  const releaseBodyLock = useRef<() => void>(() => {});
  // The unmount cleanup runs once; read the latest callback through a ref so it
  // never captures a stale closure from the first render.
  const cancelRef = useRef(onDragCancel);
  cancelRef.current = onDragCancel;

  // If the handle unmounts mid-drag (panel hidden by a breakpoint change, or
  // the right panel switching tabs), release the body-level select/cursor lock
  // and discard the preview instead of leaving the page locked.
  useEffect(() => {
    return () => {
      if (!active.current) return;
      active.current = false;
      pointerId.current = null;
      releaseBodyLock.current();
      releaseBodyLock.current = () => {};
      cancelRef.current?.();
    };
  }, []);

  const beginDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    // Only the primary button (or touch/pen contact) starts a drag.
    if (e.button !== 0) return;
    // Never let a handle drag reach the canvas / panels underneath.
    e.stopPropagation();
    e.preventDefault();
    if (active.current) return;
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // Synthetic events / detached nodes may not support capture; the
      // element still receives moves while the pointer stays over it.
    }
    pointerId.current = e.pointerId;
    active.current = true;
    lastPos.current = vertical ? e.clientX : e.clientY;
    setDragging(true);
    // Lock the page against text selection and stray cursors while dragging;
    // restored (to whatever it was) when the drag ends or the handle unmounts.
    document.body.classList.add("select-none");
    const prevCursor = document.body.style.cursor;
    document.body.style.cursor = vertical ? "col-resize" : "row-resize";
    let released = false;
    releaseBodyLock.current = () => {
      if (released) return;
      released = true;
      document.body.classList.remove("select-none");
      document.body.style.cursor = prevCursor;
    };
    onDragStart?.();
  };

  const moveDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!active.current) return;
    if (pointerId.current != null && e.pointerId !== pointerId.current) return;
    const pos = vertical ? e.clientX : e.clientY;
    const d = pos - lastPos.current;
    lastPos.current = pos;
    if (d !== 0) onDrag(d);
  };

  const finishDrag = (e: React.PointerEvent<HTMLDivElement>, commit: boolean) => {
    if (!active.current) return;
    if (pointerId.current != null && e.pointerId !== pointerId.current) return;
    active.current = false;
    const pid = pointerId.current;
    pointerId.current = null;
    setDragging(false);
    releaseBodyLock.current();
    releaseBodyLock.current = () => {};
    try {
      if (pid != null && e.currentTarget.hasPointerCapture?.(pid)) {
        e.currentTarget.releasePointerCapture(pid);
      }
    } catch {
      // capture already released (e.g. pointercancel)
    }
    if (commit) onDragEnd?.();
    else onDragCancel?.();
  };

  const endDrag = (e: React.PointerEvent<HTMLDivElement>) => finishDrag(e, true);
  const cancelDrag = (e: React.PointerEvent<HTMLDivElement>) => finishDrag(e, false);
  // Capture can be lost without a pointerup (window blur, element removed by
  // the browser). Treat it as the end of the drag so the panel commits its
  // final width and the body lock is released. releasePointerCapture inside
  // finishDrag fires this too, but active is already false by then.
  const lostCapture = (e: React.PointerEvent<HTMLDivElement>) => finishDrag(e, true);

  const onKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const step = 16;
    let d = 0;
    if (vertical) {
      if (e.key === "ArrowLeft") d = -step;
      else if (e.key === "ArrowRight") d = step;
    } else {
      if (e.key === "ArrowUp") d = -step;
      else if (e.key === "ArrowDown") d = step;
    }
    if (d !== 0) {
      e.preventDefault();
      onDrag(d);
    }
  };

  return (
    <div
      role="separator"
      aria-orientation={orientation}
      aria-label={ariaLabel}
      tabIndex={0}
      onPointerDown={beginDrag}
      onPointerMove={moveDrag}
      onPointerUp={endDrag}
      onPointerCancel={cancelDrag}
      onLostPointerCapture={lostCapture}
      onKeyDown={onKeyDown}
      onDoubleClick={onReset}
      className={`group relative shrink-0 touch-none outline-none focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-violet/60 ${
        vertical ? "w-2.5 cursor-col-resize" : "h-2.5 cursor-row-resize"
      } ${dragging ? "bg-violet/10" : ""} ${className ?? ""}`}
    >
      {/* Always-visible affordance (2026-09-26: a fully invisible handle read
          as "not draggable"): a faint line at rest, violet on hover/drag. */}
      <span
        aria-hidden
        className={`pointer-events-none absolute rounded-full transition-colors ${
          vertical ? "inset-y-1 left-1/2 w-0.5 -translate-x-1/2" : "inset-x-1 top-1/2 h-0.5 -translate-y-1/2"
        } ${dragging ? "bg-violet" : "bg-line2 group-hover:bg-violet/60"}`}
      />
      {/* Center grip dots: the universal "drag me" cue, visible at rest. */}
      <span
        aria-hidden
        className={`pointer-events-none absolute flex items-center justify-center gap-[2px] rounded-full bg-card2/80 px-[3px] py-[5px] text-faint opacity-100 transition-opacity group-hover:opacity-0 ${
          vertical
            ? "left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 flex-col"
            : "left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2"
        } ${dragging ? "opacity-0" : ""}`}
      >
        {vertical ? (
          <>
            <i className="block h-1 w-1 rounded-full bg-current" />
            <i className="block h-1 w-1 rounded-full bg-current" />
            <i className="block h-1 w-1 rounded-full bg-current" />
          </>
        ) : (
          <>
            <i className="block h-1 w-1 rounded-full bg-current" />
            <i className="block h-1 w-1 rounded-full bg-current" />
            <i className="block h-1 w-1 rounded-full bg-current" />
          </>
        )}
      </span>
    </div>
  );
}
