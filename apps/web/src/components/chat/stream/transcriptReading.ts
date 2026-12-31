import type { foldReportRows } from "../blocks/reportFold";
import { failedTurnBannerVisible, type ChatMsg } from "../streamCore";
import { isSpawnOnlyRow } from "./spawnRows";
import { isContextOnlyRow } from "./contextRows";

export function visibleSourceIndices(messages: ChatMsg[], folded: ReturnType<typeof foldReportRows<ChatMsg>>) {
  return folded.rows.flatMap((row, i) => folded.absorbed.has(i) ||
    (row.error && !failedTurnBannerVisible(messages, i)) || isSpawnOnlyRow(row) || isContextOnlyRow(row) ? [] : [i]);
}

// A passive history read replaces the temporary message ID with the saved ID.
// Keep expanded controls mounted only for an unambiguous reply in this session.
// Search, scroll anchors and the DOM still address the physical message IDs.
export function transcriptRenderKeys(messages: ChatMsg[], rowKeys: string[], sessionId?: string) {
  const unique = new Map<string, number>();
  for (let i = 0; i < messages.length; i++) {
    const { role, turnId, error, teamReply } = messages[i];
    if (role === "assistant" && turnId && !error && !teamReply) {
      unique.set(turnId, unique.has(turnId) ? -1 : i);
    }
  }
  const keys = rowKeys.slice();
  for (const [turnId, i] of unique) {
    if (i >= 0) keys[i] = JSON.stringify(["reply", sessionId, turnId]);
  }
  return keys;
}

// Both arrays use source indices. Only window positions need visibleSourceIndices.
export function readingMessageId(messages: ChatMsg[], rowKeys: string[], key: string) {
  return messages[rowKeys.indexOf(key)]?.id;
}

export function readingRowKey(messages: ChatMsg[], rowKeys: string[], id: string) {
  return rowKeys[messages.findIndex((row) => row.id === id)];
}
