import { describe, expect, it } from "vitest";
import type { QuestionBlock } from "../blocks/types";
import { advanceDraft, hasAnswer, packAnswers, progress, restoreDraft, type Draft, type QuestionDrafts } from "./questionDraft";

const question: QuestionBlock = {
  kind: "question", status: "pending", id: "call", qid: "local", question: "", options: [], allowFreeText: true,
  multi: true, questions: [
    { question: "Which?", options: ["A", "B"], allowFreeText: true },
    { question: "Range?", options: ["All", "Some"], allowFreeText: false },
    { question: "Name?", options: [], allowFreeText: true },
  ],
};
const first = { text: "A", optionIndex: 0 };
const second = { text: "Some", optionIndex: 1 };
const last = { text: "  daily  ", optionIndex: null };
const filled: Draft = { index: 2, answers: { 0: first, 1: second, 2: last }, review: false };

describe("question draft", () => {
  it("wraps to skipped questions and goes to review only once complete", () => {
    const partial = { ...filled, answers: { 2: last } };
    expect(advanceDraft(question, partial)).toMatchObject({ index: 0, review: false });
    expect(packAnswers(question, partial)).toBeNull();
    expect(advanceDraft(question, { ...partial, index: 0, answers: { 2: last, 0: first } }).index).toBe(1);
    expect(advanceDraft(question, { ...filled, index: 1 }).review).toBe(true);
    expect(JSON.parse(packAnswers(question, filled)!)).toEqual([
      { answer: "A", option_index: 0, skip: false },
      { answer: "Some", option_index: 1, skip: false },
      { answer: "daily", option_index: null, skip: false },
    ]);
  });
  it("never mistakes a blank reply or a single question for a group", () => {
    expect(hasAnswer({ optionIndex: null, text: "  \n" })).toBe(false);
    expect(hasAnswer({ optionIndex: 0, text: "" })).toBe(true);
    expect(packAnswers({ ...question, multi: false }, filled)).toBeNull();
  });
  it("excludes resolved rows while preserving their wire indices", () => {
    const relay: QuestionBlock = { ...question, closedRows: { 2: "answered" } };
    expect(progress(relay, filled)).toMatchObject({ index: 0, open: [0, 1], complete: true });
    expect(JSON.parse(packAnswers(relay, filled)!)[2]).toEqual({ skip: true });
    expect(packAnswers({ ...question, closedRows: { 0: "skipped", 1: "answered", 2: "cancelled" } }, filled)).toBeNull();
  });
  it("restores only this session and call, allowing a later qid to bind", () => {
    const cache: QuestionDrafts = new Map([["a", { id: "call", qid: "local", draft: filled }]]);
    expect(restoreDraft(cache, "b", question).answers).toEqual({});
    expect(restoreDraft(cache, "a", { ...question, id: "different" }).answers).toEqual({});
    expect(restoreDraft(cache, "a", { ...question, qid: "different" }).answers).toEqual({});
    expect(restoreDraft(cache, "a", { ...question, qid: undefined })).toBe(filled);
    expect(restoreDraft(cache, "a", question)).toBe(filled);
  });
});
