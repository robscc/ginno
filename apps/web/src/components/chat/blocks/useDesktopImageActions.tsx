"use client";

import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import { Copy, FolderOpen, ImageIcon } from "lucide-react";
import { useTranslations } from "next-intl";
import { isDesktop } from "@/lib/desktop";
import { pushNotice } from "@/lib/notice";
import { copyChatImage, type ChatImageSource } from "@/lib/desktopImageSave";
import { ImageSaveDialog } from "./ImageSaveDialog";

interface MenuAnchor { x: number; y: number; trigger: HTMLElement }

export function useDesktopImageActions(source: ChatImageSource | null, showPreview?: () => void) {
  const t = useTranslations("chat.imageSave");
  const [desktop, setDesktop] = useState(false);
  const [menu, setMenu] = useState<MenuAnchor | null>(null);
  const [dialog, setDialog] = useState<{ source: ChatImageSource; trigger: HTMLElement } | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  useEffect(() => { setDesktop(isDesktop()); }, []);

  useLayoutEffect(() => {
    const element = menuRef.current;
    if (!menu || !element) return;
    element.style.left = `${Math.max(8, Math.min(menu.x, window.innerWidth - element.offsetWidth - 8))}px`;
    element.style.top = `${Math.max(8, Math.min(menu.y, window.innerHeight - element.offsetHeight - 8))}px`;
    element.querySelector("button")?.focus();
  }, [menu]);
  useEffect(() => {
    if (!menu) return;
    const dismiss = (event: Event) => {
      if (!menuRef.current?.contains(event.target as Node)) setMenu(null);
    };
    window.addEventListener("pointerdown", dismiss);
    window.addEventListener("resize", dismiss);
    return () => {
      window.removeEventListener("pointerdown", dismiss);
      window.removeEventListener("resize", dismiss);
    };
  }, [menu]);

  function focusMenuFrom(trigger: HTMLElement) {
    const bounds = trigger.getBoundingClientRect();
    setMenu({ x: bounds.left, y: bounds.bottom + 4, trigger });
  }

  function openSave(trigger: HTMLElement) {
    if (source) setDialog({ source, trigger });
    setMenu(null);
  }

  function onContextMenu(event: MouseEvent<HTMLElement>) {
    event.preventDefault();
    event.stopPropagation();
    setMenu({ x: event.clientX, y: event.clientY, trigger: event.currentTarget });
  }

  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
      event.preventDefault();
      event.stopPropagation();
      focusMenuFrom(event.currentTarget);
    }
  }

  const enabled = desktop && source !== null;
  const menuClass = "flex min-h-9 w-full items-center gap-2.5 rounded px-2.5 text-left text-[13px] hover:bg-card2 focus-visible:bg-card2 focus-visible:outline-violet";
  const overlays = (
    <>
      {enabled && menu && createPortal(
        <div
          ref={menuRef} role="menu" aria-label={t("menu")}
          className="fixed z-[70] w-[218px] max-w-[calc(100%_-_16px)] rounded-lg border border-line2 bg-card p-1 text-txt shadow-xl"
          onClick={e => e.stopPropagation()}
          onContextMenu={e => { e.preventDefault(); e.stopPropagation(); }}
          onBlur={e => { if (e.relatedTarget && !e.currentTarget.contains(e.relatedTarget)) setMenu(null); }}
          onKeyDown={e => {
            if (["Escape", "Tab", "ArrowLeft", "ArrowRight"].includes(e.key)) {
              e.stopPropagation();
              if (e.key !== "Tab") e.preventDefault();
              if (e.key === "Escape" || e.key === "Tab") { setMenu(null); menu.trigger.focus(); }
              return;
            }
            if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) return;
            e.stopPropagation();
            e.preventDefault();
            const items = Array.from(e.currentTarget.querySelectorAll("button"));
            const index = items.indexOf(document.activeElement as HTMLButtonElement);
            const next = e.key === "Home" ? 0 : e.key === "End" ? items.length - 1 :
              (index + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
            items[next]?.focus();
          }}
        >
          <button type="button" role="menuitem" tabIndex={-1} className={`${menuClass} font-medium`} onClick={() => openSave(menu.trigger)}>
            <FolderOpen size={16} aria-hidden />{t("action")}
          </button>
          <button type="button" role="menuitem" tabIndex={-1} className={menuClass} onClick={() => {
            setMenu(null);
            menu.trigger.focus({ preventScroll: true });
            void copyChatImage(source).then(
              () => pushNotice("success", t("copied"), { inbox: false }),
              () => pushNotice("error", t("copyFailed"), { inbox: false }),
            );
          }}>
            <Copy size={16} aria-hidden />{t("copyImage")}
          </button>
          {showPreview && (
            <button type="button" role="menuitem" tabIndex={-1} className={menuClass} onClick={() => { setMenu(null); menu.trigger.focus(); showPreview(); }}>
              <ImageIcon size={16} aria-hidden />{t("preview")}
            </button>
          )}
        </div>, document.body,
      )}
      {dialog && <ImageSaveDialog {...dialog} onClose={() => setDialog(null)} />}
    </>
  );
  return {
    enabled, openSave, focusMenuFrom, overlays, menuAnchor: menu?.trigger,
    menuProps: enabled ? { onContextMenu, onKeyDown, "aria-haspopup": "menu" as const } : {},
  };
}
