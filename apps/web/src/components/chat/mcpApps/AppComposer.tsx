"use client";

import { useEffect, useRef, useState, type RefObject } from "react";
import { useTranslations } from "next-intl";
import { ChevronDown, MessageSquareText, PanelBottom, PanelsTopLeft, Square } from "lucide-react";
import type { Tab } from "./workspace";
import { appKey } from "./workspace";
import styles from "./AppComposer.module.css";

type Position = { floating: boolean; hidden: boolean };

// Presentation only. Keep the same Composer mounted so that selections, IME,
// attachment state and drafts continue to belong to the original session.
export function useAppComposer(tab: Tab | undefined, textarea: RefObject<HTMLTextAreaElement>,
  options: { draft: boolean; reveal: boolean; parked: boolean; running: boolean; stop: () => void }) {
  const key = tab && appKey(tab.target);
  const server = tab?.target.app.server;
  const [positions, setPositions] = useState<Map<string, Position>>(() => new Map());
  const position = (key && positions.get(key)) || { floating: server === "drawio-official", hidden: false };
  const restore = useRef<HTMLButtonElement>(null);
  const canFloat = !!tab && server !== "dingdocs"; // native child webview draws above the DOM
  const hidden = !!tab && position.hidden && !options.reveal;
  const floating = canFloat && position.floating && !options.parked;

  useEffect(() => {
    if (!key || !options.reveal) return;
    setPositions(prev => {
      const last = prev.get(key);
      return last?.hidden ? new Map(prev).set(key, { ...last, hidden: false }) : prev;
    });
  }, [key, options.reveal]);

  function update(next: Position) {
    if (!key) return;
    setPositions(prev => {
      const entries = new Map(prev);
      entries.delete(key);
      entries.set(key, next);
      if (entries.size > 48) entries.delete(entries.keys().next().value!);
      return entries;
    });
  }
  function show() {
    update({ ...position, hidden: false });
    requestAnimationFrame(() => textarea.current?.focus({ preventScroll: true }));
  }
  function collapse() {
    if (options.reveal) return;
    update({ ...position, hidden: true });
    requestAnimationFrame(() => restore.current?.focus({ preventScroll: true }));
  }
  return {
    hidden, floating, restore, show, collapse, canFloat,
    dock: () => update({ ...position, floating: !position.floating }),
    ...options,
  };
}

export type AppComposerState = ReturnType<typeof useAppComposer>;

export function AppInputControls({ state }: { state: AppComposerState }) {
  const t = useTranslations("chat");
  const label = t(state.floating ? "mcpApp.dockInput" : "mcpApp.floatInput");
  if (state.hidden) return <>
    {state.running && !state.parked && <button type="button" onClick={state.stop}
      className="ui-action-icon bg-red text-white" aria-label={t("composer.stopAria")} title={t("composer.stopTitle")}>
      <Square size={13} fill="currentColor" aria-hidden />
    </button>}
    <button ref={state.restore} type="button" onClick={state.show} aria-expanded={false}
      className="ui-action shrink-0 gap-1 bg-violet/10 px-2 text-xs text-violet hover:bg-violet/20"
      aria-label={t("mcpApp.showInput")} title={t(state.draft ? "mcpApp.resumeDraft" : "mcpApp.showInput")}>
      <MessageSquareText size={15} aria-hidden />
      <span className={styles.caption}>{t(state.draft ? "mcpApp.resumeDraft" : "mcpApp.showInput")}</span>
    </button>
  </>;
  if (!state.canFloat || state.parked) return null;
  return <button type="button" className="ui-action-icon text-muted hover:bg-card2" onClick={state.dock}
    title={label} aria-label={label}>
    {state.floating ? <PanelBottom size={16} aria-hidden /> : <PanelsTopLeft size={16} aria-hidden />}
  </button>;
}

export function HideAppInput({ state }: { state: AppComposerState }) {
  const t = useTranslations("chat.mcpApp");
  return <button type="button" disabled={state.reveal} onClick={state.collapse} title={t("hideInput")}
    aria-label={t("hideInput")} aria-expanded={true}
    className={`${styles.hideButton} ui-action-icon ml-auto shrink-0 text-muted hover:bg-card2 hover:text-txt`}>
    <ChevronDown size={16} aria-hidden />
  </button>;
}
