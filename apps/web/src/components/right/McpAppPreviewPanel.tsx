"use client";

import { Link2, Puzzle } from "lucide-react";
import { useTranslations } from "next-intl";
import { McpAppFrame } from "@/components/chat/mcpApps/McpAppFrame";
import { useMcpAppPreview } from "@/components/chat/mcpApps/McpAppPreviewContext";

export function McpAppPreviewPanel() {
  const t = useTranslations("chat.mcpApp");
  const preview = useMcpAppPreview();
  const active = preview?.active;
  if (!active) {
    return <div className="grid min-h-0 flex-1 place-items-center p-6 text-center text-sm text-muted">{t("emptyPreview")}</div>;
  }
  const { target, result, source } = active;
  const key = JSON.stringify([target.sessionId, target.app.server, target.app.resourceUri, target.instanceId]);
  return (
    <section aria-label={`MCP App · ${target.app.server}`} className="flex min-h-0 flex-1 flex-col bg-base">
      <header className="flex shrink-0 items-center gap-2 border-b border-line px-3 py-2.5">
        <Puzzle className="h-4 w-4 shrink-0 text-violet" aria-hidden />
        <span className="min-w-0 truncate text-sm font-semibold text-txt">{target.app.server}</span>
        <span className="shrink-0 text-xs text-muted">{t("protocol")}</span>
      </header>
      <McpAppFrame key={key} app={target.app} result={result} className="flex-1"
        onCallResult={(update) => preview.receiveApp(target, update)} />
      <footer className="flex shrink-0 items-center gap-2 border-t border-line px-3 py-2 text-xs text-muted">
        <Link2 className="h-3.5 w-3.5 shrink-0 text-violet" aria-hidden />
        <span role="status">{t(source === "chat" ? "syncedByChat" : source === "app" ? "syncedByApp" : "linked")}</span>
      </footer>
    </section>
  );
}
