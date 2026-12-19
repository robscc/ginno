// 通知铃铛的总数（agent 方案 v1.3 P01-04「两个视图不重复计数」）。
//
// 铃铛 = 通知未读数 + 会话未读数（两个独立 store）。同一条待确认问题既会让
// 会话变成未读，又会投一条计入徽标的通知——直接相加会算成 2。凡是已经有
// 「计入徽标且未读」的通知指向该会话，会话未读就不再另计一次。

export interface BellEntryLike {
  readAt: number | null;
  countInBadge: boolean;
  actionMeta?: { kind: string; id: string } | null;
}

export function bellTotal(
  noticeUnread: number,
  unreadSessionIds: readonly string[],
  entries: readonly BellEntryLike[],
): number {
  const covered = new Set<string>();
  for (const e of entries) {
    if (e.readAt === null && e.countInBadge && e.actionMeta?.kind === "session") covered.add(e.actionMeta.id);
  }
  const extra = unreadSessionIds.filter((sid) => !covered.has(sid)).length;
  return noticeUnread + extra;
}
