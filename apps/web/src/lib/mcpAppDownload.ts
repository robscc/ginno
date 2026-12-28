// MCP Apps ui/download-file. Only inline data is accepted. The session ID,
// upload directory and generated path are always chosen by the host.
const MAX_BYTES = 8 * 1024 * 1024;

export function appDownload(params: unknown): File | undefined {
  const items = (params as { contents?: unknown[] } | null)?.contents;
  if (!Array.isArray(items) || items.length !== 1) return;
  const item = items[0] as { type?: string; resource?: Record<string, unknown> } | null;
  const raw = item?.resource;
  if (item?.type !== "resource" || !raw || typeof raw.uri !== "string") return;
  // Do not resolve file:// URIs or fetch any resource. They are labels only.
  const match = /^file:\/\/\/([a-z0-9_-]{1,80}\.drawio(?:\.png|\.svg)?)$/i.exec(raw.uri);
  if (!match || match[0] !== raw.uri) return;
  const name = match[1], type = raw.mimeType;
  if (name.endsWith(".png")) {
    if (type !== "image/png" || typeof raw.blob !== "string" || raw.text !== undefined ||
        raw.blob.length > Math.ceil(MAX_BYTES / 3) * 4) return;
    try {
      const data = atob(raw.blob);
      if (data.length > MAX_BYTES || !data.startsWith("\x89PNG\r\n\x1a\n")) return;
      return new File([Uint8Array.from(data, c => c.charCodeAt(0))], name, { type });
    } catch { return; }
  }
  if (typeof type !== "string") return;
  const svg = name.endsWith(".svg");
  if (type !== (svg ? "image/svg+xml" : "application/vnd.jgraph.mxfile") ||
      raw.blob !== undefined || typeof raw.text !== "string" || !raw.text || raw.text.length > MAX_BYTES) return;
  const file = new File([raw.text], name, { type });
  return file.size <= MAX_BYTES ? file : undefined;
}
