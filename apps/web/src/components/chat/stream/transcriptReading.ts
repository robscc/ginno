import type { foldReportRows } from "../blocks/reportFold";
import { failedTurnBannerVisible, type ChatMsg } from "../streamCore";
import { isSpawnOnlyRow } from "./spawnRows";

export function visibleSourceIndices(messages: ChatMsg[], folded: ReturnType<typeof foldReportRows<ChatMsg>>) {
  return folded.rows.flatMap((row, i) => folded.absorbed.has(i) ||
    (row.error && !failedTurnBannerVisible(messages, i)) || isSpawnOnlyRow(row) ? [] : [i]);
}

// Both arrays use source indices. Only window positions need visibleSourceIndices.
export function readingMessageId(messages: ChatMsg[], rowKeys: string[], key: string) {
  return messages[rowKeys.indexOf(key)]?.id;
}

export function readingRowKey(messages: ChatMsg[], rowKeys: string[], id: string) {
  return rowKeys[messages.findIndex((row) => row.id === id)];
}
