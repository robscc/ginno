import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkGfm from "remark-gfm";

const parser = unified().use(remarkParse).use(remarkGfm).freeze();
export type Piece = { start: number; source: string };
export type MarkdownPlan = { source: string; stable: Piece[]; tail: Piece };

// Only accelerate column-zero fences with a literal info string. Keep
// nested fences and diagrams on the normal renderer. The first matching
// closer must be the last non-blank line to canonicalize a closed block.
const openerPattern = /^(`{3,}|~{3,})[ \t]*([\w+-]*)[ \t]*\n/;
export function fenceInfo(source: string): { open: true; header: number } | { open: false } | undefined {
  const opener = openerPattern.exec(source);
  if (!opener || opener[2] === "mermaid" || /[\r\0\u2028\u2029]/.test(source)) return;
  const body = source.slice(opener[0].length);
  const closer = new RegExp(`^ {0,3}${opener[1][0]}{${opener[1].length},}[ \\t]*$`, "m").exec(body);
  if (!closer) return { open: true, header: opener[0].length };
  if (/^[ \t\n]*$/.test(body.slice(closer.index + closer[0].length))) return { open: false };
}

// No inline syntax, entities, GFM autolinks, indentation or line breaks.
export function literalParagraph(source: string) {
  return source.length >= 2048 && /^[\p{L}\p{N}][\p{L}\p{N} ，。！？、；：,!?-]*$/u.test(source);
}

export function literalTable(source: string) {
  if (source.length < 512 || !source.startsWith("|") || /[^\p{L}\p{N} |\n,，。!?-]/u.test(source)) return;
  const lines = source.trimEnd().split("\n");
  const cols = lines[0].split("|").length - 2;
  if (cols < 1 || !/^\|(?: *-+ *\|)+ *$/.test(lines[1] ?? "")) return;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line.startsWith("|")) return;
    const complete = line.trimEnd().endsWith("|");
    if (!complete && i !== lines.length - 1) return;
    const count = line.split("|").length - (complete ? 2 : 1);
    if (count !== cols && (i !== lines.length - 1 || count > cols)) return;
  }
  return { cols, lines };
}

/** The parser, not a blank-line regexp, decides what is top level. Keep
 * containers intact, including loose lists, lazy continuations and HTML.
 * A definition anywhere can change inline parsing even before the definition.
 * The guard also covers multi-line labels and definitions inside containers. */
export function planMarkdown(source: string, previous?: MarkdownPlan): MarkdownPlan {
  const whole = { source, stable: [], tail: { start: 0, source } };
  if (/\]:|\[\^|\r|\uFEFF/.test(source)) return whole;
  const prior = previous && source.startsWith(previous.source) ? previous : undefined;
  let start = prior?.tail.start ?? 0;
  const tail = source.slice(start);
  const stable = prior?.stable ?? [];
  const unchanged = { source, stable, tail: { start, source: tail } };
  if (!/\n[ \t]*\n\S|\n(?:`{3,}|~{3,})/.test(tail) || fenceInfo(tail)) return unchanged;
  // Large snapshots of prose would otherwise build two full syntax trees
  // on mount. If EVERY non-empty line starts with a letter, no line can
  // open a container, HTML block, definition, heading, fence or GFM table
  // delimiter. Inline syntax cannot cross a paragraph boundary. Batch
  // these proven paragraphs, leaving the last one mutable (e.g. Setext).
  if (tail.length >= 4096 && !tail.startsWith("\n") && !/^[^\p{L}\n]/mu.test(tail)) {
    const pieces = stable.slice();
    const gaps = tail.matchAll(/\n{2,}(?=\p{L})/gu);
    let boundary = start;
    for (const gap of gaps) {
      boundary = unchanged.tail.start + gap.index + gap[0].length;
      if (boundary - start < 4096) continue;
      pieces.push({ start, source: source.slice(start, boundary) });
      start = boundary;
    }
    if (boundary > start) pieces.push({ start, source: source.slice(start, boundary) });
    return { source, stable: pieces, tail: { start: boundary, source: source.slice(boundary) } };
  }
  const nodes = parser.parse(tail).children;
  const next = stable.slice();
  for (let i = 1; i < nodes.length; i++) {
    const offset = nodes[i].position?.start.offset;
    const end = nodes[i - 1].position?.end.offset;
    if (offset === undefined || end === undefined) continue;
    const gap = tail.slice(end, offset);
    // An unindented fenced block can interrupt a paragraph without a
    // blank line. Only split when the AST confirms it at root level.
    const fence = gap === "\n" && (
      (nodes[i].type === "code" && openerPattern.test(tail.slice(offset))) ||
      (nodes[i - 1].type === "code" && fenceInfo(tail.slice(start - unchanged.tail.start, end))?.open === false)
    );
    if (!fence && !/^\n[ \t\n]*\n$/.test(gap)) continue;
    // A final '-' may still become a sibling list item. Wait for its line
    // to settle unless it already begins with ordinary text.
    if (!/\p{L}/u.test(tail[offset]) && tail.indexOf("\n", offset) < 0) continue;
    const boundary = unchanged.tail.start + offset;
    next.push({ start, source: source.slice(start, boundary) });
    start = boundary;
  }
  return next.length === stable.length ? unchanged : { source, stable: next, tail: { start, source: source.slice(start) } };
}
