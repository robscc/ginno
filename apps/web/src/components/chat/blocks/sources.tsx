"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { Archive, BookMarked, ChevronDown, Globe, Link2 } from "lucide-react";
import type { WikiPage } from "@/lib/types";
import { kbWikiArchiveWeb, type WikiSourceTarget } from "@/lib/api/knowledge";
import { useTranslations } from "next-intl";
import { useChatT, useEventI18nText } from "./i18n";
import type { Block, SourceItem } from "./types";

// Non-global: used by .test()/.match() (a /g regex there would be stateful).
const CITATION_BLOCK_RE =
  /<\s*ginno_(?:wiki_)?citations\s*>([\s\S]*?)<\s*\/\s*ginno_(?:wiki_)?citations\s*>/i;
// Global variants for replace(): strip ALL blocks, including a truncated one
// whose closing tag never arrived (model output cut off inside the block).
const CITATION_BLOCK_RE_G = new RegExp(CITATION_BLOCK_RE.source, "gi");
const CITATION_UNCLOSED_RE = /<\s*ginno_(?:wiki_)?citations\b[^>]*>[\s\S]*$/i;
const CITATION_OPEN_RE = /<\s*ginno_(?:wiki_)?citations/i;
// web_search tool output lines: "[s1] Title — host\n    https://url"
const WEB_RESULT_RE = /\[(s\d+)\][^\n]*\n\s+(https?:\/\/\S+)/g;

/** Tolerantly parse a trailing ``<ginno_citations>`` block (mirror of the
 * runtime parser — history text is already stripped, this covers live text). */
export function parseSources(text: string): SourceItem[] {
  const bodies = Array.from(text.matchAll(CITATION_BLOCK_RE_G), match => match[1]);
  if (!bodies.length) return [];
  const items: SourceItem[] = [];
  const seen = new Set<string>();
  for (const raw of bodies.join("\n").split("\n")) {
    let line = raw.trim();
    if (!line) continue;
    let note = "";
    // Brackets optional: contract is note=[…] but models often emit note=… —
    // accept both so the note splits off and web refs stay clean, openable URLs.
    const nm = line.match(/\|\s*note\s*=\s*\[?(.*?)\]?\s*$/i);
    if (nm) {
      note = nm[1].trim();
      line = line.slice(0, nm.index).trimEnd();
    }
    let kind: string, ref: string;
    const bar = line.indexOf("|");
    if (bar < 0) {
      kind = "wiki";
      ref = line;
    } else {
      kind = line.slice(0, bar).trim().toLowerCase();
      ref = line.slice(bar + 1).trim();
      // Contract is note=[…], but models also emit a bare description segment
      // (`web|https://…|why cited` — GLM does this on every turn). Without
      // peeling it off the ref stops being a URL and the row never opens.
      if (!note && ref.includes("|")) {
        const rbar = ref.indexOf("|");
        note = ref
          .slice(rbar + 1)
          .trim()
          .replace(/^\[|\]$/g, "")
          .trim();
        ref = ref.slice(0, rbar).trim();
      }
    }
    if ((kind !== "wiki" && kind !== "web") || !ref) continue;
    const key = `${kind}:${ref.toLowerCase()}`;
    if (seen.has(key)) continue;
    seen.add(key);
    items.push({ kind: kind as SourceItem["kind"], ref, note });
    if (items.length >= 20) break;
  }
  return items;
}

export function stripSources(text: string): string {
  return text
    .replace(CITATION_BLOCK_RE_G, "")
    .replace(CITATION_UNCLOSED_RE, "")
    .replace(/\s+$/, "");
}

/** Build an sN → URL map from the web_search tool outputs in a block list.
 * The citation contract lets the model cite by id (`web|s3`); the id only
 * means anything next to the tool result that minted it, so resolve it here
 * (both live transcripts and history carry the tool blocks). */
