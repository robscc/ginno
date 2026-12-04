import { useTranslations } from "next-intl";
import type { WikiSearchResult } from "@/lib/types";

function highlight(text: string, terms: string[]) {
  if (!terms.length) return text;
  const escaped = terms.map(term => term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  return text.split(new RegExp(`(${escaped.join("|")})`, "gi")).map((part, i) =>
    i % 2 ? <mark key={i} className="rounded-sm bg-violet/15 text-violet">{part}</mark> : part);
}

export function SearchHit({ hit, query, selected, onOpen }: {
  hit: WikiSearchResult; query: string; selected: boolean; onOpen: () => void;
}) {
  const t = useTranslations("kb.search");
  const tokens = hit.matched_terms.filter(term => /^(title|tag|summary):/.test(term))
    .map(term => term.slice(term.indexOf(":") + 1)).filter(term => term.length > 1);
  const terms = Array.from(new Set([query.replace(/^tag:/, "").trim(), ...tokens].filter(Boolean)))
    .sort((a, b) => b.length - a.length);
  return (
    <article className={`rounded-xl border bg-card ${selected ? "border-violet/60" : "border-line"}`}>
      <button type="button" aria-current={selected || undefined} onClick={onOpen}
        className="block w-full space-y-1 rounded-xl p-3 text-left hover:bg-card2/50">
        <span className="block font-medium text-txt">{highlight(hit.title, terms)}</span>
        <span className="block break-all text-xs text-muted">{hit.path.split("/").join(" / ")}</span>
        <span className="block break-words text-sm text-txt">{highlight(hit.excerpt || hit.summary, terms)}</span>
      </button>
      <details className="px-3 pb-2 text-xs text-muted">
        <summary className="cursor-pointer">{t("details")}</summary>
        <p className="mt-1">{t("score", { score: Math.round(hit.score * 100) })}</p>
        {!!hit.matched_terms.length && <p>{t("matches", {
          terms: hit.matched_terms.map(term => term === "citation_history" ? t("citationHistory") : term).join(" · "),
        })}</p>}
      </details>
    </article>
  );
}
