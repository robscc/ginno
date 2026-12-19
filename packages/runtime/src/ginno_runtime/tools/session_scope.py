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

PERSISTED REVOKES (P07 × P14). The version cache is process memory: after a
restart (or for a child whose cascade never ran) a tool built with an EMPTY
mount set has nothing to "lose", so ``check`` had no revoked root and the
general filesystem read reached the directory again. An explicit revoke is
therefore also written to the session meta — ``revoked_context_folders``,
list of realpaths — by ``apply_session_context``, by the folder-library
removal and at subagent spawn. ``SessionScope`` captures that list AT BUILD
TIME: freshly built tools, tools built after a restart (cache empty, version
0) and tools that outlive ``forget_session`` all keep refusing the directory.

Scope rules: the list is per session (sessions that never held the folder
get no restriction); only an explicit re-grant lifts an entry (equal path);
a stale tool never gains access because its captured list only ever denies.
Nested mounts are most-specific-wins: a revoked child inside a live parent
mount stays denied, a re-granted child inside a revoked parent is reachable
again under its own tier (read-only stays read-only).
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from .. import context_folders as cf
from .path_policy import _inside, _realpath_str, resolve_mounts

# session meta / live entry key: realpaths of directories explicitly revoked
# for that session (see module docstring "PERSISTED REVOKES").
REVOKED_KEY = "revoked_context_folders"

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


def _norm_roots(roots) -> list[str]:
    """去重 + 规范化（真实路径）+ 保持顺序。"""
    out: list[str] = []
    for r in roots or []:
        v = _realpath_str(str(r)) if str(r or "").strip() else ""
        if v and v != os.sep and v not in out:
            out.append(v)
    return out


def revoked_roots_after(prev_ids, prev_dirs, new_ids, current) -> list[str]:
    """授权集从 ``prev_ids`` 变为 ``new_ids`` 后该会话的持久撤销根。

    ``prev_dirs``：变更前解析出的 context_dirs（目录已从目录库移除时按 id 查不到
    路径，只能从这里取）。被移除的目录按真实路径记入；**被明确授予**的目录（真实
    路径相等）从撤销根里移除——只有重新明确授予才放行。"""
    keep = {str(n) for n in (new_ids or [])}
    removed = [str(f) for f in (prev_ids or []) if f not in keep]
    prev_path = {str(d.get("id")): d.get("path") for d in (prev_dirs or []) if isinstance(d, dict)}
    roots = list(current or [])
    for fid in removed:
        f = cf.get_folder(fid)
        raw = (f.get("path") if f else None) or prev_path.get(fid) or ""
        if str(raw).strip():
            roots.append(_realpath_str(str(raw)))
    granted = set()
    for fid in (new_ids or []):
        f = cf.get_folder(fid)
        if f and str(f.get("path") or "").strip():
            granted.add(_realpath_str(str(f["path"])))
    return _norm_roots(r for r in roots if r not in granted)


def persisted_revoked_roots(session_id: str | None) -> list[str]:
    """会话的持久撤销根：活跃会话取内存条目，否则读落盘 meta。无记录 → []。"""
    if not session_id:
        return []
    from ..server_shared import _SESSIONS

    s = _SESSIONS.get(session_id)
    if s is not None and REVOKED_KEY in s:
        return _norm_roots(s.get(REVOKED_KEY))
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    if found is None:
        return _norm_roots((s or {}).get(REVOKED_KEY))
    return _norm_roots(found[0].get(REVOKED_KEY))


def set_persisted_revoked_roots(session_id: str | None, roots: list[str]) -> None:
    """同步内存条目（随后新建的工具按它取）；落盘由调用方的 meta patch 负责。"""
    if not session_id:
        return
    from ..server_shared import _SESSIONS

    s = _SESSIONS.get(session_id)
    if s is not None:
        s[REVOKED_KEY] = _norm_roots(roots)


