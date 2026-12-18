"""Session-level authorization versions for the built-in file tools.

Problem (2026-12, topic mount revoke): tools are built per turn with the
session's mount set closed over (``build_builtin_tools(context_dirs=…)``).
When a mount is revoked MID-TURN the live session dict and the graph are
rebuilt (``apply_session_context``), but the closures the running turn already
holds keep the old ``mount_roots`` — so ``read_file`` on the revoked dir still
succeeds through the stale closure.

Fix: every context change records the session's latest authorization here and
bumps a version. Session-bound tools capture the version at build time and, on
EVERY call, compare it with the current one. When they differ the tool
recomputes its mount set from the LATEST authorization, intersected with what
was bound at build time:

* a bound mount that is no longer authorized → ``revoked`` root: every path
  under it is refused (read, write, edit, glob, grep, bash, relative paths
  that resolve into it);
* a mount that is still authorized but downgraded to ``ro`` → writes refused;
* a mount granted AFTER the build is NOT picked up (no expansion: the running
  turn only ever sees a subset of what it was built with);
* LIBRARY changes (folder removed from the library, or demoted to ``ro``) reach
  the stale closures too: no session authorization call happens there, so the
  scope also watches the library revision (``context_folders.LIB_REVISION``).
  A removed folder becomes a revoked root; a demoted one keeps reads, refuses
  writes; an upgrade never widens a tool built read-only.

Tools built without a ``session_id`` (workflow engine, listing endpoints,
unit tests) are untouched: ``SessionScope.active`` is False and they behave
exactly as before.
"""

from __future__ import annotations

import threading
from pathlib import Path

from .. import context_folders as cf
from .path_policy import _inside, _realpath_str, resolve_mounts

_LOCK = threading.Lock()
# session_id → monotonic version of its mount authorization.
_VERSIONS: dict[str, int] = {}
# session_id → (version, context_dirs, primary_path) — only sessions whose
# authorization changed at least once are kept (steady state stays O(1)).
_LATEST: dict[str, tuple[int, list[dict], str | None]] = {}


def _dir_key(dirs: list[dict]) -> list[tuple]:
    return sorted(
        (str(d.get("id") or ""), str(d.get("path") or ""), str(d.get("access") or ""), bool(d.get("missing")))
        for d in dirs
    )


def record_session_auth(session_id: str | None, context_dirs: list[dict] | None,
                        primary_path: str | None) -> int:
    """Record ``session_id``'s latest mount authorization.

    Bumps the version only when the (dirs, primary) pair actually differs from
    the last recorded one, so no-op reconciliations don't invalidate tools.
    Returns the current version (0 when ``session_id`` is empty).
    """
    if not session_id:
        return 0
    dirs = [dict(d) for d in (context_dirs or []) if isinstance(d, dict)]
    key_dirs = _dir_key(dirs)
    with _LOCK:
        cur = _LATEST.get(session_id)
        if cur is not None:
            cur_dirs, cur_primary = cur[1], cur[2]
            same = (
                _dir_key(cur_dirs) == key_dirs
                and (cur_primary or None) == (primary_path or None)
            )
            if same:
                return cur[0]
        version = _VERSIONS.get(session_id, 0) + 1
        _VERSIONS[session_id] = version
        _LATEST[session_id] = (version, dirs, primary_path)
        return version


def session_auth(session_id: str | None) -> tuple[int, list[dict], str | None] | None:
    """Latest recorded authorization of ``session_id`` (None when never changed)."""
    if not session_id:
        return None
    with _LOCK:
        cur = _LATEST.get(session_id)
        return (cur[0], [dict(d) for d in cur[1]], cur[2]) if cur else None


def forget_session(session_id: str | None) -> None:
    """会话删除后清掉它的授权缓存（版本与最新授权都不再有人读；也防止同 id 重建时
    捡到旧版本）。在途回合持有的旧工具仍按各自构建时的挂载集收紧。"""
    if not session_id:
        return
    with _LOCK:
        _VERSIONS.pop(session_id, None)
        _LATEST.pop(session_id, None)


