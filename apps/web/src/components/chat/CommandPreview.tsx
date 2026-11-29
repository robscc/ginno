"use client";

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ClipboardCopy, X } from "lucide-react";
import { FloatingPane } from "@/components/FloatingPane";
import { useChatT } from "./blocks/i18n";

export function CommandPreview({ command, cwd, className, testId, panelTestId, load, children }: {
  command?: string;
  cwd?: string | null;
  className: string;
  testId?: string;
  panelTestId?: string;
  load?: () => void;
  children: ReactNode;
}) {
  const { tc } = useChatT();
  const anchor = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const scroll = useRef<HTMLPreElement>(null);
  const suppressFocus = useRef(false);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const id = useId();
  const [mode, setMode] = useState<"hover" | "pinned" | null>(null);
  const [copied, setCopied] = useState(false);
  const visible = !!mode && !!command;
  const pinned = mode === "pinned";

  const close = useCallback((restore = false) => {
    clearTimeout(timer.current);
    setMode(null);
    setCopied(false);
    if (restore) {
      suppressFocus.current = true;
      anchor.current?.focus({ preventScroll: true });
      suppressFocus.current = false;
    }
  }, []);
  const hideOffscreen = useCallback(() => close(), [close]);

  function show() {
    clearTimeout(timer.current);
    setMode((active) => active ?? "hover");
    load?.();
  }

  function leave() {
    clearTimeout(timer.current);
    if (pinned) return;
    timer.current = setTimeout(() => {
      if (document.activeElement !== anchor.current && !panel.current?.matches(":hover")) close();
    }, 160);
  }

  useLayoutEffect(() => {
    if (visible && pinned) scroll.current?.focus({ preventScroll: true });
  }, [visible, pinned]);

  useEffect(() => {
    if (!mode) return;
    const outside = (event: Event) => {
      const target = event.target;
      if (target instanceof Node && !anchor.current?.contains(target) && !panel.current?.contains(target)) close();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      close(mode === "pinned");
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [mode, close]);
  useEffect(() => () => clearTimeout(timer.current), []);

  return (
    <>
      <button
        type="button"
        ref={anchor}
        className={className}
        data-testid={testId}
        aria-haspopup="dialog"
        aria-expanded={pinned && visible}
        aria-controls={pinned && visible ? id : undefined}
        aria-describedby={visible && !pinned ? id : undefined}
        onPointerEnter={(event) => { if (event.pointerType !== "touch") show(); }}
        onPointerLeave={leave}
        onFocus={(event) => { if (!suppressFocus.current && event.currentTarget.matches(":focus-visible")) show(); }}
        onBlur={leave}
        onClick={() => {
          if (pinned) close(true);
          else {
            clearTimeout(timer.current);
            load?.();
            setMode("pinned");
          }
        }}
      >
        {children}
        <span className="sr-only"> {tc("taskCard.commandPreview")}</span>
      </button>
      {visible && (
        <FloatingPane
          id={id}
          prefer="above"
          width={510}
          height={304}
          anchor={anchor}
          panelRef={panel}
          onAnchorHidden={hideOffscreen}
          data-testid={panelTestId ?? "command-preview"}
          role={pinned ? "dialog" : "tooltip"}
          aria-label={pinned ? tc("taskCard.commandPreview") : undefined}
          onPointerEnter={() => clearTimeout(timer.current)}
          onPointerLeave={leave}
        >
          <pre ref={scroll} tabIndex={pinned ? 0 : undefined}
            className="selectable min-h-0 flex-1 select-text overflow-auto overscroll-contain whitespace-pre-wrap break-all px-3 py-2 font-mono text-xs leading-relaxed"
            data-testid="command-preview-scroll">
            $ {command}
          </pre>
          {pinned && (
            <div className="order-first flex shrink-0 items-center gap-2 border-b border-line px-2 py-1 text-xs font-medium">
              <span className="min-w-0 flex-1 truncate pl-1">{tc("taskCard.commandPreview")}</span>
              <button type="button" className="rounded p-1.5 text-muted hover:bg-card2 hover:text-txt"
                aria-label={tc(copied ? "taskCard.copied" : "taskCard.copyCommand")} data-testid="bg-task-copy-cmd"
                onClick={async () => {
                  try { await navigator.clipboard.writeText(command); setCopied(true); } catch { /* clipboard unavailable */ }
                }}>
                {copied ? tc("taskCard.copied") : <ClipboardCopy className="h-3.5 w-3.5" aria-hidden />}
              </button>
              <button type="button" className="rounded p-1.5 text-muted hover:bg-card2 hover:text-txt"
                aria-label={tc("taskCard.closeCommand")} onClick={() => close(true)}>
                <X className="h-3.5 w-3.5" aria-hidden />
              </button>
            </div>
          )}
          {cwd && (
            <div className="shrink-0 truncate border-t border-line px-3 py-1.5 font-mono text-xs text-muted" title={cwd}>
              {tc("taskCard.commandDirectory", { cwd })}
            </div>
          )}
        </FloatingPane>
      )}
    </>
  );
}