def record_library_removal(folder_id: str, raw_path: str) -> int:
    """目录从目录库移除：没有任何会话授权调用，这里把它的真实路径记进**引用了
    该目录**的每个会话的持久撤销根（只查 GINNO_HOME 下的会话索引）。返回引用了
    该目录的会话数；不引用该目录的会话不受任何影响。"""
    root = _realpath_str(str(raw_path)) if str(raw_path or "").strip() else ""
    if not folder_id or not root:
        return 0
    from .. import paths
    from ..exec_access import MOUNT_KEY
    from ..server_shared import _SESSIONS
    from ..session_meta import _session_meta_list, _session_meta_patch

    changed = 0
    for idx in paths.home().glob("projects/*/sessions/_index.json"):
        slug = idx.parent.parent.name
        for m in _session_meta_list(slug):
            sid = str(m.get("id") or "")
            if not sid or str(folder_id) not in {str(f) for f in (m.get("context_folders") or [])}:
                continue
            if m.get(MOUNT_KEY):  # 托管执行的固定工作区不走这里
                continue
            changed += 1
            cur = _norm_roots(m.get(REVOKED_KEY))
            if root in cur:
                continue
            new = _norm_roots([*cur, root])
            _session_meta_patch(slug, sid, {REVOKED_KEY: new}, touch=False)
            s = _SESSIONS.get(sid)
            if s is not None:
                s[REVOKED_KEY] = new
    return changed


class SessionScope:
    """Per-build view of one session's mounts, tightened on every call.

    ``mounts()`` / ``mount_roots()`` return the EFFECTIVE set for this call
    (bound ∩ latest); ``revoked_roots()`` lists bound mounts the session has
    lost PLUS the session's persisted explicit revokes (captured at build);
    ``check()`` refuses paths under a revoked root (most specific of
    mount / revoked root wins) and writes into a mount downgraded to read-only.
    """

    __slots__ = ("session_id", "built_version", "_bound_dirs", "_cache", "_lib_rev", "_lib_ids", "_persisted")

    def __init__(self, session_id: str | None, context_dirs: list[dict] | None):
        self.session_id = session_id or ""
        self._bound_dirs: list[dict] = [d for d in (context_dirs or []) if isinstance(d, dict)]
        # 目录库修订号 + 构建时哪些挂载 id 在库里（不在库里的 id——单测合成目录、
        # 托管执行挂载——不参与库核对）。
        self._lib_rev, lib = cf.library_revision()
        self._lib_ids = {str(d.get("id")) for d in self._bound_dirs if str(d.get("id") or "") in lib}
        latest = session_auth(self.session_id)
        self.built_version = latest[0] if latest else 0
        # 会话曾明确撤销的目录（真实路径），构建时定格：重启后 / forget_session
        # 之后 / 授权缓存为空时构建的工具照样拒绝。
        self._persisted = persisted_revoked_roots(self.session_id)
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
        # 持久撤销根（明确撤销过、目录库移除、继承自父级的撤销）对每次调用生效；
        # 与挂载的嵌套关系在 check() 里按「最具体者胜」逐路径判定。
        mounts, roots, revoked = state
        state = (mounts, roots, _norm_roots([*revoked, *self._persisted]))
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
        """Raise ``PermissionError`` when ``path`` is no longer authorized.

        A path under both a revoked root and a mount follows the MOST SPECIFIC
        one: a revoked child inside a live parent mount stays denied; a
        re-granted child inside a revoked parent is reachable again.
        """
        if not self.session_id:
            return
        real = _realpath_str(path)
        best_len, denied = -1, False
        for root in self.revoked_roots():
            if _inside(real, root) and len(root) > best_len:
                best_len, denied = len(root), True
        mounts = self.mounts()
        for mp, _ in mounts:
            r = str(mp)
            if _inside(real, r) and len(r) >= best_len:
                best_len, denied = len(r), False
        if denied:
            raise PermissionError(
                "[error] this directory's authorization was revoked for the session "
                f"(path {str(path)!r}) and stays revoked until it is granted again "
                "explicitly; the running turn's tools are stale"
            )
        if write and any(_inside(real, str(mp)) and acc == "ro" for mp, acc in mounts):
            raise PermissionError(
                f"[error] path {str(path)!r} is inside a directory that is now mounted "
                "read-only and cannot be written"
            )
