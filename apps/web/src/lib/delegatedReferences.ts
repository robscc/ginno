import type { DelegatedEvent, DelegatedHost, DelegatedSnapshot } from "@/lib/api/delegatedChat";

export const DELEGATED_VIEW = "/delegated-view";
export const DELEGATED_LINK_EVENT = "ginno:delegated-link";
export const DELEGATED_WINDOW_CHANNEL = "ginno:delegated-window";
export const MAX_DELEGATED_QUOTES = 8;

export type DelegatedAddress = DelegatedHost & { mandate_id: string; source?: number | "result" };
export type DelegatedQuote = DelegatedAddress & {
  source: number | "result";
  kind: "incoming" | "outgoing" | "self" | "result";
  peer: string;
  text: string;
};

export function delegatedHref({ project_slug, session_id, mandate_id, source }: DelegatedAddress) {
  const query = new URLSearchParams({ project_slug, session_id, mandate_id });
  if (source !== undefined) query.set("source", String(source));
  return `${DELEGATED_VIEW}?${query}`;
}

export function parseDelegatedHref(href: unknown): DelegatedAddress | undefined {
  if (typeof href !== "string" || !href.startsWith(`${DELEGATED_VIEW}?`) || href.length > 1200 || href.includes("#")) return;
  const params = new URLSearchParams(href.slice(DELEGATED_VIEW.length + 1));
  if ([...params.keys()].some((key) => !["project_slug", "session_id", "mandate_id", "source"].includes(key)
    || params.getAll(key).length !== 1)) return;
  const project_slug = params.get("project_slug");
  const session_id = params.get("session_id");
  const mandate_id = params.get("mandate_id");
  const source = params.get("source");
  if (!project_slug || !session_id || !mandate_id || !/^[a-f0-9]{32}$/.test(mandate_id)
    || [project_slug, session_id].some((part) => part.length > 160 || part === "." || part === ".." || /[/\\\s]/.test(part))) return;
  if (source === "result") return { project_slug, session_id, mandate_id, source };
  if (source === null) return { project_slug, session_id, mandate_id };
  if (!/^[1-9]\d{0,15}$/.test(source) || !Number.isSafeInteger(Number(source))) return;
  return { project_slug, session_id, mandate_id, source: Number(source) };
}

export function sameDelegatedHost(left: DelegatedHost | undefined, right: DelegatedHost | undefined) {
  return !!left && !!right && left.session_id === right.session_id && left.project_slug === right.project_slug;
}

export function delegatedSource(snapshot: DelegatedSnapshot, source: DelegatedAddress["source"]): DelegatedQuote | undefined {
  const { id: mandate_id, session_id, project_slug, peer_label: peer } = snapshot;
  const address = { mandate_id, session_id, project_slug, peer };
  if (source === "result") {
    if (!snapshot.contacts && snapshot.summary && (snapshot.phase === "finished" || snapshot.phase === "expired")) {
      return { ...address, source, kind: "result", text: snapshot.summary };
    }
    return;
  }
  const event: DelegatedEvent | undefined = snapshot.events.find(({ seq }) => seq === source);
  if (source === undefined || !event || !["incoming", "outgoing", "self"].includes(event.kind)) return;
  if (snapshot.contacts) {
    if (event.contact === undefined || !Number.isInteger(event.contact)) return;
    const sender = snapshot.contacts[event.contact];
    if (!sender) return;
    address.peer = sender.peer_label;
  }
  return { ...address, source, kind: event.kind as "incoming" | "outgoing" | "self", text: event.text };
}

export function appendDelegatedQuotes(text: string, quotes: readonly DelegatedQuote[]) {
  if (!quotes.length) return text;
  return [text, quotes.map((quote) => `[delegated-source](${delegatedHref(quote)})`).join("\n")].filter(Boolean).join("\n\n");
}

export function splitDelegatedQuotes(text: string) {
  const references: DelegatedAddress[] = [];
  const rest = text.split("\n").filter((line) => {
    const match = /^\[delegated-source\]\(([^\s()]{1,1200})\)$/.exec(line);
    const item = match && parseDelegatedHref(match[1]);
    if (!item || item.source === undefined || references.length >= MAX_DELEGATED_QUOTES) return true;
    references.push(item);
    return false;
  }).join("\n");
  return { text: references.length ? rest.trimEnd() : text, references };
}

/** The UI requests navigation only. The original session resolves the source again. */
export function openDelegatedLink(address: DelegatedAddress) {
  window.dispatchEvent(new CustomEvent(DELEGATED_LINK_EVENT, { detail: delegatedHref(address) }));
}
