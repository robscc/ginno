import type { ArtifactMeta, DeliveredFile, FileDelivery, PlanItem } from "@/lib/types";

export interface DeliveryTask {
  status: string;
  delivery?: FileDelivery;
  exchange_id?: string;
  error?: string;
}

// The receipt, not a requested output or text in the summary, identifies a publication.
export function publishedFiles(task: DeliveryTask, parentId: string, scope: string): DeliveredFile[] {
  const d = task.delivery;
  if (task.status !== "done" || !d?.attempt_id || !Array.isArray(d.files) ||
      (task.exchange_id && task.exchange_id !== d.attempt_id)) return [];
  const prefix = `/${parentId}/collaboration/${scope}/${d.attempt_id}/files/`;
  return d.files.filter(f => f?.file_id && f.artifact_id && f.path && f.ref?.endsWith(prefix + f.path) &&
    !f.path.split("/").some(part => !part || part === "." || part === ".."));
}

export function verifiedEntry(meta: ArtifactMeta, parentId: string, row: DeliveredFile) {
  const { artifact, file } = meta;
  if (meta.ok && meta.exists && artifact?.kind === "file" && artifact.origin !== "remote" &&
      artifact.id === row.artifact_id && artifact.session_id === parentId && artifact.ref === row.ref &&
      file && !file.stale && file.id === row.file_id && file.artifact_id === artifact.id &&
      file.session_id === parentId && file.path === row.ref) return file;
}

// Both reset and launch advance attempts. Avoid claiming an exact run count for exchanges.
export function hasExchange(item: PlanItem) {
  return !!(item.delivery || item.input_files || item.expected_outputs || item.error?.startsWith("File exchange failed:"));
}
