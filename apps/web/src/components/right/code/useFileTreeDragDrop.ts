"use client";

// 自 FileTree.tsx 拆出的同根拖放实现（pointer events，不用 HTML5 DnD）：
// 按住行 → 超过阈值成为拖拽 → 悬停目录行/根空白区/会话输入框 → 松手触发
// 树内移动或插入输入框。逻辑与拆分前逐行一致，仅把外部依赖显式传入。
import { useCallback, useEffect, useRef } from "react";
import { useTranslations } from "next-intl";
import { baseName, canDropInto, joinPath, parentPath, type TreeRow } from "./treeUtils";

/** 拖动判定阈值（像素）：小于此位移仍视为点击。 */
const DRAG_THRESHOLD = 5;

/** next-intl 的 code 域翻译函数（与 FileTree 的 useTranslations("code") 同型）。 */
type CodeTc = ReturnType<typeof useTranslations<"code">>;

export interface FileTreeDragDropDeps {
  setGhost: (v: { x: number; y: number; name: string } | null) => void;
  setDropDir: (v: string | null) => void;
  setComposerDragOver: (v: boolean) => void;
  setOpError: (v: string | null) => void;
  refreshDir: (path: string) => unknown;
  t: CodeTc;
  onMove?: (path: string, to: string) => Promise<string | null> | string | null;
  onDragToComposer?: (path: string) => void;
  writable: boolean;
  editing: unknown;
  pendingDelete: unknown;
}

