import type { ReadingPoint } from "@/lib/sessionReading";
import type { ChatMsg } from "../streamCore";

// A live bubble can acquire a checkpoint id on replay. A turn can have
// several parts, so only substitute an unambiguous row of the same role.
export function readingIndex(rows: ChatMsg[], point: ReadingPoint) {
  const exact = rows.findIndex(row => row.id === point.messageId);
  if (exact >= 0 || !point.turnId || !point.role) return exact;
  const matches = (row: ChatMsg) => row.turnId === point.turnId && row.role === point.role;
  const index = rows.findIndex(matches);
  return index >= 0 && !rows.some((row, i) => i !== index && matches(row)) ? index : -1;
}

export function needsResume(remaining: number, viewport: number, later: boolean) {
  return later || remaining > viewport + 2;
}

function blocks(row: HTMLElement) {
  return Array.from(row.querySelectorAll<HTMLElement>("[data-block-idx]"))
    .filter(block => block.getBoundingClientRect().height > 0);
}

function identity(row: ChatMsg) {
  return { messageId: row.id, turnId: row.turnId, role: row.role };
}

export function bookmark(element: HTMLElement, row: ChatMsg, top: number): ReadingPoint {
  const block = blocks(element).find(el => el.getBoundingClientRect().bottom > top);
  return {
    ...identity(row), block: block ? Number(block.dataset.blockIdx) : undefined,
    offset: element.getBoundingClientRect().top - top,
    blockOffset: block ? block.getBoundingClientRect().top - top : undefined,
  };
}

export function seenEnd(element: HTMLElement, row: ChatMsg): ReadingPoint {
  const block = blocks(element).at(-1);
  return {
    ...identity(row), block: block ? Number(block.dataset.blockIdx) : undefined,
    chars: (block ?? element).textContent?.length ?? 0, offset: 0,
  };
}

// Measure against the newly laid-out text, even if the window width or font
// changed. The text itself never leaves the DOM.
function textTop(element: HTMLElement, offset: number): number | undefined {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const size = node.textContent?.length ?? 0;
    if (offset < size) {
      const range = document.createRange();
      range.setStart(node, offset);
      range.setEnd(node, offset + 1);
      const rect = range.getBoundingClientRect();
      if (rect.height) return rect.top;
      offset = 0;
    } else offset -= size;
  }
}

export function bookmarkTop(row: HTMLElement, point: ReadingPoint) {
  const block = point.block == null ? undefined : blocks(row).find(el => Number(el.dataset.blockIdx) === point.block);
  return block && point.blockOffset != null
    ? block.getBoundingClientRect().top - point.blockOffset
    : row.getBoundingClientRect().top - point.offset;
}

/** First new character or block in the same reply, otherwise the next row. */
export function continuationTop(row: HTMLElement, seen: ReadingPoint) {
  const visible = blocks(row);
  const block = seen.block == null ? row : visible.find(el => Number(el.dataset.blockIdx) === seen.block);
  if (block && seen.chars != null && (block.textContent?.length ?? 0) > seen.chars) {
    const top = textTop(block, seen.chars);
    if (top != null) return top;
  }
  if (seen.block != null) {
    return visible.find(el => Number(el.dataset.blockIdx) > seen.block!)?.getBoundingClientRect().top;
  }
}
