"use client";

import { useCallback, useEffect, useRef } from "react";
import { useTranslations } from "next-intl";
import { listCodeRoots } from "@/lib/api/code";
import {
  markdownLinkBase,
  resolveRelativeFilePath,
  splitRootPathIn,
  type MarkdownFileTarget,
} from "@/lib/codePaths";
import { registerFileForPreview } from "@/lib/fileRefOpen";
import { pushNotice } from "@/lib/notice";
import { useGinno } from "@/lib/store";
import type { PreviewFile } from "@/lib/store";
import type { SessionMeta } from "@/lib/types";
import { useChatT } from "../blocks/i18n";

export function useMarkdownFileLinks(session: SessionMeta | null) {
  const { activeSessionId, codeRootId, openInCode } = useGinno();
  const { tc } = useChatT();
  const code = useTranslations("code.notice");
  const sessionId = session?.id;
  const remotePeer = session?.remote_peer;
  const peerName = session?.remote_peer_name || remotePeer;
  // Keep the request alive when streaming Markdown replaces a link node.
  // A response from a previous session must never open in the current panel.
  const active = useRef(activeSessionId);
  useEffect(() => {
    active.current = activeSessionId;
    return () => { active.current = null; };
  }, [activeSessionId]);

  const primaryFolder = session?.primary_folder ?? null;

  const open = useCallback(
    async ({ path, line, relative }: MarkdownFileTarget) => {
    if (!sessionId || active.current !== sessionId) return;
    if (remotePeer) {
      const name = path.split("/").pop() || path;
      pushNotice("info", tc("refChip.remoteNotice", {
        name, path: line ? `${path}:${line}` : path, peer: peerName || remotePeer,
      }), { inbox: false });
      return;
    }
    try {
      const roots = await listCodeRoots("default", sessionId);
      if (active.current !== sessionId) return;
      let absolute = path;
      if (relative) {
        // The model usually cites repo-relative paths (`docs/x.md`); the
        // relative base is the session's primary mount (the bash cwd) or its
        // session workspace — same resolution the runtime uses.
        const base = markdownLinkBase(roots, primaryFolder);
        const resolved = base ? resolveRelativeFilePath(base, path) : null;
        if (!resolved) {
          pushNotice("error", code("readFailed"), { inbox: false });
          return;
        }
        absolute = resolved;
      }
      const target = splitRootPathIn(roots, absolute);
      if (target?.rel) {
        openInCode({ rootId: target.rootId, path: target.rel, line });
      } else {
        // Outside every root: hand the absolute path to the panel, which shows
        // the §3.2 guidance (notice + "add its folder") instead of a dead end.
        openInCode({ rootId: codeRootId ?? roots[0]?.id ?? "session", path: absolute, line });
      }
    } catch {
      if (active.current === sessionId) pushNotice("error", code("readFailed"), { inbox: false });
    }
    },
    [sessionId, remotePeer, peerName, codeRootId, openInCode, code, tc, primaryFolder],
  );

  return sessionId ? open : undefined;
}

/** File links in read-only surfaces that have no code panel next to them:
 *  schedule-run replay, the floating pin window, and the workflow dev
 *  drawer. The preview modal is mounted app-wide, so the file opens in place
 *  with the same path an attached-file ref chip takes. */
export function useFileLinkPreview(sessionId: string | null | undefined) {
  const g = useGinno();
  const { tc } = useChatT();
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);

  const open = useCallback(
    async ({ path, relative }: MarkdownFileTarget) => {
    if (!sessionId) return;
    let absolute = path;
    if (relative) {
      let roots;
      try {
        roots = await listCodeRoots("default", sessionId);
      } catch {
        pushNotice("error", tc("refChip.connectionFailed", { name: path }), {
          dedupeKey: `file-link-open:${sessionId}:${path}`,
          inbox: false,
        });
        return;
      }
      const primary =
        g.sessions.find((s) => s.id === sessionId)?.primary_folder ?? null;
      const base = markdownLinkBase(roots, primary);
      const resolved = base ? resolveRelativeFilePath(base, path) : null;
      if (!resolved) {
        const name = path.slice(path.lastIndexOf("/") + 1);
        pushNotice("error", tc("refChip.fileMissing", { name, path }), {
          dedupeKey: `file-link-open:${sessionId}:${path}`,
          inbox: false,
        });
        return;
      }
      absolute = resolved;
    }
    const name = absolute.slice(absolute.lastIndexOf("/") + 1);
    const opened = await registerFileForPreview(sessionId, absolute, name);
    if (!alive.current) return;
    if (opened.ok) {
      g.openPreview(opened.file);
      return;
    }
    pushNotice("error", tc(`refChip.${opened.reason}`, { name, path: absolute }), {
      dedupeKey: `file-link-open:${sessionId}:${absolute}`,
      inbox: false,
    });
    },
    [sessionId, g, tc],
  );

  return sessionId ? open : undefined;
}