export function webRefMap(blocks: Block[]): Record<string, string> {
  const map: Record<string, string> = {};
  for (const b of blocks) {
    if (b.kind !== "tool" || b.name !== "web_search" || !b.content) continue;
    WEB_RESULT_RE.lastIndex = 0;
    let m: RegExpExecArray | null;
    while ((m = WEB_RESULT_RE.exec(b.content)) !== null) {
      map[m[1].toLowerCase()] = m[2];
    }
  }
  return map;
}

/** Replace `web|sN` refs with their resolved URL (leaves others untouched). */
export function resolveSourceRefs(items: SourceItem[], map: Record<string, string>): SourceItem[] {
  return items.map((s) => {
    if (s.kind === "web" && /^s\d+$/i.test(s.ref)) {
      const url = map[s.ref.toLowerCase()];
      if (url) return { ...s, ref: url };
    }
    return s;
  });
}

/** While streaming, hide an in-flight (not yet closed) citation block so the
 * raw machine text never flashes; the closed block folds into SourcesBlock. */
export function maskPartialSources(text: string): string {
  if (CITATION_BLOCK_RE.test(text)) return text;
  const m = text.match(CITATION_OPEN_RE);
  if (m) return text.slice(0, m.index).trimEnd();
  // A streaming chunk may end halfway through the opening tag.
  const start = text.lastIndexOf("<");
  if (start < 0) return text;
  const suffix = text.slice(start).replace(/^<\s*/, "<").toLowerCase();
  return ["<ginno_citations>", "<ginno_wiki_citations>"].some(tag => tag.startsWith(suffix))
    ? text.slice(0, start).trimEnd() : text;
}

/** Centered, de-emphasized system row for context chips.
 *  `onDismiss`（可选）：逐条 × 关闭（2026-11-05 用户反馈「已清理 N 条」横幅
 *  一直杵着没法关）——不传则与旧行为完全一致（PinStream 等调用方）。 */
export function contextDisplayText(
  block: Extract<Block, { kind: "context" }>,
  eventText: ReturnType<typeof useEventI18nText>,
): string {
  return eventText(block, block.text);
}

export function ContextBlocks({
  blocks,
  onDismiss,
  blockOffset = 0,
}: {
  blocks: Block[];
  blockOffset?: number;
  onDismiss?: (block: Extract<Block, { kind: "context" }>) => void;
}) {
  const evText = useEventI18nText();
  const { tc } = useChatT();
  if (!blocks.some((b) => b.kind === "context")) return null;
  return (
    <div className="flex flex-col items-center gap-1">
      {blocks.map((b, i) => b.kind === "context" && (
        <div
          key={i}
          data-block-idx={blockOffset + i}
          className="group relative selectable max-w-[85%] whitespace-pre-wrap rounded-lg border border-line/60 bg-card/40 px-3 py-1.5 text-center text-xs leading-relaxed text-muted"
        >
          {/* 事件契约：i18n_key 命中即翻译，否则原样直显 text（历史会话兼容） */}
          {contextDisplayText(b, evText)}
          {onDismiss && (
            <button
              onClick={() => onDismiss(b)}
              aria-label={tc("sources.dismissAria")}
              className="absolute -right-1.5 -top-1.5 flex h-4 w-4 pointer-events-none opacity-0 focus-visible:pointer-events-auto focus-visible:opacity-100 items-center justify-center rounded-full border border-line bg-base text-[9px] leading-none text-faint hover:text-txt group-hover:pointer-events-auto group-hover:opacity-100"
            >
              ×
            </button>
          )}
        </div>
      ))}
    </div>
  );
}

/** Web-hostname label for a citation ref (falls back to the ref itself). */
function hostOf(ref: string): string {
  try {
    return new URL(ref).hostname.replace(/^www\./, "");
  } catch {
    return ref;
  }
}

/** Normalize a wiki ref for matching — frontend mirror of the runtime's
 * `_norm_wiki_ref`: `./` as a SEGMENT prefix, leading slashes, optional `.md`,
 * case-insensitive (models cite paths or titles with drift). */
