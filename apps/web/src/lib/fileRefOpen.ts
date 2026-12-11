import { ensureFileRegistered } from "./api/workspace";
import type { PreviewFile } from "./store";

export type FileRefOpenFailure =
  | "fileMissing"
  | "sessionUnavailable"
  | "connectionFailed"
  | "openFailed";

export type FileRefOpenResult =
  | { ok: true; file: PreviewFile }
  | { ok: false; reason: FileRefOpenFailure };

/** Register an existing file in place (no copy) and shape it for the preview
 *  modal. Shared by attached-file ref chips and Markdown file links, so every
 *  surface reports the same failures for the same conditions. */
export async function registerFileForPreview(
  sessionId: string,
  path: string,
  name: string,
  register: typeof ensureFileRegistered = ensureFileRegistered,
): Promise<FileRefOpenResult> {
  try {
    const result = await register(sessionId, path, name);
    if (result?.ok && result.file) {
      return {
        ok: true,
        file: {
          id: result.file.id,
          name: result.file.name ?? name,
          path: result.file.path ?? path,
          kind: result.file.kind,
        },
      };
    }
    // Older runtimes return the same error text without a code.
    const message = typeof result?.error === "string" ? result.error : "";
    if (result?.code === "file_not_found" || message.startsWith("File not found:")) {
      return { ok: false, reason: "fileMissing" };
    }
    if (result?.code === "session_not_found" || message.startsWith("session not found:")) {
      return { ok: false, reason: "sessionUnavailable" };
    }
    return { ok: false, reason: "openFailed" };
  } catch (error) {
    return { ok: false, reason: error instanceof TypeError ? "connectionFailed" : "openFailed" };
  }
}
