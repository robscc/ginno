"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, ChevronRight, Ellipsis, FolderOpen, Minus, Plus, RotateCcw, X } from "lucide-react";
import type { ChatImageSource } from "@/lib/desktopImageSave";
import { useLightboxZoom } from "./useLightboxZoom";
import { useDesktopImageActions } from "./useDesktopImageActions";
import { BASE } from "@/lib/api/core";
import { fileInlineUrl } from "@/lib/runtime";
import { useChatT } from "./i18n";
import type { Block } from "./types";

/** Resolve an image block to a displayable URL.

User uploads carry a self-contained data URL in `url`. Code-generated images
(bash → file ledger) carry a `fileId` served by the sidecar; the URL is built
through the inline preview helper, with `?t=mtime` busting the browser cache
when a same-named image is regenerated. */
export function imageUrl(b: Extract<Block, { kind: "image" }>): string {
  if (b.historyImage) return BASE + b.historyImage;
  if (b.url) return b.url;
  return b.fileId ? fileInlineUrl(b.fileId, b.mtime) : "";
}

const iconButton = "ui-action-icon size-9 text-white hover:bg-white/15 focus-visible:outline-white disabled:opacity-40 disabled:hover:bg-transparent";

/** Fullscreen image viewer. Zoom and pan are local to the current image. */
export function Lightbox({
  images,
  index,
  onClose,
  onNav,
}: {
  images: ChatImageSource[];
  index: number;
  onClose: () => void;
  onNav: (i: number) => void;
}) {
  const { tc } = useChatT();
  const current = images[index];
  const actions = useDesktopImageActions(current ?? null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const { dialog, view, viewport, image, gestures, move, zoomIn, zoomOut, reset, atMin, atMax } =
    useLightboxZoom(index, current?.url);
  const count = images.length;
  useEffect(() => {
    const trigger = document.activeElement as HTMLElement | null;
    closeButton.current?.focus({ preventScroll: true });
    // Refocus the thumbnail without scrolling: the chat scroller may have moved
    // while the lightbox was open, and a plain focus() yanks it to the image,
    // leaving a blank band under the input (2026-12-21).
    return () => { if (trigger?.isConnected) trigger.focus({ preventScroll: true }); };
  }, []);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const root = dialog.current;
      if (!root || e.defaultPrevented || e.isComposing || e.altKey || e.metaKey || e.ctrlKey) return;
      // The desktop context menu and save dialog are separate portals with their own shortcuts.
      if (!(e.target instanceof Node) || (e.target !== document.body && !root.contains(e.target))) return;
      if (e.key === "Tab") {
        const items = Array.from(root.querySelectorAll<HTMLElement>('button:enabled, img[tabindex="0"]'));
        const i = items.indexOf(document.activeElement as HTMLElement);
        if (i < 0 || (e.shiftKey ? i === 0 : i === items.length - 1)) {
          e.preventDefault();
          items[e.shiftKey ? items.length - 1 : 0]?.focus({ preventScroll: true });
        }
        return;
      }
      if (e.key === "Escape") onClose();
      else if (e.key === "+" || e.key === "=") zoomIn();
      else if (e.key === "-") zoomOut();
      else if (e.key === "0") reset();
      else if (e.key === "ArrowRight" && count > 1 && !e.shiftKey) onNav((index + 1) % count);
      else if (e.key === "ArrowLeft" && count > 1 && !e.shiftKey) onNav((index - 1 + count) % count);
      else if (e.key === "ArrowRight") move(1, undefined, -64, 0);
      else if (e.key === "ArrowLeft") move(1, undefined, 64, 0);
      else if (e.key === "ArrowDown") move(1, undefined, 0, -64);
      else if (e.key === "ArrowUp") move(1, undefined, 0, 64);
      else return;
      e.preventDefault();
      e.stopPropagation();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [dialog, index, count, onClose, onNav, zoomIn, zoomOut, reset, move]);
  // Portal to <body>: inside the chat scroller an ancestor with transform or
  // overflow clipping becomes the containing block of `fixed inset-0`, so the
  // overlay only covers the message list and the composer is pushed off (the
  // blank band reported 2026-12-21).
  return createPortal(
    <div
      ref={dialog}
      className="lightbox-in fixed inset-0 z-50 flex flex-col items-center justify-center overflow-hidden overscroll-contain bg-black/85 text-white"
      onClick={e => {
        e.stopPropagation();
        if (e.target === e.currentTarget || e.target === viewport.current) onClose();
      }}
      role="dialog"
      aria-modal="true"
      aria-label={tc("lightbox.aria")}
    >
      <div className="flex h-14 min-h-[56px] shrink-0 items-center self-end gap-1 px-2 text-xs sm:gap-3 sm:px-4">
        {count > 1 && (
          <span className="whitespace-nowrap rounded-md bg-white/10 px-2 py-0.5 tabular-nums text-white/80">
            {index + 1} / {count}
          </span>
        )}
        {actions.enabled && (
          <button
            type="button"
            onClick={e => actions.openSave(e.currentTarget)}
            aria-label={tc("imageSave.action")}
            title={tc("imageSave.action")}
            className="ui-action h-9 justify-center px-2 text-white hover:bg-white/10 focus-visible:outline-white"
          >
            <FolderOpen size={16} aria-hidden /><span className="hidden sm:inline">{tc("imageSave.action")}</span>
          </button>
        )}
        <button
          type="button" ref={closeButton} onClick={onClose}
          aria-label={tc("lightbox.close")} className={iconButton}
        >
          <X size={18} aria-hidden />
        </button>
      </div>
      <div ref={viewport} className="lightbox-img flex min-h-0 w-full flex-1 items-center justify-center overflow-clip">
        <img
          ref={image}
          src={current?.url}
          alt={current?.name ?? tc("lightbox.aria")}
          tabIndex={actions.enabled ? 0 : undefined}
          draggable={false}
          {...actions.menuProps}
          {...gestures}
          onDoubleClick={e => view.scale > 1 ? reset() : move(2 / view.scale, { x: e.clientX, y: e.clientY })}
          className={`max-h-full max-w-[90vw] shrink-0 touch-none select-none rounded-lg object-contain shadow-2xl focus-visible:outline-white ${
            view.scale > 1 ? "cursor-grab active:cursor-grabbing" : "cursor-zoom-in"
          }`}
          style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }}
        />
      </div>
      {count > 1 && (
        <>
          <button
            type="button" onClick={() => onNav((index - 1 + count) % count)}
            aria-label={tc("lightbox.prev")}
            className={`${iconButton} absolute left-2 rounded-full bg-black/55 hover:bg-black/75`}
          >
            <ChevronLeft size={20} aria-hidden />
          </button>
          <button
            type="button" onClick={() => onNav((index + 1) % count)}
            aria-label={tc("lightbox.next")}
            className={`${iconButton} absolute right-2 rounded-full bg-black/55 hover:bg-black/75`}
          >
            <ChevronRight size={20} aria-hidden />
          </button>
        </>
      )}
      <div className="flex h-14 min-h-[56px] shrink-0 items-center">
        <div className="inline-flex items-center rounded-full border border-white/15 bg-black/60 p-1 shadow-lg">
          <button
            type="button" onClick={zoomOut} disabled={atMin} className={`${iconButton} rounded-full`}
            aria-label={tc("lightbox.zoomOut")} title={`${tc("lightbox.zoomOut")} (−)`} aria-keyshortcuts="-"
          >
            <Minus size={18} aria-hidden />
          </button>
          <button
            type="button" onClick={reset}
            aria-label={tc("lightbox.resetZoom")} title={`${tc("lightbox.resetZoom")} (0)`} aria-keyshortcuts="0"
            className="ui-action h-9 w-20 justify-center rounded-full px-1 text-xs tabular-nums text-white hover:bg-white/15 focus-visible:outline-white"
          >
            <RotateCcw size={14} aria-hidden />
            <span aria-live="polite">{Math.round(view.scale * 100)}%</span>
          </button>
          <button
            type="button" onClick={zoomIn} disabled={atMax} className={`${iconButton} rounded-full`}
            aria-label={tc("lightbox.zoomIn")} title={`${tc("lightbox.zoomIn")} (+)`} aria-keyshortcuts="+ ="
          >
            <Plus size={18} aria-hidden />
          </button>
        </div>
      </div>
      {actions.overlays}
    </div>,
    document.body,
  );
}

