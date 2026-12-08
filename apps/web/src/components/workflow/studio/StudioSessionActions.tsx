"use client";

import { useEffect, useId, useRef, useState } from "react";
import { Ellipsis, FileInput, MessagesSquare } from "lucide-react";
import { useTranslations } from "next-intl";

export type StudioSessionAction = "dev" | "import";

export function StudioSessionActions({ onOpen }: {
  onOpen: (action: StudioSessionAction, trigger: HTMLButtonElement) => void;
}) {
  const t = useTranslations("wf.studio");
  const tInspector = useTranslations("wf.inspector");
  const actions = [
    { id: "dev", label: tInspector("devSession"), title: t("devSessionTitle"), Icon: MessagesSquare },
    { id: "import", label: t("importSession"), title: t("importSessionTitle"), Icon: FileInput },
  ] as const;
  const menuId = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const items = useRef<Array<HTMLButtonElement | null>>([]);
  const [focused, setFocused] = useState<number | null>(null);
  const open = focused !== null;

  useEffect(() => {
    if (focused !== null) items.current[focused]?.focus();
  }, [focused]);

  return (
    <>
      {actions.map(({ id, label, title, Icon }) => (
        <button key={id} type="button" title={title} onClick={(e) => onOpen(id, e.currentTarget)}
          className="btn-press hidden items-center gap-1 rounded-md border border-line2 px-2 py-1 text-[11px] text-muted hover:text-txt lg:flex">
          <Icon aria-hidden="true" className="h-3 w-3" />
          {label}
        </button>
      ))}
      <div className="relative lg:hidden" onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) setFocused(null);
      }}>
        <button
          ref={trigger}
          type="button"
          aria-label={t("moreActions")}
          title={t("moreActions")}
          aria-haspopup="menu"
          aria-expanded={open}
          aria-controls={open ? menuId : undefined}
          onClick={() => setFocused(open ? null : 0)}
          onKeyDown={(e) => {
            if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
            e.preventDefault();
            setFocused(e.key === "ArrowDown" ? 0 : actions.length - 1);
          }}
          className="btn-press grid h-11 w-11 place-items-center rounded-md border border-line2 text-muted hover:text-txt"
        >
          <Ellipsis aria-hidden="true" className="h-4 w-4" />
        </button>
        {open && (
          <div
            role="menu"
            id={menuId}
            aria-label={t("moreActions")}
            onKeyDown={(e) => {
              switch (e.key) {
                case "Escape":
                  e.preventDefault();
                  e.stopPropagation();
                  setFocused(null);
                  trigger.current?.focus();
                  break;
                case "ArrowDown":
                case "ArrowUp": {
                  e.preventDefault();
                  const delta = e.key === "ArrowDown" ? 1 : -1;
                  setFocused((focused + delta + actions.length) % actions.length);
                  break;
                }
                case "Home":
                case "End":
                  e.preventDefault();
                  setFocused(e.key === "Home" ? 0 : actions.length - 1);
                  break;
              }
            }}
            className="absolute right-0 top-full z-30 mt-1 w-max rounded-lg border border-line bg-card p-1 shadow-lg"
          >
            {actions.map(({ id, label, title, Icon }, index) => (
              <button
                key={id}
                ref={(el) => { items.current[index] = el; }}
                type="button"
                role="menuitem"
                tabIndex={-1}
                title={title}
                onClick={() => {
                  setFocused(null);
                  if (trigger.current) onOpen(id, trigger.current);
                }}
                className="flex min-h-11 w-full items-center gap-1.5 rounded px-2 text-left text-xs text-muted hover:bg-card2 hover:text-txt focus:bg-card2 focus:text-txt"
              >
                <Icon aria-hidden="true" className="h-3 w-3 shrink-0" />
                {label}
              </button>
            ))}
          </div>
        )}
      </div>
    </>
  );
}
