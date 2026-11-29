"use client";

import { useLayoutEffect, useRef, type HTMLAttributes, type RefObject } from "react";
import { createPortal } from "react-dom";

const EDGE = 10;
const GAP = 7;
const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(value, max));

interface Props extends HTMLAttributes<HTMLDivElement> {
  anchor: RefObject<HTMLElement>;
  panelRef?: RefObject<HTMLDivElement>;
  prefer: "above" | "below";
  width: number;
  height: number;
  bottomSheet?: boolean;
  onAnchorHidden: () => void;
}

/** A viewport-positioned surface that cannot change any ancestor's scroll size. */
export function FloatingPane({
  anchor, panelRef, prefer, width, height, bottomSheet = false, onAnchorHidden,
  className, ...props
}: Props) {
  const ownRef = useRef<HTMLDivElement>(null);
  const pane = panelRef ?? ownRef;
  useLayoutEffect(() => {
    const target = anchor.current;
    const panel = pane.current;
    if (!target || !panel) return;
    const viewport = window.visualViewport;
    let frame = 0;
    const place = () => {
      frame = 0;
      if (!target.isConnected || !target.getClientRects().length) {
        onAnchorHidden();
        return;
      }
      const bounds = target.getBoundingClientRect();
      const left = viewport?.offsetLeft ?? 0;
      const top = viewport?.offsetTop ?? 0;
      const right = left + (viewport?.width ?? window.innerWidth);
      const bottom = top + (viewport?.height ?? window.innerHeight);
      if (bounds.bottom <= top || bounds.top >= bottom) {
        onAnchorHidden();
        return;
      }
      const sheet = bottomSheet && right - left <= 700;
      panel.dataset.placement = sheet ? "bottom" : prefer;
      if (sheet) {
        panel.style.width = `${right - left}px`;
        panel.style.maxHeight = `${Math.min(height, (bottom - top) * 0.8)}px`;
        panel.style.left = `${left}px`;
        panel.style.top = `${bottom - panel.offsetHeight}px`;
      } else {
        panel.style.width = `${Math.min(width, Math.max(0, right - left - 2 * EDGE))}px`;
        panel.style.maxHeight = `${Math.min(height, Math.max(0, bottom - top - 2 * EDGE))}px`;
        const wanted = panel.offsetHeight;
        const above = bounds.top - GAP - top - EDGE;
        const below = bottom - EDGE - bounds.bottom - GAP;
        const [preferred, opposite] = prefer === "above" ? [above, below] : [below, above];
        const usePreferred = preferred >= Math.min(wanted, 120) || preferred >= opposite;
        const side = usePreferred ? prefer : prefer === "above" ? "below" : "above";
        panel.dataset.placement = side;
        panel.style.maxHeight = `${Math.min(height, Math.max(0, side === "above" ? above : below))}px`;
        const x = prefer === "above" ? bounds.left : bounds.right - panel.offsetWidth;
        const y = side === "above" ? bounds.top - GAP - panel.offsetHeight : bounds.bottom + GAP;
        panel.style.left = `${clamp(x, left + EDGE, right - EDGE - panel.offsetWidth)}px`;
        panel.style.top = `${clamp(y, top + EDGE, bottom - EDGE - panel.offsetHeight)}px`;
      }
      panel.style.visibility = "visible";
    };
    const schedule = (event?: Event) => {
      if (event?.target instanceof Node && panel.contains(event.target)) return;
      if (!frame) frame = requestAnimationFrame(place);
    };
    // IntersectionObserver accounts for clipping by the transcript scrollport.
    const observer = new IntersectionObserver(([entry]) => {
      if (entry && !entry.isIntersecting) onAnchorHidden();
    });
    observer.observe(target);
    const resize = new ResizeObserver(() => schedule());
    resize.observe(panel);
    resize.observe(target);
    place();
    window.addEventListener("resize", schedule);
    window.addEventListener("scroll", schedule, true);
    viewport?.addEventListener("resize", schedule);
    viewport?.addEventListener("scroll", schedule);
    return () => {
      observer.disconnect();
      resize.disconnect();
      cancelAnimationFrame(frame);
      window.removeEventListener("resize", schedule);
      window.removeEventListener("scroll", schedule, true);
      viewport?.removeEventListener("resize", schedule);
      viewport?.removeEventListener("scroll", schedule);
    };
  }, [anchor, pane, prefer, width, height, bottomSheet, onAnchorHidden]);
  return createPortal(
    <div
      {...props}
      ref={pane}
      className={`fixed z-[70] flex flex-col overflow-hidden rounded-lg border border-line bg-card text-txt shadow-xl ${className ?? ""}`}
      style={{ visibility: "hidden", ...props.style }}
    />,
    document.body,
  );
}
