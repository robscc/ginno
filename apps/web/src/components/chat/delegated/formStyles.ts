// 代聊创建表单与卡片的共享样式串（与 DelegatedChat.tsx 顶部的同名常量保持一致；
// 拆文件时没有改 DelegatedChat.tsx 的定义，避免与并行分支冲突）。

export const styles = {
  button: "max-sm:min-h-11 rounded-md border border-line2 px-2.5 py-1.5 text-xs text-txt hover:bg-hover disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet",
  primary: "max-sm:min-h-11 rounded-md border border-violet px-2.5 py-1.5 text-xs text-violet hover:bg-hover disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet",
  field: "min-w-0 w-full rounded-md border border-line2 bg-bg px-2.5 py-1.5 text-sm text-txt focus:outline-none focus:border-violet",
  card: "rounded-lg border border-line bg-card p-3",
  actions: "flex flex-wrap items-center gap-2",
  plain: "select-text whitespace-pre-wrap break-words [overflow-wrap:anywhere]",
  optional: "text-faint",
  form: "grid gap-3",
  footer: "sticky bottom-0 -mx-1 flex justify-end rounded-md bg-panel px-1 py-1 [box-shadow:0_-6px_12px_rgb(var(--bg)_/_0.9)]",
  footerRow: "grid gap-1",
};