class SessionScope:
    """Per-build view of one session's mounts, tightened on every call.

    ``mounts()`` / ``mount_roots()`` return the EFFECTIVE set for this call
    (bound ∩ latest); ``revoked_roots()`` lists bound mounts the session has
    lost; ``check()`` refuses paths under a revoked root and writes into a
    mount downgraded to read-only.
    """

    __slots__ = ("session_id", "built_version", "_bound_dirs", "_cache", "_lib_rev", "_lib_ids")

    def __init__(self, session_id: str | None, context_dirs: list[dict] | None):
        self.session_id = session_id or ""
        self._bound_dirs: list[dict] = [d for d in (context_dirs or []) if isinstance(d, dict)]
        # 目录库修订号 + 构建时哪些挂载 id 在库里（不在库里的 id——单测合成目录、
        # 托管执行挂载——不参与库核对）。
        self._lib_rev, lib = cf.library_revision()
        self._lib_ids = {str(d.get("id")) for d in self._bound_dirs if str(d.get("id") or "") in lib}
        latest = session_auth(self.session_id)
        self.built_version = latest[0] if latest else 0
        self._cache: tuple[tuple[int, int], tuple[list[tuple[Path, str]], list[Path], list[str]]] | None = None

    @property
    def active(self) -> bool:
        return bool(self.session_id)

    def _lib_check(self, dirs: list[dict]) -> tuple[list[dict], list[str]]:
        """目录库变化（移除 / 降级）后按当前库核对：库里已没有的 id 去掉并记为
        已撤销根，仍 rw 的只在构建时也是 rw 才保持 rw（不因库升级给旧工具扩权）。"""
        rev, lib = cf.library_revision()
        if rev == self._lib_rev or not self.session_id:
            return dirs, []
        out, removed = [], []
        for d in dirs:
            fid = str(d.get("id") or "")
            if fid in self._lib_ids:
                if fid not in lib:
                    if d.get("path"):
                        removed.append(_realpath_str(d["path"]))
                    continue
                d = dict(d)
                d["access"] = "rw" if d.get("access") == "rw" and lib.get(fid) == "rw" else "ro"
            out.append(d)
        return out, removed

    def _state(self) -> tuple[list[tuple[Path, str]], list[Path], list[str]]:
        latest = session_auth(self.session_id)
        version = latest[0] if latest else 0
        rev, _ = cf.library_revision()
        if self._cache is not None and self._cache[0] == (version, rev):
            return self._cache[1]
        bound_dirs, removed = self._lib_check(self._bound_dirs)
        bound = resolve_mounts(bound_dirs)
        if version == self.built_version:
            state = (bound, [mp for mp, _ in bound], removed)
        else:
            live_dirs, _ = self._lib_check(latest[1] if latest else [])
            live = {str(mp): acc for mp, acc in resolve_mounts(live_dirs)}
            # 旧回合只收紧权限。新增的写权限留给按新授权构建的工具。
            mounts = [
                (mp, "rw" if original == live[str(mp)] == "rw" else "ro")
                for mp, original in bound if str(mp) in live
            ]
            live_set = set(live)
            # 已撤销根 = 会话授权里没了的 + 目录库里没了的。
            revoked = [*(_realpath_str(mp) for mp, _ in bound if str(mp) not in live_set), *removed]
            state = (mounts, [mp for mp, _ in mounts], revoked)
        self._cache = ((version, rev), state)
        return state

    def mounts(self) -> list[tuple[Path, str]]:
        return self._state()[0]

    def mount_roots(self) -> list[Path]:
        return self._state()[1]

    def revoked_roots(self) -> list[str]:
        return self._state()[2]

    def search_roots(self, ws_root: Path) -> list[Path]:
        return [ws_root, *self.mount_roots()]

    def check(self, path, *, write: bool = False) -> None:
        """Raise ``PermissionError`` when ``path`` is no longer authorized."""
        if not self.session_id:
            return
        real = _realpath_str(path)
        for root in self.revoked_roots():
            if _inside(real, root):
                raise PermissionError(
                    "[error] this directory's authorization was revoked for the session "
                    f"(path {str(path)!r}); the running turn's tools are stale — the next "
                    "turn rebuilds with the current authorization"
                )
        if write and any(_inside(real, str(mp)) and acc == "ro" for mp, acc in self.mounts()):
            raise PermissionError(
                f"[error] path {str(path)!r} is inside a directory that is now mounted "
                "read-only and cannot be written"
            )
