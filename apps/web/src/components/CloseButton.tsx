"use client";

import { forwardRef, type MouseEventHandler } from "react";
import { X } from "lucide-react";

/** Dismiss a surface. Use a separate explicit action for destructive operations. */
export const CloseButton = forwardRef<HTMLButtonElement, {
  label: string;
  title?: string;
  onClick: MouseEventHandler<HTMLButtonElement>;
}>(({ label, title, onClick }, ref) => (
  <button ref={ref} type="button" aria-label={label} title={title ?? label} onClick={onClick}
    className="ui-action-icon size-7 shrink-0 rounded-full border-0 bg-transparent p-0 [@media(pointer:coarse)]:size-11 text-muted hover:bg-card2 hover:text-txt active:bg-line focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-violet">
    <X size={16} strokeWidth={1.8} aria-hidden />
  </button>
));
CloseButton.displayName = "CloseButton";
