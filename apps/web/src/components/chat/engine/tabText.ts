"use client";

// tabText — 未发草稿文本的当前标签页持久化（自 useChatStreamEngine.ts 机械
// 拆出，行为逐字一致）：只落 sessionStorage，不碰 web storage 里的附件/目录。

// Limit persistence to the current tab and existing personal session. No attachment
// bytes, directory grants, or routing targets go into web storage.
export function saveTabText(id: string, text: string) {
  try {
    const key = `ginno.unsent.v1:${id}`;
    if (text) sessionStorage.setItem(key, text);
    else sessionStorage.removeItem(key);
  } catch { /* Quota or storage disabled: in-memory drafts still work. */ }
}

export function readTabText(id: string): string {
  try { return sessionStorage.getItem(`ginno.unsent.v1:${id}`) ?? ""; }
  catch { return ""; }
}
