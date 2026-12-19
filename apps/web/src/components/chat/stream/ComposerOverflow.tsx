"use client";

// ComposerOverflow — 窄输入区的「更多」（docs/design/ui-style.md 工作区 2：
// 「空间不足时收起低频动作」）。工具策略在菜单外打开，避免受滚动容器裁剪。
//
// 键盘：触发器 Enter / Space / ↓ 打开，弹层内 ↑↓ 在各控件间移动，Esc / Tab
// 关闭并把焦点还给触发器；嵌套的浮层（工具策略面板，data-nested-popup）不算
// 点到外面。打开状态：触发器 aria-expanded + 按下态底色。
// 只收入口型按钮；带当前状态的项（挂载 / 模型 / 思考 / 服务档位）不进来。

import { useEffect, useState, type ReactNode } from "react";
import { Ellipsis } from "lucide-react";
import { usePicker } from "./Picker";
import { ACTION_BTN } from "./uiCompact";

export function ComposerOverflow({ label, hint, children }: {
  label: string;
  hint: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const picker = usePicker(open, () => setOpen(false));
  return (
    <div className="relative shrink-0" data-composer-overflow={open ? "open" : "closed"}>
      <button
        type="button"
        ref={picker.button}
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? picker.id : undefined}
        data-testid="composer-more"
        title={hint}
        onClick={() => setOpen((v) => !v)}
        onKeyDown={(event) => {
          if (event.key === "ArrowDown" && !open) { event.preventDefault(); setOpen(true); }
        }}
        className={`${ACTION_BTN} relative rounded-lg text-faint transition-colors hover:bg-card2 hover:text-muted focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet ${
          open ? "bg-card2 text-txt" : ""
        }`}
      >
        <Ellipsis className="h-4 w-4" aria-hidden="true" />
      </button>
      {picker.popup(
        <div role="presentation" className="flex flex-col gap-1" onClick={(event) => {
          if (event.target instanceof Element && event.target.closest("button")) picker.close();
        }}>
          {children}
          <p className="border-t border-line px-2 pb-1 pt-2 text-xs text-muted">{hint}</p>
        </div>,
        label,
      )}
    </div>
  );
}

/** 弹层里的一行：左侧名称先于控件（名称可被读屏先行读出）。 */
export function OverflowRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div role="presentation" className="flex min-w-0 items-center justify-between gap-3 rounded-md px-2 py-1 hover:bg-card2/60">
      <span className="shrink-0 text-xs text-txt">{label}</span>
      <span className="flex min-w-0 max-w-full items-center justify-end">{children}</span>
    </div>
  );
}

/** 容器宽度 → 是否收起低频项（按输入框自身宽度，不看视口）。 */
export function useComposerNarrow(ref: { current: HTMLElement | null }, px: number): boolean {
  const [narrow, setNarrow] = useState(() => !!ref.current && ref.current.getBoundingClientRect().width < px);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const update = () => setNarrow(el.getBoundingClientRect().width < px);
    update();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref, px]);
  return narrow;
}