export function normWikiRef(ref: string): string {
  let r = ref.trim();
  while (r.startsWith("./")) r = r.slice(2);
  r = r.replace(/^\/+/, "");
  r = r.replace(/\.(?:md|markdown)$/i, "");
  return r.toLowerCase();
}

/** Legacy rows carry only ref. Distinguish a unique match from a title collision. */
export function matchWikiPages(pages: WikiPage[], ref: string): WikiPage[] {
  const key = normWikiRef(ref);
  const exact = key ? pages.filter(page => normWikiRef(page.path) === key) : [];
  return exact.length ? exact : pages.filter(page => page.title.trim().toLowerCase() === ref.trim().toLowerCase());
}

export function wikiSourceHref(target: WikiSourceTarget, sessionId?: string | null): string {
  const query = new URLSearchParams({ page: target.identity });
  if (target.vault_id) query.set("vault", target.vault_id);
  if (sessionId) query.set("fromSession", sessionId);
  if (target.title) query.set("title", target.title);
  return `/kb?${query}`;
}

function ArchiveSource({ url, sessionId }: { url: string; sessionId?: string | null }) {
  const t = useTranslations("kb.archive");
  const router = useRouter();
  const [pending, setPending] = useState(false);
  const [result, setResult] = useState<Awaited<ReturnType<typeof kbWikiArchiveWeb>>>();

  async function archive() {
    setPending(true);
    setResult(undefined);
    try {
      setResult(await kbWikiArchiveWeb(url));
    } catch {
      setResult({ ok: false });
    } finally {
      setPending(false);
    }
  }

  function openArchive(page: string) {
    const href = wikiSourceHref({ identity: page, vault_id: result?.vault_id }, sessionId);
    router.push(`${href}&draft=1`);
  }

  if (result?.ok && result.page) return (
    <div className="mt-1 flex flex-wrap gap-2">
      <span role="status" className="text-muted">{t(result.reused ? "exists" : result.truncated ? "truncated" : "done")}</span>
      <button type="button" className="text-violet underline" onClick={() => openArchive(result.page!)}>{t("open")}</button>
    </div>
  );
  return (
    <div className="mt-1 flex flex-wrap items-center gap-2">
      <button type="button" disabled={pending} onClick={() => void archive()}
        className="inline-flex items-center gap-1 rounded border border-line px-1.5 py-1 text-muted hover:text-txt disabled:opacity-50">
        <Archive size={13} aria-hidden />{t(pending ? "saving" : "save")}
      </button>
      {result && !result.ok && (
        <span role="alert" className="text-red">{t(result.code === "raw_required" ? "rawRequired"
          : result.code === "vault_changed" ? "vaultChanged" : "failed")}</span>
      )}
    </div>
  );
}