export function useFileTreeDragDrop({
  setGhost,
  setDropDir,
  setComposerDragOver,
  setOpError,
  refreshDir,
  t,
  onMove,
  onDragToComposer,
  writable,
  editing,
  pendingDelete,
}: FileTreeDragDropDeps) {
  // ---- S4: same-root drag & drop (pointer events, never HTML5 DnD) ----------
  const treeRef = useRef<HTMLDivElement>(null);
  const pressRef = useRef<{ path: string; name: string; x: number; y: number } | null>(null);
  const dragRef = useRef<{ path: string; name: string } | null>(null);
  // Mirrors `dropDir` for the pointerup listener (state would be stale there).
  const dropDirRef = useRef<string | null>(null);
  // True while the pointer drag hovers the composer (`[data-composer]`); the
  // pointerup listener reads it to route the drop to the insert callback.
  const composerHoverRef = useRef(false);
  // Set after a real drag so the click that follows the pointerup does not also
  // activate the row we just dropped.
  const suppressClickRef = useRef(false);
  const onMoveRef = useRef(onMove);
  onMoveRef.current = onMove;
  const onDragToComposerRef = useRef(onDragToComposer);
  onDragToComposerRef.current = onDragToComposer;
  // Tree-internal drops need a writable root + the move callback. Refreshed
  // each render because beginPress no longer gates the whole drag on them —
  // read-only roots can still drag a row into the composer.
  const movableRef = useRef(false);
  movableRef.current = writable && !!onMove;
  // Same mirror for the store's composer-hover flag (stable in practice, but
  // the register-once effect must not capture component scope directly).
  const setComposerDragOverRef = useRef(setComposerDragOver);
  setComposerDragOverRef.current = setComposerDragOver;
  // Body-level cursor lock, saved at drag start and restored at drop.
  const prevCursorRef = useRef("");

  const doMove = useCallback(
    async (from: string, toDir: string) => {
      if (!onMoveRef.current) return;
      // Dropping an entry back where it already lives is not a move; skipping
      // the round trip avoids a pointless server error on a no-op.
      if (parentPath(from) === toDir) return;
      const to = toDir ? joinPath(toDir, baseName(from)) : baseName(from);
      try {
        const message = await onMoveRef.current(from, to);
        if (message) {
          setOpError(message);
          return;
        }
        void refreshDir(parentPath(from));
        void refreshDir(toDir);
      } catch (err) {
        setOpError(err instanceof Error ? err.message : t("fs.moveFailed"));
      }
    },
    [refreshDir, t],
  );
  // The drag listeners must survive re-renders (and never be torn down while a
  // drag is live), so they read `doMove` through a ref and register once.
  const doMoveRef = useRef(doMove);
  doMoveRef.current = doMove;

  useEffect(() => {
    const endDrag = () => {
      const dragging = dragRef.current;
      const target = dropDirRef.current;
      const overComposer = composerHoverRef.current;
      dragRef.current = null;
      pressRef.current = null;
      dropDirRef.current = null;
      composerHoverRef.current = false;
      setGhost(null);
      setDropDir(null);
      setComposerDragOverRef.current(false);
      if (!dragging) return;
      document.body.classList.remove("select-none");
      document.body.style.cursor = prevCursorRef.current;
      suppressClickRef.current = true;
      window.setTimeout(() => {
        suppressClickRef.current = false;
      }, 250);
      // Composer drop wins: insert the row's path into the chat input instead
      // of interpreting it as a tree move.
      if (overComposer) {
        onDragToComposerRef.current?.(dragging.path);
        return;
      }
      if (target != null && canDropInto(dragging.path, target)) void doMoveRef.current(dragging.path, target);
    };

    const onPointerMove = (e: PointerEvent) => {
      const pressed = pressRef.current;
      if (!pressed) return;
      if (!dragRef.current) {
        if (Math.hypot(e.clientX - pressed.x, e.clientY - pressed.y) < DRAG_THRESHOLD) return;
        dragRef.current = { path: pressed.path, name: pressed.name };
        document.body.classList.add("select-none");
        prevCursorRef.current = document.body.style.cursor;
        document.body.style.cursor = "grabbing";
      }
      const drag = dragRef.current;
      setGhost({ x: e.clientX, y: e.clientY, name: drag.name });

      // Resolve the drop target from the element under the pointer. The
      // composer (`[data-composer]`) is checked first — hovering it inserts the
      // path into the chat input on release. Otherwise a directory row inside
      // the tree is a valid target; the empty area below the rows means the
      // root; a FILE row means "not here" (null), never the root. Tree-internal
      // targets count only while the root is movable (see movableRef).
      const el = document.elementFromPoint(e.clientX, e.clientY) as HTMLElement | null;
      const container = treeRef.current;
      const overComposer = !!(el && el.closest("[data-composer]"));
      composerHoverRef.current = overComposer;
      setComposerDragOverRef.current(overComposer);
      let target: string | null = null;
      if (!overComposer && el && container && container.contains(el)) {
        const rowEl = el.closest("[data-row-path]");
        if (!rowEl) target = "";
        else target = el.closest("[data-row-drop]")?.getAttribute("data-row-path") ?? null;
      }
      const valid =
        !overComposer && movableRef.current && target != null && canDropInto(drag.path, target)
          ? target
          : null;
      dropDirRef.current = valid;
      setDropDir(valid);
    };

    const onPointerCancel = () => {
      const wasDragging = !!dragRef.current;
      dragRef.current = null;
      pressRef.current = null;
      dropDirRef.current = null;
      composerHoverRef.current = false;
      setGhost(null);
      setDropDir(null);
      setComposerDragOverRef.current(false);
      if (wasDragging) {
        document.body.classList.remove("select-none");
        document.body.style.cursor = prevCursorRef.current;
      }
    };

    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", endDrag);
    window.addEventListener("pointercancel", onPointerCancel);
    return () => {
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", endDrag);
      window.removeEventListener("pointercancel", onPointerCancel);
      // If the tree unmounts mid-drag, still release the body-level lock and
      // the composer's drop highlight.
      document.body.classList.remove("select-none");
      document.body.style.cursor = "";
      setComposerDragOverRef.current(false);
    };
  }, []);

  const beginPress = (e: React.PointerEvent<HTMLDivElement>, row: TreeRow) => {
    // A press can turn into a drag only if some drop target can use it: an
    // in-tree move (writable + onMove) or the composer insert. With neither, a
    // drag that silently does nothing is worse than no drag.
    if (e.button !== 0 || editing || pendingDelete) return;
    if (!(writable && onMove) && !onDragToComposer) return;
    pressRef.current = { path: row.path, name: row.name, x: e.clientX, y: e.clientY };
  };
  return { treeRef, suppressClickRef, beginPress };
}
