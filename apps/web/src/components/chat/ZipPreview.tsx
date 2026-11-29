"use client";

import { useMemo, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { ChevronRight, File, Folder } from "lucide-react";
import type { ZipPreviewEntry } from "@/lib/types";

type Directory = { folders: Map<string, Directory>; files: { name: string; size: number }[] };
const directory = (): Directory => ({ folders: new Map(), files: [] });

function buildTree(entries: ZipPreviewEntry[]) {
  const root = directory();
  for (const entry of entries) {
    const parts = entry.path.split("/");
    const file = entry.directory ? undefined : parts.pop();
    let parent = root;
    for (const part of parts) {
      let child = parent.folders.get(part);
      if (!child) {
        child = directory();
        parent.folders.set(part, child);
      }
      parent = child;
    }
    if (file !== undefined) parent.files.push({ name: file, size: entry.size });
  }
  return root;
}

function Branch({ node, locale, sizes }: { node: Directory; locale: string; sizes: Intl.NumberFormat }) {
  const compare = (a: string, b: string) => a.localeCompare(b, locale, { numeric: true });
  return <ul className="space-y-0.5">
    {[...node.folders].sort(([a], [b]) => compare(a, b)).map(([name, child]) => (
      <FolderBranch key={name} name={name} node={child} locale={locale} sizes={sizes} />
    ))}
    {[...node.files].sort((a, b) => compare(a.name, b.name)).map(({ name, size }, index) => (
      <li key={index} className="flex items-center gap-2 rounded px-2 py-1 pl-7">
        <File aria-hidden className="h-4 w-4 shrink-0 text-muted" />
        <span className="min-w-0 flex-1 break-all">{name}</span>
        <span className="shrink-0 tabular-nums text-muted">{sizes.format(size)}</span>
      </li>
    ))}
  </ul>;
}

function FolderBranch({ name, node, locale, sizes }: {
  name: string; node: Directory; locale: string; sizes: Intl.NumberFormat;
}) {
  const [open, setOpen] = useState(false);
  return <li>
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="flex cursor-pointer list-none items-center gap-2 rounded px-2 py-1 hover:bg-card2">
        <ChevronRight aria-hidden className={`h-3.5 w-3.5 shrink-0 ${open ? "rotate-90" : ""}`} />
        <Folder aria-hidden className="h-4 w-4 shrink-0 text-violet" />
        <span className="min-w-0 break-all">{name}</span>
      </summary>
      {open && <div className="ml-4 border-l border-line pl-1"><Branch node={node} locale={locale} sizes={sizes} /></div>}
    </details>
  </li>;
}

export function ZipPreview({ entries, omitted }: { entries: ZipPreviewEntry[]; omitted: number }) {
  const t = useTranslations("composer.zipPreview");
  const locale = useLocale();
  const tree = useMemo(() => buildTree(entries), [entries]);
  const sizes = useMemo(() => new Intl.NumberFormat(locale, { style: "unit", unit: "byte" }), [locale]);
  return <section aria-label={t("title")} className="space-y-2 px-4 py-3 text-sm">
    {omitted > 0 && <p className="text-muted">{t("omitted", { count: omitted })}</p>}
    {entries.length ? <Branch node={tree} locale={locale} sizes={sizes} /> : <p className="text-muted">{t("empty")}</p>}
  </section>;
}
