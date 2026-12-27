"use client";

// 自 FileTree.tsx 拆出的两个树内对话框：就地命名输入（新建 / 重命名）与
// 删除确认（含目录条目数播报）。props 与拆分前一致，逻辑未改。
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { cn } from "@/lib/utils";

export interface PendingDelete {
  path: string;
  name: string;
  isDir: boolean;
  /** Immediate children, when known. `null` = not (yet) known. */
  count: number | null;
  /** The listing hit the server's entry cap, so `count` is a lower bound. */
  countCapped: boolean;
  loading: boolean;
}

/** Inline single-line name editor for create / rename. Enter commits, Esc (or
 *  blur) cancels. Keys never bubble to the tree's own navigation handlers. */
export function InlineNameInput({
  initial,
  placeholder,
  error,
  depth,
  bare = false,
  onCommit,
  onCancel,
}: {
  initial: string;
  placeholder: string;
  error: string | null;
  depth?: number;
  /** Render as a row-content editor (rename) instead of a standalone row. */
  bare?: boolean;
  onCommit: (value: string) => void;
  onCancel: () => void;
}) {
  const [value, setValue] = useState(initial);
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (el) {
      el.focus();
      el.select();
    }
  }, []);

  const input = (
    <input
      ref={ref}
      value={value}
      onChange={(e) => setValue(e.target.value)}
      onKeyDown={(e) => {
        // The tree listens on the container; without this, Enter would also
        // toggle the row and Delete would open a second confirm dialog.
        e.stopPropagation();
        if (e.key === "Enter") {
          e.preventDefault();
          onCommit(value);
        } else if (e.key === "Escape") {
          e.preventDefault();
          onCancel();
        }
      }}
      onBlur={onCancel}
      placeholder={placeholder}
      aria-label={placeholder}
      className={cn(
        "min-w-0 flex-1 rounded border border-indigo/60 bg-card px-1.5 py-0.5 text-xs text-txt outline-none placeholder:text-faint",
        error && "border-red",
      )}
    />
  );

  if (bare) {
    return (
      <span className="flex min-w-0 flex-1 items-center gap-1.5">
        {input}
        {error ? <span className="shrink-0 text-[10px] text-red">{error}</span> : null}
      </span>
    );
  }

  return (
    <div
      style={depth != null ? { paddingLeft: depth * 14 + 6 } : undefined}
      className="flex items-center gap-1.5 py-0.5 pr-2"
    >
      <span className="h-3.5 w-3.5 shrink-0" />
      {input}
      {error ? <span className="shrink-0 text-[10px] text-red">{error}</span> : null}
    </div>
  );
}

/** Delete confirmation. Reports the directory's entry count when it is known
 *  (brief §1-6: "删除含内容的目录要报出条目数"); the wording stays honest when
 *  the count could not be read. Pointer and keyboard both work — Enter confirms,
 *  Esc cancels. */
export function DeleteConfirm({
  target,
  busy,
  onCancel,
  onConfirm,
}: {
  target: PendingDelete;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const t = useTranslations("code.delete");

  // Focus the dialog once so a keyboard user can answer it (Enter/Esc).
  const boxRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    boxRef.current?.focus();
  }, []);

  // 条目数在调用点格式化成字符串（含 "+" 后缀），文案侧保持模板简单。
  const detail = target.isDir
    ? target.loading
      ? t("counting")
      : target.count != null
        ? t("dirWithCount", {
            count: `${target.count.toLocaleString()}${target.countCapped ? "+" : ""}`,
          })
        : t("dirUnknown")
    : t("file");

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      onClick={onCancel}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          onCancel();
        } else if (e.key === "Enter") {
          e.preventDefault();
          onConfirm();
        }
      }}
    >
      <div
        role="alertdialog"
        aria-label={t("aria")}
        tabIndex={-1}
        ref={boxRef}
        className="w-[380px] max-w-[90vw] rounded-xl border border-line bg-card p-3 text-xs shadow-2xl outline-none"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mb-1 font-medium text-txt">{t("title", { name: target.name })}</div>
        <div className="mb-1 text-muted">{detail}</div>
        <div className="mb-3 text-[11px] text-faint">{t("recoverable")}</div>
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            className="rounded-md px-2.5 py-1 text-[11px] text-muted transition-colors hover:bg-card2 hover:text-txt"
          >
            {t("cancel")}
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className="rounded-md bg-red px-2.5 py-1 text-[11px] font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50"
          >
            {busy ? t("deleting") : t("confirm")}
          </button>
        </div>
      </div>
    </div>
  );
}
