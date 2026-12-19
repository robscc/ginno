"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown } from "lucide-react";

import { ACTION_H } from "./uiCompact";

export const pickerStyle = `flex ${ACTION_H} max-w-full items-center gap-1 whitespace-nowrap rounded-md border border-line2 bg-card px-2 text-xs font-medium text-muted transition-colors hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet disabled:opacity-50 aria-disabled:opacity-60`;

export function usePicker(open: boolean, onClose: () => void, fallback?: RefObject<HTMLTextAreaElement>) {
  const id = useId();
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState({ left: 0, bottom: 0, maxHeight: 0 });
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  function close() {
    closeRef.current();
    button.current?.focus({ preventScroll: true });
  }
  useLayoutEffect(() => {
    if (!open) return;
    function place() {
      const rect = button.current?.getBoundingClientRect();
      if (!rect) return;
      const width = Math.min(288, window.innerWidth - 24);
      setPosition({
        left: Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12)),
        bottom: window.innerHeight - rect.top + 8,
        maxHeight: Math.max(40, rect.top - 20),
      });
    }
    place();
    const current = menu.current?.querySelector<HTMLElement>('[aria-checked="true"], [aria-current="true"]');
    (current ?? menu.current?.querySelector('button') ?? menu.current)?.focus({ preventScroll: true });
    const frame = requestAnimationFrame(() => current?.scrollIntoView({ block: "nearest" }));
    window.addEventListener("resize", place);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("resize", place);
    };
  }, [open]);
  useLayoutEffect(() => {
    const trigger = button.current;
    const textarea = fallback?.current;
    return () => {
      const active = document.activeElement;
      if (active === trigger || document.getElementById(id)?.contains(active)) textarea?.focus({ preventScroll: true });
    };
  }, [fallback, id]);
  useEffect(() => {
    if (!open) return;
    const dismiss = (event: PointerEvent | FocusEvent) => {
      const target = event.target;
      if (target instanceof Node && !menu.current?.contains(target) && !button.current?.contains(target)) {
        // 嵌套浮层（窄输入区「更多」里再开的选择器 / 工具策略面板）：焦点或点击
        // 落在里面不算「点到外面」，否则外层先关、内层随之卸载。
        if (target instanceof Element && target.closest("[data-nested-popup]")) return;
        closeRef.current();
      }
    };
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("focusin", dismiss);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("focusin", dismiss);
    };
  }, [open]);
  function navigate(event: KeyboardEvent) {
    if (event.key === "Escape" || event.key === "Tab") {
      event.stopPropagation();
      if (event.key === "Escape") event.preventDefault();
      close();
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
  return { button, close, id, popup: (content: ReactNode, label: string, role: "menu" | "dialog" = "menu") => open && createPortal(
    <div ref={menu} id={id} tabIndex={-1} role={role} aria-label={label} onKeyDown={navigate} data-nested-popup=""
      style={position} className="fixed z-50 w-72 max-w-[calc(100vw-24px)] overflow-auto rounded-lg border border-line bg-card p-1.5 text-txt shadow-xl">
      {content}
    </div>, document.body,
  ) };
}

export type PickerProps<T extends string> = {
  value: T;
  saving: boolean;
  onPick: (value: T) => void;
  fallbackFocus: RefObject<HTMLTextAreaElement>;
};

export function ChoicePicker<T extends string>({ value, saving, onPick, fallbackFocus, options, label, icon, testId, footer, hint, tone, tooltip, disabled }: PickerProps<T> & {
  options: { id: T; name: string; description: string; badge?: string }[];
  label: string; icon: ReactNode; testId: string; footer: string; hint?: string; tone?: string; tooltip: string; disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [hideTip, setHideTip] = useState(false);
  const picker = usePicker(open, () => setOpen(false), fallbackFocus);
  const speed = testId === "service-tier-button";
  return (
    <div className="group relative min-w-0 max-w-full" onPointerLeave={() => setHideTip(false)}>
      <button type="button" ref={picker.button} className={`${pickerStyle} ${tone ?? ""}`}
        aria-label={label} aria-describedby={`${picker.id}-tip`} aria-haspopup="menu" aria-expanded={open}
        aria-controls={open ? picker.id : undefined} aria-disabled={saving || undefined} disabled={disabled}
        data-testid={testId} data-service-tier={speed ? value : undefined} data-thinking={speed ? undefined : value}
        onFocus={() => setHideTip(false)} onClick={() => { if (!saving) setOpen(!open); }}
        onKeyDown={(event) => {
          if (event.key === "Escape") setHideTip(true);
          if (event.key === "ArrowDown" && !saving) { event.preventDefault(); setOpen(true); }
        }}>
        {icon}<span className="truncate">{options.find((o) => o.id === value)?.name}</span>
        <ChevronDown className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
      </button>
      <span id={`${picker.id}-tip`} role="tooltip" className={`pointer-events-none invisible absolute bottom-full right-0 z-40 mb-1 w-max max-w-52 rounded-md border border-line2 bg-card2 px-2 py-1 text-xs text-txt shadow-md ${!open && !hideTip ? "group-hover:visible group-focus-within:visible" : ""}`}>{tooltip}</span>
      {picker.popup(<>
        <div className="flex items-center justify-between gap-2 px-2 pb-1.5 pt-1 text-xs" role="presentation">
          <span className="font-semibold">{label}</span><span className="text-muted">{hint}</span>
        </div>
        {options.map(({ id, name, description, badge }) => (
          <button key={id} type="button" role="menuitemradio" aria-checked={value === id} tabIndex={-1}
            data-thinking-effort={speed || id === "persistent" ? undefined : id}
            data-reasoning-mode={id === "persistent" ? id : undefined}
            onClick={() => { picker.close(); if (id !== value) onPick(id); }}
            className={`flex min-h-11 w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs hover:bg-card2 aria-checked:bg-violet/10 focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-violet ${badge ? "mt-1 border-t border-line" : ""}`}>
            <span className="flex-1">
              <span className="block font-medium">{name}{badge && <span className="ml-2 rounded bg-violet/15 px-1 text-violet-300 [.light_&]:text-violet-700">{badge}</span>}</span>
              <span className="block text-muted">{description}</span>
            </span>
            {value === id && <Check className="h-3.5 w-3.5 shrink-0 text-violet" aria-hidden="true" />}
          </button>
        ))}
        <p className="mt-1 border-t border-line px-2 pb-1 pt-2 text-xs text-muted">{footer}</p>
      </>, label)}
    </div>
  );
}