export function chatImageSource(block: Extract<Block, { kind: "image" }>): ChatImageSource {
  return { url: imageUrl(block), name: block.name, fileId: block.fileId,
    historyImage: block.historyImage, width: block.width, height: block.height };
}

function ImageTile({ image, single, onPreview }: { image: ChatImageSource; single: boolean; onPreview: () => void }) {
  const { tc } = useChatT();
  const actions = useDesktopImageActions(image, onPreview);
  const moreButton = useRef<HTMLButtonElement>(null);
  const [failed, setFailed] = useState(false);
  const src = image.historyImage ? `${image.url}?edge=${single ? 640 : 256}` : image.url;
  return (
    <div className="inline-flex max-w-full flex-wrap items-center gap-1">
      <button
        type="button"
        {...actions.menuProps}
        onClick={failed ? () => setFailed(false) : onPreview}
        className="min-w-0 max-w-full overflow-hidden rounded-lg border border-line hover:border-line2 focus-visible:outline-violet"
        aria-label={failed ? tc("imageSave.retry") : image.name ? `${tc("imageSave.preview")} ${image.name}` : tc("imageSave.preview")}
        title={tc("fileChips.clickPreview")}
      >
        {failed ? <span className="px-3 py-2 text-xs text-muted">{tc("imageSave.retry")}</span> : (
          <img src={src} alt="" loading={image.historyImage ? "lazy" : undefined} decoding="async"
            onError={image.historyImage ? () => setFailed(true) : undefined}
            width={image.width} height={image.height}
            className={single ? "h-auto max-h-56 max-w-full object-contain" : "h-24 w-24 object-cover"} />
        )}
      </button>
      {actions.enabled && (
        <button
          type="button" ref={moreButton} aria-label={tc("imageSave.more")} aria-haspopup="menu"
          aria-expanded={!!actions.menuAnchor && actions.menuAnchor === moreButton.current}
          className="ui-action-icon size-7 shrink-0 rounded-full bg-transparent p-0 text-muted hover:bg-card2 hover:text-txt focus-visible:outline-violet aria-expanded:bg-card2 aria-expanded:text-violet"
          onClick={e => actions.focusMenuFrom(e.currentTarget)}
        >
          <Ellipsis size={16} aria-hidden />
        </button>
      )}
      {actions.overlays}
    </div>
  );
}

/** Thumbnail strip for one or more images; click opens the lightbox. */
export function ImageGallery({ images }: { images: ChatImageSource[] }) {
  const [lb, setLb] = useState<number | null>(null);
  if (!images.length) return null;
  return (
    <>
      <div className="my-2 flex flex-wrap gap-2">
        {images.map((image, i) => (
          <ImageTile key={image.historyImage ? `${i}:${image.historyImage}` : i} image={image} single={images.length === 1} onPreview={() => setLb(i)} />
        ))}
      </div>
      {lb !== null && <Lightbox images={images} index={lb} onClose={() => setLb(null)} onNav={setLb} />}
    </>
  );
}
