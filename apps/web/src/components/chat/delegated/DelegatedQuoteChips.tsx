"use client";

import { MessagesSquare, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { delegatedHref, openDelegatedLink, type DelegatedQuote } from "@/lib/delegatedReferences";

export function DelegatedQuoteChips({ quotes, remove }: {
  quotes: readonly DelegatedQuote[]; remove: (quote: DelegatedQuote) => void;
}) {
  const t = useTranslations("delegatedChat");
  if (!quotes.length) return null;
  return <ul aria-label={t("draftQuotes")} className="mb-2 grid max-h-36 min-w-0 gap-1.5 overflow-auto">
    {quotes.map((quote) => <li key={delegatedHref(quote)} className="flex min-w-0 items-center rounded-md border border-line bg-violet/5">
      <button type="button" onClick={() => openDelegatedLink(quote)}
        className="flex min-w-0 flex-1 items-center gap-2 px-2 py-1 text-left hover:bg-hover">
        <MessagesSquare aria-hidden className="size-4 shrink-0 text-violet" />
        <span className="grid min-w-0 text-xs">
          <span className="truncate font-medium text-txt">{quote.peer} · {t(`event.${quote.kind}`)}</span>
          <span className="truncate text-muted">{quote.text}</span>
        </span>
      </button>
      <button className="shrink-0 p-2 text-muted hover:text-txt" type="button"
        aria-label={t("removeQuote", { peer: quote.peer })} onClick={() => remove(quote)}><X aria-hidden className="size-3.5" /></button>
    </li>)}
  </ul>;
}
