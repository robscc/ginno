"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject } from "react";
import { createPortal } from "react-dom";
import { Check, Zap } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ServiceTier } from "@/lib/types";

const TIERS = ["follow", "priority", "ultrafast"] as const;

export function ServiceTierButton({ tiers, value, saving, onPick, fallbackFocus }: {
  tiers: readonly ServiceTier[];
  value: ServiceTier;
  saving: boolean;
  onPick: (tier: ServiceTier) => void;
  fallbackFocus: RefObject<HTMLTextAreaElement>;
}) {
  const t = useTranslations("chat.serviceTier");
  const id = useId();
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState<{ left: number; bottom: number; maxHeight: number } | null>(null);
  const [hideTip, setHideTip] = useState(false);
  const open = position !== null;

  function placeMenu() {
    if (!button.current) return;
    const rect = button.current.getBoundingClientRect();
    const width = Math.min(288, window.innerWidth - 24);
    setPosition({
      left: Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12)),
      bottom: window.innerHeight - rect.top + 8,
      maxHeight: Math.max(40, rect.top - 20),
    });
  }

  function closeMenu(restoreFocus = false) {
    setPosition(null);
    if (restoreFocus) button.current?.focus({ preventScroll: true });
  }

  useLayoutEffect(() => {
    if (open) menu.current?.querySelector<HTMLElement>('[aria-checked="true"]')?.focus({ preventScroll: true });
  }, [open]);

  useLayoutEffect(() => {
    const trigger = button.current;
    const fallback = fallbackFocus.current;
    return () => {
      const active = document.activeElement;
      if (active === trigger || document.getElementById(`${id}-menu`)?.contains(active)) {
        fallback?.focus({ preventScroll: true });
      }
    };
  }, [fallbackFocus, id]);

  useEffect(() => {
    if (!open) return;
    const dismissOutside = (event: PointerEvent | FocusEvent) => {
      const target = event.target;
      if (target instanceof Node && !menu.current?.contains(target) && !button.current?.contains(target)) closeMenu();
    };
    document.addEventListener("pointerdown", dismissOutside);
    document.addEventListener("focusin", dismissOutside);
    window.addEventListener("resize", placeMenu);
    return () => {
      document.removeEventListener("pointerdown", dismissOutside);
      document.removeEventListener("focusin", dismissOutside);
      window.removeEventListener("resize", placeMenu);
    };
  }, [open]);

  function handleMenuKey(event: KeyboardEvent) {
    if (event.key === "Escape" || event.key === "Tab") {
      event.stopPropagation();
      if (event.key === "Escape") event.preventDefault();
      closeMenu(true);
      return;
    }
    const items = [...(menu.current?.querySelectorAll<HTMLButtonElement>('button:not(:disabled)') ?? [])];
    const index = items.indexOf(document.activeElement as HTMLButtonElement);
    const { length } = items;
    let next: number;
    switch (event.key) {
      case "Home": next = 0; break;
      case "End": next = length - 1; break;
      case "ArrowDown": next = (index + 1) % length; break;
      case "ArrowUp": next = (index + length - 1) % length; break;
      default: return;
    }
    event.preventDefault();
    items[next]?.focus();
  }

  return (
    <div className="group relative shrink-0" onPointerLeave={() => setHideTip(false)}>
      <button
        ref={button}
        type="button"
        aria-label={t("label")}
        aria-describedby={`${id}-tip`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? `${id}-menu` : undefined}
        aria-disabled={saving || undefined}
        data-testid="service-tier-button"
        data-service-tier={value}
        onFocus={() => setHideTip(false)}
        onClick={() => {
          if (open) closeMenu(true);
          else if (!saving) placeMenu();
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            event.stopPropagation();
            closeMenu(true);
            setHideTip(true);
          }
          if (event.key === "ArrowDown" && !open && !saving) {
            event.preventDefault();
            placeMenu();
          }
        }}
        className={`flex h-8 w-8 items-center justify-center rounded-md outline-offset-2 transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet [@media(pointer:coarse)]:h-11 [@media(pointer:coarse)]:w-11 ${
          value === "follow" ? "text-muted hover:bg-card2 hover:text-txt" : "bg-violet/15 text-violet hover:bg-violet/20"
        } ${saving ? "opacity-60" : ""}`}
      >
        <Zap className="h-4 w-4" aria-hidden="true" />
      </button>
      <span
        id={`${id}-tip`}
        role="tooltip"
        className={`invisible absolute bottom-full right-0 z-40 mb-1 whitespace-nowrap rounded-md border border-line2 bg-card2 px-2 py-1 text-xs text-txt shadow-md ${
          !open && !hideTip ? "group-hover:visible group-focus-within:visible" : ""
        }`}
      >
        {t("tooltip", { speed: t(value) })}
      </span>
      {position && createPortal(
        <div ref={menu} id={`${id}-menu`} role="menu" aria-label={t("label")} onKeyDown={handleMenuKey}
          style={position} className="fixed z-50 w-72 max-w-[calc(100vw-24px)] overflow-auto rounded-lg border border-line bg-card p-1.5 text-txt shadow-xl">
          <div className="flex items-center justify-between gap-2 px-2 pb-1.5 pt-1" role="presentation">
            <span className="text-xs font-semibold">{t("label")}</span>
            <span className="text-[11px] text-muted">{t("nextTurn")}</span>
          </div>
          {TIERS.map((tier) => {
            const available = tiers.includes(tier);
            return (
              <button key={tier} type="button" role="menuitemradio" aria-checked={value === tier} tabIndex={-1}
                disabled={!available} onClick={() => { closeMenu(true); onPick(tier); }}
                className="flex min-h-10 w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-card2 aria-checked:bg-violet/10 focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-violet disabled:cursor-default disabled:text-muted [@media(pointer:coarse)]:min-h-11">
                <span className="flex-1">
                  <span className="block text-xs font-medium">{t(tier)}</span>
                  <span className="block text-[11px] text-muted">{t(available ? `${tier}Hint` : "responsesRequired")}</span>
                </span>
                {value === tier && <Check className="h-3.5 w-3.5 shrink-0 text-violet" aria-hidden="true" />}
              </button>
            );
          })}
          <p className="mt-1 border-t border-line px-2 pb-1 pt-2 text-[11px] text-muted">{t("providerHint")}</p>
        </div>,
        document.body,
      )}
    </div>
  );
}
