import type { CodeRoot } from "./codeTypes";

export type MarkdownFileTarget = {
  path: string;
  line?: number;
  /** true = repo/workspace-relative link (`docs/x.md`), resolve against the session's primary dir. */
  relative?: boolean;
};

const REJECTED_SCHEMES = /^(?:https?|mailto|tel|data|javascript|blob|ws|wss|about):/i;

/**
 * Chat file citations: an absolute path (optionally `:line` / `#Lline`), a
 * `file://` URL, or a workspace-relative path (what the model usually writes
 * for a file inside the repo, e.g. `docs/x.md`). Any other scheme (http(s),
 * mailto, …) is not a local file.
 */
export function parseMarkdownFileTarget(href: string | undefined): MarkdownFileTarget | null {
  let raw = (href ?? "").trim();
  if (!raw || raw.startsWith("#wl:")) return null;
  if (raw.startsWith("<") && raw.endsWith(">")) raw = raw.slice(1, -1).trim();
  if (/^file:\/\//i.test(raw)) {
    raw = raw.slice("file:".length); // file:///Users/x → ///Users/x
    raw = raw.replace(/^\/\/localhost(?=\/)/, "");
    raw = raw.replace(/^\/{2,}/, "/");
  } else if (REJECTED_SCHEMES.test(raw) || raw.startsWith("//")) {
    return null;
  }
  let line: number | undefined;
  let body = raw;
  const lineHash = /#L([1-9]\d*)$/.exec(body);
  if (lineHash) {
    line = Number(lineHash[1]);
    body = body.slice(0, lineHash.index);
  } else if (!/^[A-Za-z]:[\\/]/.test(body)) {
    const colon = /:([1-9]\d*)$/.exec(body);
    if (colon) {
      line = Number(colon[1]);
      body = body.slice(0, colon.index);
    }
  }
  // Drop a `#anchor` / `?query` tail — a doc link with a heading still opens the file.
  body = body.replace(/#.*$/, "").replace(/\?.*$/, "");
  if (!body || body.startsWith("//")) return null;
  const absolute = body.startsWith("/");
  if (absolute && /^\/(api|_next)\//.test(body)) return null;
  let path: string;
  try {
    path = decodeURIComponent(body);
  } catch {
    return null;
  }
  if (!path || path.includes("\\") || path.includes("\0")) return null;
  if (!absolute && /^[A-Za-z][A-Za-z0-9+.-]*:/.test(path)) return null;
  const result: MarkdownFileTarget = { path };
  if (line !== undefined) result.line = line;
  if (!absolute) result.relative = true;
  return result;
}

/** Lexically resolve a workspace-relative link against the session's base dir. */
export function resolveRelativeFilePath(base: string, relative: string): string | null {
  if (!base.startsWith("/")) return null;
  const parts = base.split("/").filter(Boolean);
  for (const seg of relative.split("/")) {
    if (!seg || seg === ".") continue;
    if (seg === "..") {
      if (!parts.length) return null;
      parts.pop();
      continue;
    }
    parts.push(seg);
  }
  return `/${parts.join("/")}`;
}

/** Base dir for relative markdown links: the session's primary mount (the bash
 *  cwd), else its session workspace. Mirrors the runtime's cwd resolution. */
export function markdownLinkBase(
  roots: CodeRoot[],
  primaryFolderId: string | null | undefined,
): string | null {
  if (primaryFolderId) {
    const primary = roots.find((r) => r.id === primaryFolderId);
    if (primary?.path) return primary.path;
  }
  const sessionRoot = roots.find((r) => r.id === "session");
  if (sessionRoot?.path) return sessionRoot.path;
  return roots[0]?.path || null;
}

/** Directories the one-click guidance never offers to mount: a file sitting
 *  directly in one of them names no project, and mounting it would hand the
 *  session a system-wide tree. */
const TOO_BROAD_TO_MOUNT = new Set([
  "/tmp", "/private/tmp", "/var", "/private/var", "/Volumes", "/Users/Shared",
]);

/** The folder the out-of-root guidance offers to add (design §3.2): the
 *  file's containing directory — or null when that directory is too broad to
 *  mount on one click (filesystem root, /Users, /tmp, …). */
export function folderToMountFor(absolute: string): string | null {
  if (!absolute.startsWith("/") || absolute.endsWith("/")) return null;
  const dir = absolute.slice(0, absolute.lastIndexOf("/"));
  if (dir.split("/").filter(Boolean).length < 2 || TOO_BROAD_TO_MOUNT.has(dir)) return null;
  return dir;
}

/** Pick the most specific mount before passing the relative path to /api/code. */
export function splitRootPathIn(roots: CodeRoot[], absolute: string): { rootId: string; rel: string } | null {
  let best: { rootId: string; rel: string } | null = null;
  for (const { id, path } of roots) {
    if (!path) continue;
    const prefix = path.endsWith("/") ? path : `${path}/`;
    if (absolute !== prefix.slice(0, -1) && !absolute.startsWith(prefix)) continue;
    const rel = absolute.slice(prefix.length);
    if (!best || rel.length < best.rel.length) best = { rootId: id, rel };
  }
  return best;
}
