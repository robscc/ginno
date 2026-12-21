"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, ChevronRight, Ellipsis, FolderOpen, X } from "lucide-react";
import type { ChatImageSource } from "@/lib/desktopImageSave";
import { useDesktopImageActions } from "./useDesktopImageActions";
import { fileInlineUrl } from "@/lib/runtime";
import { useChatT } from "./i18n";
import type { Block } from "./types";

/** Resolve an image block to a displayable URL.

User uploads carry a self-contained data URL in `url`. Code-generated images
(bash → file ledger) carry a `fileId` served by the sidecar; the URL is built
through the inline preview helper, with `?t=mtime` busting the browser cache
when a same-named image is regenerated. */
export function imageUrl(b: Extract<Block, { kind: "image" }>): string {
  if (b.url) return b.url;
  return b.fileId ? fileInlineUrl(b.fileId, b.mtime) : "";
}

/** Fullscreen image viewer: ESC / backdrop click closes, ←/→ paginate. */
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
      if (e.defaultPrevented) return;
      if (e.key === "Escape") onClose();
      else if (e.key === "ArrowRight" && images.length > 1) onNav((index + 1) % images.length);
      else if (e.key === "ArrowLeft" && images.length > 1)
        onNav((index - 1 + images.length) % images.length);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [index, images.length, onClose, onNav]);
  // Portal to <body>: inside the chat scroller an ancestor with transform or
  // overflow clipping becomes the containing block of `fixed inset-0`, so the
  // overlay only covers the message list and the composer is pushed off (the
  // blank band reported 2026-12-21).
  return createPortal(
    <div
      className="lightbox-in fixed inset-0 z-50 flex items-center justify-center bg-black/85 p-6"
      onClick={onClose}
      role="dialog"
      aria-label={tc("lightbox.aria")}
    >
      <div className="absolute right-4 top-4 flex items-center gap-3 text-xs text-white/70">
        {images.length > 1 && (
          <span className="rounded-md bg-white/10 px-2 py-0.5">
            {index + 1} / {images.length}
          </span>
        )}
        {actions.enabled && (
          <button
            type="button"
            onClick={e => { e.stopPropagation(); actions.openSave(e.currentTarget); }}
            className="flex min-h-9 items-center gap-1.5 rounded-md px-2 text-white hover:bg-white/10 focus-visible:outline-white"
          >
            <FolderOpen size={16} aria-hidden />{tc("imageSave.action")}
          </button>
        )}
        <button
          ref={closeButton}
          onClick={e => { e.stopPropagation(); onClose(); }}
          aria-label={tc("lightbox.close")}
          className="rounded-md p-1.5 transition-colors hover:bg-white/10 hover:text-white"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
      {images.length > 1 && (
        <>
          <button
            onClick={(e) => {
              e.stopPropagation();
              onNav((index - 1 + images.length) % images.length);
            }}
            aria-label={tc("lightbox.prev")}
            className="absolute left-3 rounded-full bg-white/10 p-2 text-white transition-colors hover:bg-white/20"
          >
            <ChevronLeft className="h-5 w-5" />
          </button>
          <button
            onClick={(e) => {
              e.stopPropagation();
              onNav((index + 1) % images.length);
            }}
            aria-label={tc("lightbox.next")}
            className="absolute right-3 rounded-full bg-white/10 p-2 text-white transition-colors hover:bg-white/20"
          >
            <ChevronRight className="h-5 w-5" />
          </button>
        </>
      )}
      <img
        src={current?.url}
        alt={current?.name ?? tc("lightbox.aria")}
        tabIndex={actions.enabled ? 0 : undefined}
        {...actions.menuProps}
        onClick={(e) => e.stopPropagation()}
        className="lightbox-img max-h-[85vh] max-w-[90vw] rounded-lg object-contain shadow-2xl focus-visible:outline-white"
      />
      {actions.overlays}
    </div>,
    document.body,
  );
}

export function chatImageSource(block: Extract<Block, { kind: "image" }>): ChatImageSource {
  return { url: imageUrl(block), name: block.name, fileId: block.fileId };
}

function ImageTile({ image, single, onPreview }: { image: ChatImageSource; single: boolean; onPreview: () => void }) {
  const { tc } = useChatT();
  const actions = useDesktopImageActions(image, onPreview);
  const moreButton = useRef<HTMLButtonElement>(null);
  return (
    <div className="group relative inline-flex max-w-full overflow-hidden rounded-lg border border-line hover:border-line2">
      <button
        type="button"
        {...actions.menuProps}
        onClick={onPreview}
        className="overflow-hidden rounded-lg focus-visible:outline-violet"
        aria-label={image.name ? `${tc("imageSave.preview")} ${image.name}` : tc("imageSave.preview")}
        title={tc("fileChips.clickPreview")}
      >
        <img src={image.url} alt="" className={`object-cover ${single ? "max-h-56 max-w-full" : "h-24 w-24"}`} />
      </button>
      {actions.enabled && (
        <button
          type="button" ref={moreButton} aria-label={tc("imageSave.more")} aria-haspopup="menu"
          aria-expanded={!!actions.menuAnchor && actions.menuAnchor === moreButton.current}
          className="absolute bottom-1.5 right-1.5 flex size-8 items-center justify-center rounded-md border border-line2 bg-card text-txt shadow-sm hover:bg-card2 focus-visible:outline-violet"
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
          <ImageTile key={i} image={image} single={images.length === 1} onPreview={() => setLb(i)} />
        ))}
      </div>
      {lb !== null && <Lightbox images={images} index={lb} onClose={() => setLb(null)} onNav={setLb} />}
    </>
  );
}
