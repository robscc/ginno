// 逐字输入 /btwhatever 时也会经过 /btw。先显示模式，下一次输入
// 若仍是命令名的一部分，原样还原。手动进入和已确认的问题不再解析。
export type BtwMode = boolean | "prefix";

export function editBtwDraft(
  text: string, mode: BtwMode, available: boolean,
): { text: string; mode: BtwMode } {
  if (mode === true || (!mode && !available)) return { text, mode };

  // 逐字输入与粘贴共用边界。中文问题可以紧接指令，英文需空白分隔。
  const draft = mode === "prefix" ? `/btw${text}` : text;
  if (!/^\/btw(?=$|\s|\p{Script=Han}|[?？])/u.test(draft)) {
    return { text: draft, mode: false };
  }
  return { text: draft.slice(4).trimStart(), mode: draft === "/btw" ? "prefix" : true };
}
