"use client";

// 自 TodoPanel.tsx 拆出的待办输入控件：图标选择器（EmojiPicker）与标签输入
// （TagsInput），以及图标候选表 EMOJIS。纯展示组件，props 与拆分前一致。
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { SmilePlus, X } from "lucide-react";

// Curated picker — the common cases. Anything else can be typed in the
// custom input at the bottom of the popover.
const EMOJIS = [
  "🚀", "🐛", "🔍", "📝", "📊", "🎨", "📚", "💡", "⚙️", "🧪",
  "🌐", "📅", "✅", "⭐", "🔥", "🎯", "📈", "🛠️", "📦", "🔒",
  "💬", "📣", "🧠", "❤️", "☕", "🏁", "📌", "🗂️", "🖥️", "📱",
  "🤖", "🎬", "🎵", "📷", "✈️", "🏠", "💰", "🧾", "🌱", "🏆",
];

// ---------------------------------------------------------------- emoji ----
export function EmojiPicker({
  value,
  onChange,
}: {
  value: string;
  onChange: (v: string) => void;
}) {
  // i18n：图标选择器框架文案
  const t = useTranslations("right.todo");
  const [open, setOpen] = useState(false);
  const [custom, setCustom] = useState("");
  const ref = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    window.addEventListener("mousedown", onDown);
    return () => window.removeEventListener("mousedown", onDown);
  }, [open]);

  return (
    <div className="relative" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        title={value ? t("emojiTitle", { v: value }) : t("emojiPick")}
        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-line2 bg-base/40 text-sm hover:border-violet"
      >
        {value ? <span className="leading-none">{value}</span> : <SmilePlus className="h-3.5 w-3.5 text-faint" />}
      </button>
      {open && (
        <div className="absolute left-0 top-8 z-40 w-56 rounded-xl border border-line bg-panel p-2 shadow-2xl">
          <div className="grid grid-cols-8 gap-0.5">
            {EMOJIS.map((e) => (
              <button
                key={e}
                type="button"
                onClick={() => {
                  onChange(e);
                  setOpen(false);
                }}
                className={`flex h-6 w-6 items-center justify-center rounded text-sm hover:bg-card2 ${
                  value === e ? "bg-violet/20 ring-1 ring-violet/50" : ""
                }`}
              >
                {e}
              </button>
            ))}
          </div>
          <div className="mt-2 flex items-center gap-1 border-t border-line pt-2">
            <input
              value={custom}
              onChange={(e) => setCustom(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && custom.trim()) {
                  onChange(custom.trim().slice(0, 4));
                  setOpen(false);
                }
              }}
              placeholder={t("emojiCustom")}
              className="min-w-0 flex-1 rounded border border-line2 bg-base/40 px-1.5 py-0.5 text-xs text-txt outline-none focus:border-violet"
            />
            {value && (
              <button
                type="button"
                onClick={() => {
                  onChange("");
                  setOpen(false);
                }}
                className="rounded px-1.5 py-0.5 text-[11px] text-muted hover:text-txt"
              >
                {t("emojiNone")}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

// ----------------------------------------------------------------- tags ----
export function TagsInput({
  value,
  onChange,
  placeholder,
}: {
  value: string[];
  onChange: (v: string[]) => void;
  placeholder?: string;
}) {
  // i18n：标签输入占位文案（标签本身是用户数据，不翻译）
  const t = useTranslations("right.todo");
  const [draft, setDraft] = useState("");
  const commit = () => {
    const parts = draft
      .replace(/[,，]/g, " ")
      .split(/\s+/)
      .map((x) => x.trim().replace(/^#/, ""))
      .filter(Boolean);
    if (parts.length) {
      const next = [...value];
      for (const p of parts) if (!next.includes(p)) next.push(p);
      onChange(next.slice(0, 8));
    }
    setDraft("");
  };
  return (
    <div className="flex min-h-7 flex-1 flex-wrap items-center gap-1 rounded-md border border-line2 bg-base/40 px-1.5 py-1">
      {value.map((tag) => (
        <span key={tag} className="flex items-center gap-0.5 rounded bg-violet/15 px-1.5 py-px text-[10px] text-violet">
          #{tag}
          <button
            type="button"
            onClick={() => onChange(value.filter((x) => x !== tag))}
            className="hover:text-txt"
          >
            <X className="h-2.5 w-2.5" />
          </button>
        </span>
      ))}
      <input
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " " || e.key === ",") {
            e.preventDefault();
            commit();
          } else if (e.key === "Backspace" && !draft && value.length) {
            onChange(value.slice(0, -1));
          }
        }}
        onBlur={commit}
        placeholder={value.length ? "" : (placeholder ?? t("tagsPlaceholder"))}
        className="min-w-12 flex-1 bg-transparent text-xs text-txt outline-none placeholder:text-faint"
      />
    </div>
  );
}
