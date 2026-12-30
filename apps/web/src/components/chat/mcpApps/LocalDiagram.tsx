"use client";

import { useTranslations } from "next-intl";
import { DrawioFrame } from "../FileViewer";
import { useMcpAppPreview } from "./McpAppPreviewContext";
import { localDiagram, type McpAppTarget } from "./workspace";

export function LocalDiagram({ target }: { target: McpAppTarget }) {
  const t = useTranslations("chat.mcpApp");
  const preview = useMcpAppPreview();
  const { sessionId } = target;
  const file = preview?.copy.file;
  if (!file) return <p className="p-4 text-sm text-muted" role="status">{t(file === null ? "diagramFailed" : "loading")}</p>;
  return <div className="min-h-0 flex-1 overflow-auto">
    <DrawioFrame file={file} onError={preview!.copy.fail} onReady={preview!.copy.ready} selectedPage={Number(target.view!.id.slice(5)) - 1}
      onSelect={index => preview?.open(localDiagram(sessionId, file.id, file.name, index + 1), { content: [] })} />
  </div>;
}
