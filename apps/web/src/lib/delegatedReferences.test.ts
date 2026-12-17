import { afterEach, describe, expect, it, vi } from "vitest";
import type { DelegatedSnapshot } from "./api/delegatedChat";
import {
  appendDelegatedQuotes, DELEGATED_LINK_EVENT, delegatedHref, delegatedSource,
  MAX_DELEGATED_QUOTES, openDelegatedLink, parseDelegatedHref, sameDelegatedHost,
  splitDelegatedQuotes, type DelegatedQuote,
} from "./delegatedReferences";

const owner = { project_slug: "工程", session_id: "review-session", mandate_id: "a".repeat(32) };
const incoming: DelegatedQuote = {
  ...owner, source: 7, kind: "incoming", peer: "林澈", text: "周五 14:30 可以。",
};
const snapshot: DelegatedSnapshot = {
  ...owner, id: owner.mandate_id, instance_id: "test", binding_ref: "contact-1",
  peer_label: incoming.peer, account_label: "工作账号", goal: "约评审", scope: "仅确认时间",
  mode: "review", profile: null, phase: "waiting", revision: 2, draft: null,
  question: null, summary: "已确认评审时间。",
  events: [
    { seq: 6, kind: "outgoing", text: "周五几点方便？" },
    { seq: 7, kind: "incoming", text: incoming.text },
    { seq: 8, kind: "private", text: "内部记录" },
  ],
};

afterEach(() => vi.unstubAllGlobals());

describe("delegated-chat sources", () => {
  it.each([undefined, 7, "result"] as const)("round-trips the owner and source %s through the local URL", (source) => {
    const href = delegatedHref({ ...owner, source });
    expect(href).toContain("project_slug=%E5%B7%A5%E7%A8%8B");
    expect(parseDelegatedHref(href)).toEqual(source === undefined ? owner : { ...owner, source });
  });

  it("attributes a quote to its binding and refuses ambiguous multi-contact sources", () => {
    const contacts = [snapshot, { ...snapshot, binding_ref: "other", peer_label: "李佳" }];
    const multi = { ...snapshot, contacts };
    expect(delegatedSource(multi, 7)).toBeUndefined();
    for (const contact of [1, 2, -1]) {
      const row = { ...multi, events: [{ ...snapshot.events[1], contact }] };
      expect(delegatedSource(row, 7)?.peer).toBe(contact === 1 ? "李佳" : undefined);
    }
  });

  const href = delegatedHref(owner);
  it.each([
    null, `${href}#speaker`, `https://example.test${href}`, `${href}&action=quote`,
    `${href}&session_id=another`, `${href}&source=0`, `${href}&source=9007199254740992`,
    delegatedHref({ ...owner, session_id: ".." }),
    delegatedHref({ ...owner, project_slug: "another/session" }),
    delegatedHref({ ...owner, mandate_id: "wrong-id" }),
  ])("rejects malformed or nonlocal links (%s)", (value) => {
    expect(parseDelegatedHref(value)).toBeUndefined();
  });

  it("requires both the project and session to match", () => {
    expect(sameDelegatedHost(owner, { ...owner })).toBe(true);
    expect(sameDelegatedHost(owner, { ...owner, session_id: "other-session" })).toBe(false);
    expect(sameDelegatedHost(owner, { ...owner, project_slug: "other-project" })).toBe(false);
    expect(sameDelegatedHost(undefined, owner)).toBe(false);
  });

  it("quotes public records and finished results while omitting private records", () => {
    expect(delegatedSource(snapshot, 7)).toEqual(incoming);
    expect(delegatedSource(snapshot, 6)).toMatchObject({ kind: "outgoing", text: "周五几点方便？" });
    expect(delegatedSource(snapshot, 8)).toBeUndefined();
    expect(delegatedSource(snapshot, 9)).toBeUndefined();
    expect(delegatedSource(snapshot, "result")).toBeUndefined();
    expect(delegatedSource({ ...snapshot, phase: "finished" }, "result")).toMatchObject({
      ...owner, source: "result", kind: "result", text: snapshot.summary,
    });
    expect(delegatedSource({ ...snapshot, phase: "expired", summary: null }, "result")).toBeUndefined();
  });

  it("preserves the typed draft and sends a source address for the quoted message", () => {
    const text = "可以改到 15:00 吗？";
    const encoded = appendDelegatedQuotes(text, [incoming]);
    expect(encoded).toBe(`${text}\n\n[delegated-source](${delegatedHref(incoming)})`);
    expect(splitDelegatedQuotes(encoded)).toEqual({ text, references: [{ ...owner, source: 7 }] });
    expect(appendDelegatedQuotes(text, [])).toBe(text);
    expect(splitDelegatedQuotes(appendDelegatedQuotes("", [incoming])).text).toBe("");
  });

  it("keeps owner-only and external link text and extracts at most eight references", () => {
    const plain = `[delegated-source](${href})\n[delegated-source](https://example.test/other)  `;
    expect(splitDelegatedQuotes(plain)).toEqual({ text: plain, references: [] });
    const quotes = Array.from({ length: MAX_DELEGATED_QUOTES + 1 }, (_, index) => ({ ...incoming, source: index + 1 }));
    const { references, text } = splitDelegatedQuotes(appendDelegatedQuotes("", quotes));
    expect(references.map(({ source }) => source)).toEqual([1, 2, 3, 4, 5, 6, 7, 8]);
    expect(text).toBe(`[delegated-source](${delegatedHref(quotes[8])})`);
  });

  it("dispatches the local address when a source link is opened", () => {
    const browser = new EventTarget();
    const listener = vi.fn();
    browser.addEventListener(DELEGATED_LINK_EVENT, listener);
    vi.stubGlobal("window", browser);
    openDelegatedLink(incoming);
    expect(listener).toHaveBeenCalledOnce();
    expect(listener.mock.calls[0][0].detail).toEqual(delegatedHref(incoming));
  });
});
