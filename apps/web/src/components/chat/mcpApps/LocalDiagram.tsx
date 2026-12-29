"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { listFiles } from "@/lib/api/workspace";
import { useGinno } from "@/lib/store";
import type { FileEntry } from "@/lib/types";
import { DrawioFrame } from "../FileViewer";
import { useMcpAppPreview } from "./McpAppPreviewContext";
import { localDiagram, type McpAppTarget } from "./workspace";

export function LocalDiagram({ target }: { target: McpAppTarget }) {
  const t = useTranslations("chat.mcpApp");
  const preview = useMcpAppPreview();
  const { sessions } = useGinno();
  const { sessionId, instanceId } = target;
  const project = sessions.find(s => s.id === sessionId)?.project_slug;
  const [file, setFile] = useState<FileEntry | null>();
  useEffect(() => {
    let alive = true;
    setFile(undefined);
    // Restored tabs and transcript references are untrusted. Resolve only the session's own file.
    listFiles(project, sessionId).then(entries => {
      if (alive) setFile(entries.find(f => f.id === instanceId && f.session_id === sessionId &&
        !f.stale && /\.(drawio|dio)$/i.test(f.name)) ?? null);
    }).catch(() => { if (alive) setFile(null); });
    return () => { alive = false; };
  }, [sessionId, instanceId, project]);
  if (!file) return <p className="p-4 text-sm text-muted" role="status">{t(file === null ? "diagramFailed" : "loading")}</p>;
  return <div className="min-h-0 flex-1 overflow-auto">
    <DrawioFrame file={file} onError={() => setFile(null)} selectedPage={Number(target.view!.id.slice(5)) - 1}
      onSelect={index => preview?.open(localDiagram(sessionId, file.id, file.name, index + 1), { content: [] })} />
  </div>;
}
