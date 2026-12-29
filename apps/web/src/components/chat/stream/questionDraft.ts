import type { QuestionBlock, QuestionSub } from "../blocks/types";

export type Answer = { text: string; optionIndex: number | null };
export type Draft = {
  index: number;
  answers: Record<number, Answer>;
  review: boolean;
};
export type QuestionDrafts = Map<string, { id: string; qid?: string; draft: Draft }>;

export function restoreDraft(cache: QuestionDrafts, sid: string, question: QuestionBlock): Draft {
  const saved = cache.get(sid);
  if (saved && saved.id === question.id && (!saved.qid || !question.qid || saved.qid === question.qid)) {
    return saved.draft;
  }
  return { index: 0, answers: {}, review: false };
}

export function questionRows(block: QuestionBlock): QuestionSub[] {
  return block.multi && block.questions && block.questions.length >= 2 ? block.questions : [block];
}

export function hasAnswer(answer?: Answer) {
  return answer?.optionIndex != null || !!answer?.text.trim();
}

// Keep the server's row indices even when a relay has already resolved a row.
export function progress(block: QuestionBlock, draft: Draft) {
  const rows = questionRows(block);
  const open = rows.map((_, i) => i).filter(i => !block.closedRows?.[i]);
  const missing = open.filter(i => !hasAnswer(draft.answers[i]));
  const index = open.includes(draft.index) ? draft.index : missing[0] ?? open[0] ?? 0;
  return { rows, open, missing, index, complete: open.length > 0 && !missing.length };
}

export function advanceDraft(block: QuestionBlock, draft: Draft): Draft {
  const { missing, index, complete } = progress(block, draft);
  return { ...draft, index: missing.find(i => i > index) ?? missing[0] ?? index, review: complete };
}

export function packAnswers(block: QuestionBlock, draft: Draft) {
  const { rows, complete } = progress(block, draft);
  if (!complete || rows.length < 2) return null;
  return JSON.stringify(rows.map((_, i) => {
    if (block.closedRows?.[i]) return { skip: true };
    const a = draft.answers[i];
    return { answer: a.text.trim(), option_index: a.optionIndex, skip: false };
  }));
}
