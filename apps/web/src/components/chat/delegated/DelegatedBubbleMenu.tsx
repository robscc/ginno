"use client";

import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { MoreHorizontal } from "lucide-react";
import { useTranslations } from "next-intl";
import styles from "./delegated.module.css";

const item = "flex w-full items-center gap-1.5 rounded px-2 py-1.5 text-left text-xs text-txt hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet disabled:opacity-50";

/** Secondary per-message actions (quote, pin) live behind one "⋯" button so the
 *  default chat view stays a chat. Returns nothing when there is no action. */
export function DelegatedBubbleMenu({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const id = useId();
  useEffect(() => {
    if (!open) return;
    const close = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        event.preventDefault(); event.stopPropagation(); setOpen(false); root.current?.querySelector("button")?.focus();
      }
    };
    document.addEventListener("pointerdown", close);
    // Capture phase: Escape closes the menu before the panel's own Escape handler
    // (which would close the whole observe window) sees the key.
    document.addEventListener("keydown", escape, true);
    return () => {
      document.removeEventListener("pointerdown", close);
      document.removeEventListener("keydown", escape, true);
    };
  }, [open]);
  return <div ref={root} className="relative" onBlur={(event) => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false);
  }}>
    <button type="button" aria-label={label} title={label} aria-expanded={open} aria-controls={open ? id : undefined}
      className="inline-flex min-h-7 min-w-7 items-center justify-center rounded p-1 text-muted hover:bg-hover hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
      onClick={() => setOpen((value) => !value)}><MoreHorizontal aria-hidden className="size-4" /></button>
    {open && <div id={id} role="menu" className={styles.menu} onClick={(event) => {
      if (!(event.target as HTMLElement).closest("button")?.disabled) setOpen(false);
    }}>{children}</div>}
  </div>;
}

export function DelegatedBubbleMenuItem({ icon, children, ...rest }: {
  icon?: ReactNode; children: ReactNode; onClick: () => void; disabled?: boolean;
}) {
  return <button type="button" role="menuitem" className={item} {...rest}>{icon}{children}</button>;
}
