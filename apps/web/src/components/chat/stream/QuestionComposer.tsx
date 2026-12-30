"use client";

import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { ArrowUp, Check, ChevronRight, CircleHelp, MessageCircleQuestion, X } from "lucide-react";
import { Markdown } from "../Markdown";
import { optionLabel, parseInlineOptions } from "../AskUserCard";
import type { QuestionBlock } from "../blocks/types";
import { editBtwDraft, type BtwMode } from "./btwPrefix";
import { advanceDraft, hasAnswer, packAnswers, progress, restoreDraft, type Answer, type Draft, type QuestionDrafts } from "./questionDraft";
import styles from "./QuestionComposer.module.css";

export type QuestionEditor = {
  sid: string;
  block: QuestionBlock;
  drafts: QuestionDrafts;
  live: boolean;
  onAnswer: (id: string, text: string, option: number | null, skip: boolean, qid?: string) => boolean;
};

type Props = QuestionEditor & {
  original: string;
  hasFiles: boolean;
  online: boolean;
  reconnect: ReactNode;
  sideDisabled: string;
  sendSide: (text: string) => boolean;
};

// This editor occupies the composer slot but never writes into its message,
// attachments, history or mentions. Only the question reply goes on the wire.
export function QuestionComposer({ sid, block, drafts, live, onAnswer, original, hasFiles,
  online, reconnect, sideDisabled, sendSide }: Props) {
  const t = useTranslations("composer.questionEditor");
  const ask = useTranslations("composer.askUser");
  const btw = useTranslations("chat.btw");
  const [draft, setDraft] = useState(() => restoreDraft(drafts, sid, block));
  const [confirmSkip, setConfirmSkip] = useState(false);
  const [showOriginal, setShowOriginal] = useState(false);
  const [side, setSide] = useState<BtwMode>(false);
  const [sideText, setSideText] = useState("");
  const [failed, setFailed] = useState(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const heading = useId();
  const moving = useRef(false);
  const { rows, open, missing, index, complete } = progress(block, draft);
  const multi = rows.length > 1;
  const review = multi && draft.review && complete;
  const current = rows[index];
  const answer = draft.answers[index];
  const editable = !side && !confirmSkip && !review && !showOriginal && open.length > 0;
  const choices = current.options?.length
    ? current.options.map((o, i) => ({ label: optionLabel(o), index: i }))
    : current.allowFreeText ? parseInlineOptions(current.question).map(label => ({ label, index: null })) : [];
  const ready = online && live && open.length > 0;
  const hasOriginal = !!original || hasFiles;
  const redirect = !multi && !current.allowFreeText;
  const showText = side || (editable && (current.allowFreeText || redirect));
  const last = missing.every(i => i === index);
  const canAdvance = !!hasAnswer(answer) && (multi || ready);
  const disabled = side ? !online || !!sideDisabled || !sideText.trim()
    : review || confirmSkip ? !ready : !canAdvance;

  useEffect(() => {
    if (body.current) body.current.scrollTop = 0;
    if (moving.current) {
      moving.current = false;
      // Move only after explicit navigation. A new question must not steal
      // focus from another panel or make a repeated Enter submit the group.
      (textarea.current ?? body.current)?.focus({ preventScroll: true });
    }
  }, [index, review, confirmSkip, showOriginal, side]);

  function save(next: Draft) {
    setFailed(false);
    moving.current = draft.index !== next.index || draft.review !== next.review;
    drafts.set(sid, { id: block.id!, qid: block.qid, draft: next });
    setDraft(next);
  }
  function send(text: string, option: number | null, skip = false) {
    if (!ready || !block.id) return;
    if (onAnswer(block.id, text, option, skip, block.qid)) drafts.delete(sid);
    else setFailed(true);
  }
  function setAnswer(next: Answer, advance = false) {
    const edited = { ...draft, index, answers: { ...draft.answers, [index]: next } };
    save(advance ? advanceDraft(block, edited) : edited);
  }
  function nextStep() {
    if (disabled || showOriginal) return;
    if (side) {
      if (!sendSide(sideText.trim())) { setFailed(true); return; }
      setSide(false); setSideText(""); setFailed(false);
    } else if (confirmSkip) send("", null, true);
    else if (review) {
      const data = packAnswers(block, draft);
      if (data) send(data, null);
    } else if (multi) save(advanceDraft(block, { ...draft, index }));
    else send(answer.text.trim(), answer.optionIndex);
  }
  function changeText(value: string) {
    const edit = editBtwDraft(value, side, !sideDisabled);
    if (edit.mode) {
      setSide(edit.mode); setSideText(edit.text);
    } else {
      setSide(false); setAnswer({ text: edit.text, optionIndex: null });
    }
  }
  const action = side ? btw("sendAria") : confirmSkip ? t("skipConfirm") : review ? t("submit", { count: open.length })
    : multi ? (last ? t("review") : t("next")) : redirect ? t("redirect") : t("answer");
  const compactReply = !multi && !side && !showOriginal && !redirect && !hasOriginal && online && !failed;
  const badge = multi && !side && !confirmSkip && !showOriginal;
  return (
    <div data-question-composer={multi ? "multi" : "single"} data-waiting-turn tabIndex={-1} data-operation-state="waiting" className={styles.editor}>
      <div className={styles.header} data-testid={side ? "composer-btw-badge" : undefined}>
        <CircleHelp size={16} aria-hidden className="shrink-0" />
        <strong className="min-w-0 flex-1 truncate font-medium" title={block.header}>
          {side ? btw("badge") : showOriginal ? t("original") : confirmSkip ? t("skipAll")
            : review ? t("review") : block.header || t("answering")}
        </strong>
        {badge && <span role="status" className="shrink-0 text-xs text-muted">
          {t("progress", { count: open.length - missing.length, total: open.length })}
        </span>}
        {side || showOriginal ? (
          <button type="button" aria-label={side ? btw("exitMode") : t("back")} onClick={() => {
            setSide(false); setShowOriginal(false); setFailed(false);
          }}><X size={16} /></button>
        ) : !confirmSkip && (
          <button type="button" className="text-muted" disabled={!ready} title={ask("skip")}
            onClick={() => multi ? setConfirmSkip(true) : send("", null, true)}>
            {multi ? t("skipAll") : t("skip")}
          </button>
        )}
      </div>
      <div ref={body} tabIndex={-1} className={styles.body}>
        {side ? null : showOriginal ? (
          <div className="whitespace-pre-wrap">{original}{hasFiles && <p>{t("filesSaved")}</p>}</div>
        ) : confirmSkip ? <p>{t("skipWarning")}</p> : review ? (
          <div className="divide-y divide-line">
            {rows.map((row, i) => {
              const closed = block.closedRows?.[i];
              return <button type="button" key={i} disabled={!!closed} className="flex w-full items-center gap-2 py-1 text-left"
                onClick={() => save({ ...draft, index: i, review: false })}>
                <span className="min-w-0 flex-1">
                  <span className="block text-muted">{i + 1}. {row.header || row.question}</span>
                  <span className="block whitespace-pre-wrap">{closed ? ask(closed === "skipped" ? "skippedRelay" : closed) : draft.answers[i].text}</span>
                </span>
                {!closed && <span className="shrink-0 text-violet">{t("edit")}</span>}
              </button>;
            })}
          </div>
        ) : (
          <>
            {multi && block.question.trim() && <Markdown text={block.question} />}
            {multi && <div role="group" aria-label={t("navigation")} className={styles.steps}>
              {rows.map((row, i) => (
                <button type="button" key={i} aria-current={i === index ? "step" : undefined}
                  disabled={!!block.closedRows?.[i]} title={row.question}
                  onClick={() => save({ ...draft, index: i, review: false })}>
                  {(block.closedRows?.[i] || hasAnswer(draft.answers[i])) && <Check size={13} />}
                  {i + 1}<span className="truncate">{row.header}</span>
                </button>
              ))}
            </div>}
            <div id={heading} aria-live="polite" className={`selectable ${styles.prompt}`}>
              <Markdown text={current.question} />
            </div>
            <div className={styles.choices} data-count={choices.length}>
              {choices.map((choice, i) => (
                <button key={i} type="button" aria-pressed={multi ? answer?.optionIndex === choice.index && answer?.text === choice.label : undefined}
                  disabled={!multi && !ready} onClick={() => {
                    if (multi) setAnswer({ text: choice.label, optionIndex: choice.index }, true);
                    else send(choice.label, choice.index);
                  }}>
                  <span>{choice.label}</span>
                  <ChevronRight aria-hidden size={14} />
                </button>
              ))}
            </div>
          </>
        )}
      </div>
      <div className={compactReply ? styles.inlineReply : styles.reply}>
        {showText && <textarea ref={textarea} rows={compactReply ? 1 : 2} data-btw-mode={side ? "1" : undefined}
          aria-label={side ? btw("sendAria") : redirect ? t("redirect") : t("answer")} aria-describedby={side ? undefined : heading}
          value={side ? sideText : answer?.optionIndex == null ? answer?.text ?? "" : ""}
          placeholder={side ? btw("placeholder") : redirect ? t("redirectHint") : choices.length ? t("other") : t("placeholder")}
          onChange={e => {
            if ((e.nativeEvent as InputEvent).isComposing) {
              if (side) setSideText(e.target.value);
              else setAnswer({ text: e.target.value, optionIndex: null });
            } else changeText(e.target.value);
          }} onKeyDown={e => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (side && e.key === "Escape") { e.preventDefault(); setSide(false); return; }
            if (e.key !== "Enter" || e.shiftKey) return;
            e.preventDefault();
            if (!e.repeat) nextStep();
          }} />}
        {failed && <p role="alert" className="text-red">{side ? btw("sendFailed") : t("failed")}</p>}
        <div className={styles.controls}>
          {!online && reconnect}
          {showOriginal ? <button type="button" onClick={() => setShowOriginal(false)}>{t("back")}</button> : <>
            {!confirmSkip && <button type="button" data-testid="composer-btw-toggle" aria-label={btw("toggleAria")}
              title={sideDisabled || btw("toggleTitle")} aria-pressed={!!side} disabled={!side && !!sideDisabled}
              onClick={() => {
                setSide(!side); setFailed(false);
                requestAnimationFrame(() => textarea.current?.focus({ preventScroll: true }));
              }}>
              <MessageCircleQuestion size={16} />
            </button>}
            {hasOriginal && !side && !confirmSkip && <button type="button" className="text-muted" onClick={() => setShowOriginal(true)}>{t("original")}</button>}
            {confirmSkip ? <button type="button" onClick={() => setConfirmSkip(false)}>{t("cancel")}</button>
              : editable && multi && open.indexOf(index) > 0 && <button type="button"
                onClick={() => save({ ...draft, index: open[open.indexOf(index) - 1], review: false })}>{t("previous")}</button>}
            <span className="flex-1" />
            {showText && !compactReply && <span className={styles.hint}>{t("hint", { action })}</span>}
            {(showText || multi) && <button type="button" className={styles.primary} data-testid={side ? "composer-btw-send" : "question-next"}
              title={compactReply ? t("hint", { action }) : undefined} disabled={disabled} onClick={nextStep}>
              {action}{compactReply && <ArrowUp aria-hidden size={15} />}
            </button>}
          </>}
        </div>
      </div>
    </div>
  );
}