export function SourcesBlock({ items, sessionId }: { items: SourceItem[]; sessionId?: string | null }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<number | null>(null);
  const [legacy, setLegacy] = useState<Record<number, WikiSourceTarget[] | "error">>({});
  const router = useRouter();
  const { tc } = useChatT();
  if (!items.length) return null;

  async function openWeb(url: string, index: number) {
    setBusy(index);
    try {
      const { openExternal } = await import("@/lib/runtime");
      if (!(await openExternal(url)).ok) window.open(url, "_blank", "noopener");
    } catch {
      window.open(url, "_blank", "noopener");
    } finally {
      setBusy(null);
    }
  }

  async function openLegacy(ref: string, index: number) {
    setBusy(index);
    try {
      const { kbWikiList } = await import("@/lib/runtime");
      const list = await kbWikiList();
      if (!list.ok) throw new Error("wiki unavailable");
      const matches = matchWikiPages(list.pages ?? [], ref).map(page => ({
        identity: page.path, title: page.title, modified: page.modified, vault_id: list.vault_id,
      }));
      if (matches.length === 1) router.push(wikiSourceHref(matches[0], sessionId));
      else setLegacy(previous => ({ ...previous, [index]: matches }));
    } catch {
      setLegacy(previous => ({ ...previous, [index]: "error" }));
    } finally {
      setBusy(null);
    }
  }

  const linkStyle = "break-words text-left text-txt underline decoration-line underline-offset-2 hover:text-violet disabled:opacity-50";
  return (
    <div className="mt-2 rounded-lg border border-line/60 bg-card/40 text-xs">
      <button type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}
        className="flex w-full items-center gap-1.5 px-3 py-1.5 text-left text-muted hover:text-txt">
        <Link2 aria-hidden className="h-3.5 w-3.5 shrink-0" />
        <span>{tc("sources.title", { count: items.length })}</span>
        <ChevronDown aria-hidden className={`ml-auto h-3.5 w-3.5 transition-transform ${open ? "rotate-180" : ""}`} />
      </button>
      {open && (
        <ul className="flex flex-col gap-1 border-t border-line/50 px-2 py-1.5">
          {items.map((source, index) => {
            const web = source.kind === "web";
            const href = source.identity || source.ref;
            const label = web ? hostOf(href) : source.title || source.ref;
            const Icon = web ? Globe : BookMarked;
            const checkedLegacy = legacy[index];
            const candidates = source.candidates || (Array.isArray(checkedLegacy) ? checkedLegacy : []);
            const status = source.status;
            const wikiTarget = source.identity ? { ...source, identity: source.identity } : null;
            return (
              <li key={`${source.kind}:${source.ref}:${index}`} className="flex items-start gap-2 rounded-md px-1.5 py-1">
                <Icon aria-hidden className={`mt-0.5 h-3.5 w-3.5 shrink-0 ${web ? "text-blue" : "text-violet"}`} />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    {web && /^https?:\/\//i.test(href) ? (
                      <button type="button" disabled={busy === index} onClick={() => void openWeb(href, index)} className={linkStyle}>{label}</button>
                    ) : !web && wikiTarget ? (
                      <button type="button" onClick={() => router.push(wikiSourceHref(wikiTarget, sessionId))} className={linkStyle}>{label}</button>
                    ) : !web && !status && !Array.isArray(checkedLegacy) ? (
                      <button type="button" onClick={() => void openLegacy(source.ref, index)} disabled={busy === index} className={linkStyle}>{label}</button>
                    ) : <span className="break-words text-txt">{label}</span>}
                    {!web && status && (
                      <span className="rounded border border-line px-1 text-[11px] text-muted">
                        {tc(`sources.${status}`)}
                      </span>
                    )}
                  </div>
                  {!web && wikiTarget && <div className="break-all text-muted">{wikiTarget.identity}</div>}
                  {source.note && <div className="break-words text-muted">{source.note}</div>}
                  {web && /^https?:\/\//i.test(href) && <ArchiveSource url={href} sessionId={sessionId} />}
                  {!web && candidates.length > 0 && (
                    <ul className="mt-1 space-y-1 border-l border-line pl-2">
                      {candidates.map(candidate => (
                        <li key={`${candidate.vault_id}:${candidate.identity}`}>
                          <button type="button" onClick={() => router.push(wikiSourceHref(candidate, sessionId))} className={linkStyle}>
                            <span className="break-all">{candidate.identity}</span>
                            {!!candidate.modified && <span className="ml-2 text-muted">{new Date(candidate.modified * 1000).toLocaleDateString()}</span>}
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                  {checkedLegacy === "error" && <p role="alert" className="text-muted">{tc("sources.loadFailed")}</p>}
                  {!web && (status === "unverified" || (Array.isArray(checkedLegacy) && !checkedLegacy.length)) && (
                    <button type="button" className={linkStyle} onClick={() => router.push(`/kb?q=${encodeURIComponent(source.ref)}${sessionId ? `&fromSession=${encodeURIComponent(sessionId)}` : ""}`)}>
                      {tc("sources.findInLibrary")}
                    </button>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
