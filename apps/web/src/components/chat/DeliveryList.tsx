import { useLayoutEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { FileText } from "lucide-react";
import { getArtifactMetadata } from "@/lib/runtime";
import { useGinno } from "@/lib/store";
import type { DeliveredFile } from "@/lib/types";
import { publishedFiles, verifiedEntry, type DeliveryTask } from "./delivery";

export function DeliveryList({ parentId, project, scope, task, retryId }: {
  parentId: string; project?: string; scope: string; task: DeliveryTask; retryId?: string;
}) {
  const t = useTranslations("chat.planBoard");
  const { openPreview, activeSessionId } = useGinno();
  const request = useRef<symbol>();
  const [unavailable, setUnavailable] = useState<string>();
  useLayoutEffect(() => {
    setUnavailable(undefined);
    return () => { request.current = undefined; };
  }, [activeSessionId, parentId, project, scope, task.delivery, task.status]);

  async function preview(row: DeliveredFile) {
    if (activeSessionId !== parentId) return;
    const current = Symbol();
    request.current = current;
    setUnavailable(undefined);
    try {
      const meta = await getArtifactMetadata(row.artifact_id, project, { includeSchema: false, strict: true });
      if (request.current !== current) return;
      const file = verifiedEntry(meta, parentId, row);
      if (file) return openPreview(file);
    } catch { /* Never register a fallback path from a child. */ }
    if (request.current === current) setUnavailable(row.file_id);
  }

  const files = publishedFiles(task, parentId, scope);
  const error = task.error;
  const exchangeError = task.status === "failed" && error?.startsWith("File exchange failed:");
  const problem = exchangeError && error?.match(/^File exchange failed: (Missing required output|Empty expected output): (.+)$/s);
  if (!files.length && !error) return null;
  return (
    <div className="space-y-1 px-1.5 text-xs text-muted [overflow-wrap:anywhere]">
      {error && <p className="whitespace-pre-wrap text-red">{problem
        ? t(problem[1] === "Missing required output" ? "missingRequired" : "emptyOutput", { path: problem[2] })
        : error}</p>}
      {exchangeError && (retryId || scope.startsWith("standalone/")) && (
        <p>{retryId ? t("retryItem", { id: retryId }) : t("retryChild")}</p>
      )}
      {!!files.length && <p>{t("delivered", { count: files.length })}</p>}
      {files.map(row => (
        <div key={row.file_id}>
          <button type="button" aria-label={t("previewDelivery", { path: row.path })}
            className="flex max-w-full items-center gap-1 text-left text-violet hover:underline"
            onClick={() => void preview(row)}>
            <FileText className="h-3 w-3 shrink-0" />{row.path}
          </button>
          {unavailable === row.file_id && <p role="alert" className="text-red">{t("deliveryUnavailable")}</p>}
        </div>
      ))}
    </div>
  );
}
