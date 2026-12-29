"use client";

import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, Link2, Loader2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { readAppEntry, toolsWithUi } from "@/lib/api/mcpApps";
import { pushNotice } from "@/lib/notice";
import { LOCAL_DRAWIO, localDiagram } from "./workspace";
import { useMcpAppPreview } from "./McpAppPreviewContext";
import { referenceLabels, resolvePage, type Page } from "./pageReference";
import { useMcpToolsWithUi } from "./useMcpToolsWithUi";

export function PageReferenceChip({ page, sessionId }: { page: Page; sessionId?: string | null }) {
  const t = useTranslations("chat.mcpApp");
  const preview = useMcpAppPreview();
  const catalog = useMcpToolsWithUi();
  const { label, source, hint } = referenceLabels(page, catalog);
  const [busy, setBusy] = useState(false);
  const request = useRef<symbol>();
  const allowed = !!sessionId && sessionId === preview?.sessionId;
  const selected = preview?.workspace.selected;
  useEffect(() => {
    setBusy(false);
    return () => { request.current = undefined; };
  }, [sessionId, allowed, selected, page.server, page.tool, page.instance, page.view]);

  async function openPage() {
    if (!preview || !sessionId || !allowed || request.current) return;
    const token = Symbol();
    request.current = token;
    try {
      if (page.tool === LOCAL_DRAWIO.tool && page.server === LOCAL_DRAWIO.server && page.instance &&
          /^[a-f0-9]{10}$/.test(page.instance) && page.view && /^page-[1-9]\d{0,5}$/.test(page.view)) {
        return preview.open(localDiagram(sessionId, page.instance, page.title ?? "Draw.io", Number(page.view.slice(5))), { content: [] });
      }
      const { tabs } = preview.workspace;
      let dest = resolvePage(page, sessionId, catalog, tabs, preview.recent);
      if (!dest || dest.kind === "read") {
        setBusy(true);
        const latest = await toolsWithUi.refresh();
        if (request.current !== token) return;
        dest = resolvePage(page, sessionId, latest, tabs, preview.recent);
      }
      if (dest?.kind === "activate") return preview.activate(dest.key);
      if (dest?.kind === "snapshot" && dest.snapshot.result) {
        return preview.open(dest.target, dest.snapshot.result, dest.snapshot.chatCallId);
      }
      if (dest?.kind === "read") {
        const result = await readAppEntry(dest.entry);
        if (request.current !== token) return;
        if (result && result.instanceId === page.instance) {
          return preview.open(dest.target, result.result, undefined, true);
        }
      }
      pushNotice("info", t("referenceMissing"), { inbox: false });
    } catch {
      if (request.current === token) pushNotice("error", t("referenceFailed"), { inbox: false });
    } finally {
      if (request.current === token) {
        request.current = undefined;
        setBusy(false);
      }
    }
  }

  const style = "mb-1 inline-flex max-w-full items-center gap-1.5 rounded-md bg-violet/10 px-2 py-1 align-middle text-xs text-violet last:mb-0";
  const content = <>
    <Link2 aria-hidden className="size-3.5 shrink-0" />
    {source && <span className="max-w-[38%] truncate text-muted" dir="auto">{source}</span>}
    {source && <span aria-hidden className="text-faint">›</span>}
    <bdi className="min-w-0 truncate font-medium">{label}</bdi>
  </>;
  if (!allowed) return <span data-mcp-page-reference="" title={hint} className={style}>{content}</span>;
  const action = t("openReference", { label: source ? `${source} › ${label}` : label });
  return <button type="button" data-mcp-page-reference="" aria-label={action} title={`${action} · ${hint}`}
    disabled={busy} aria-busy={busy} onClick={openPage}
    className={`${style} cursor-pointer hover:bg-violet/20 focus-visible:ring-2 focus-visible:ring-violet disabled:cursor-wait`}>
    {content}
    {busy ? <Loader2 aria-hidden className="size-3.5 shrink-0 animate-spin" /> : <ArrowUpRight aria-hidden className="size-3.5 shrink-0" />}
  </button>;
}
