"use client";

import { useEffect, useRef, useState } from "react";
import { Link2, Puzzle, RefreshCw, Sparkles } from "lucide-react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import { readAppEntry, toolsWithUi } from "@/lib/api/mcpApps";
import { DingDocsView } from "./DingDocsView";
import { changesDocument, documentTarget, type DocumentTarget } from "./dingdocs";
import { McpAppFrame } from "./McpAppFrame";
import { appKey, matchesMcpApp, type Tab } from "./workspace";
import { launcher, referenceLabels, targetPage } from "./pageReference";
import { useMcpAppPreview } from "./McpAppPreviewContext";
import { useMcpToolsWithUi } from "./useMcpToolsWithUi";

export function SessionAppPanel() {
  const active = useMcpAppPreview()?.active;
  return active ? <AppContent key={appKey(active.target)} active={active} /> : null;
}

function AppContent({ active }: { active: Tab }) {
  const t = useTranslations("chat.mcpApp");
  const preview = useMcpAppPreview()!;
  const { insertToComposer } = useGinno();
  const { target, result, source } = active;
  const catalog = useMcpToolsWithUi();
  const page = targetPage(target);
  const { label, hint, source: appName } = referenceLabels(page, catalog);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [callback, setCallback] = useState<{ base: typeof result; doc?: DocumentTarget }>();
  const doc = callback && callback.base === result ? callback.doc
    : documentTarget(target.app, result);
  const request = useRef<symbol>();
  useEffect(() => {
    // Switching tabs unmounts this component. A newer chat result wins over a pending read.
    setBusy(false);
    setError("");
    return () => { request.current = undefined; };
  }, [result]);

  async function refresh() {
    if (request.current) return;
    const token = Symbol();
    request.current = token;
    setBusy(true);
    setError("");
    try {
      const entry = launcher(page, await toolsWithUi.refresh());
      if (request.current !== token) return;
      if (!entry || entry.resourceUri !== target.app.resourceUri) return setError(t("referenceMissing"));
      const update = await readAppEntry(entry);
      if (request.current !== token) return;
      if (!update) return setError(t("refreshFailed"));
      if (!matchesMcpApp(target, update)) return setError(t("wrongInstance"));
      preview.open(target, update.result, active.chatCallId, true);
    } catch {
      if (request.current === token) setError(t("refreshFailed"));
    } finally {
      if (request.current === token) {
        request.current = undefined;
        setBusy(false);
      }
    }
  }

  const frame = result && <McpAppFrame app={target.app} result={result} className="flex-1"
    viewTarget={target}
    onOpenView={(view) => preview.open({ ...target, view }, result, active.chatCallId)}
    onDocumentClosed={() => setCallback({ base: result })}
    onCallResult={(update) => {
      // A workspace can open a document with its own previewInstanceId. Keep it local to this tab.
      if (target.app.server === "dingdocs" && update.server === target.app.server
          && update.resourceUri === target.app.resourceUri) {
        // Snapshot, watch and diff responses are private to the iframe. They must
        // not replace the current tab's result or clear its native target.
        if (!changesDocument(update.tool)) return;
        setCallback({ base: result, doc: documentTarget(update, update.result) });
        if (update.tool === "mcp_dingdocs_open_document") return;
      }
      preview.receiveApp(target, update);
    }} />;
  const canRefresh = !!launcher(page, catalog);
  const refreshButton = <button type="button" className="flex shrink-0 items-center gap-1 rounded-md p-2 text-muted hover:bg-card2 hover:text-txt disabled:opacity-50"
    aria-label={t("refreshData")} title={t("refreshData")} onClick={refresh} disabled={busy}>
    <RefreshCw size={14} className={busy ? "animate-spin" : ""} aria-hidden />
    {!result && <span className="text-xs">{t("readAgain")}</span>}
  </button>;
  return (
    <section aria-label={`MCP App · ${target.app.server}`} className="flex min-h-0 min-w-0 flex-1 flex-col bg-base" data-app-surface="session">
      <header className="flex shrink-0 items-center gap-2 border-b border-line px-3 py-1.5">
        <Puzzle className="size-4 shrink-0 text-violet" aria-hidden />
        <span className="min-w-0 flex-1 truncate text-sm font-semibold text-txt" title={hint}>
          {appName && <span className="font-normal text-muted">{appName} › </span>}<bdi>{label}</bdi>
        </span>
        {result && canRefresh && refreshButton}
        <button type="button" disabled={!result} className="flex shrink-0 items-center gap-1 rounded-md px-2 py-1.5 text-xs text-violet hover:bg-violet/10 disabled:opacity-50"
          onClick={() => {
            if (preview.workspace.detached) preview.toggleReference();
            insertToComposer(t("discussDraft"));
          }}><Sparkles size={14} />{t("discuss")}</button>
      </header>
      {result ? (target.app.server === "dingdocs" ? <DingDocsView target={doc}>{frame}</DingDocsView> : frame) : (
        <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 p-6 text-sm text-muted">
          {t(canRefresh ? "restoreRead" : "restoreHint")}{refreshButton}
        </div>
      )}
      <footer className="flex shrink-0 items-center gap-2 border-t border-line px-3 py-1.5 text-xs text-muted">
        <Link2 className="size-3.5 shrink-0 text-violet" aria-hidden />
        {error ? <span role="alert" className="text-red">{error}</span> : <span role="status">{t(busy ? "refreshing" : source === "refresh" ? "refreshed" : source === "chat" ? "syncedByChat" : source === "app" ? "syncedByApp" : "linked")}</span>}
        <span className="ml-auto max-w-[42%] truncate" title={target.app.server}>{t("protocol")} · {target.app.server}</span>
      </footer>
    </section>
  );
}
