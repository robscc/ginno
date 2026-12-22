"""Shared filesystem access rules and session mount resolution."""

from __future__ import annotations

import os
import time
from pathlib import Path

from .. import paths
from ..lang import t
from ..mcp.session import is_scoped_trust_path


def _fs_root_guard(search_root) -> str | None:
    """Refuse to walk the filesystem root outright — even within budget it is
    never what the caller wants; the model must name a real root."""
    try:
        import os as _os
        if _os.path.realpath(search_root) == "/":
            return (
                "[error] refusing to search from the filesystem root — pass an "
                "explicit root=<directory> (this session's working directory "
                f"is {search_root!s})"
            )
    except Exception:
        pass
    return None


def _always_deny_roots() -> list[str]:
    """Directories NO file/shell tool may ever touch, regardless of workspace
    (credentials — never a legitimate work location).

    Credential-bearing configuration stays denied
    even under a privileged session (a read-only mount of the runtime data
    home): always-deny is checked BEFORE mount exemptions in ``_DenyPolicy``,
    so masked reads stay the job of the config API / settings UI
    (runtime-data-access-design.md §3).
    """
    from ..exec_access import exec_root, runner_root

    roots = [os.path.expanduser("~/.ssh"), os.path.expanduser("~/Library/Keychains"),
             str(exec_root()), str(runner_root())]
    try:
        roots += [
            str(paths.settings_path()),
            str(paths.home() / "cua_access.json"),
            str(paths.home() / "config.json"),
            str(paths.mcp_config_path()),
            str(paths.session_mcp_trust_path()),
            str(paths.session_mcp_credentials_dir()),
        ]
    except Exception:  # pragma: no cover - paths only fails on broken env
        pass
    return roots


def _skill_exempt_roots() -> list[Path]:
    """Skill trees the model is allowed to read and execute from.

    Global + every project's ``skills/`` dir. Walking ``projects/*/skills``
    (instead of taking a slug) keeps bash token checks working even when
    the session slug is unknown at tool-build time.
    """
    roots: list[Path] = [paths.global_skills_dir()]
    projects = paths.home() / "projects"
    if projects.is_dir():
        for child in projects.iterdir():
            if child.is_dir():
                roots.append(child / "skills")
    return roots


# User shell rc / profile files. GUI-launched sidecars don't inherit an
# interactive login env, so skills that need `export`s (Aliyun / Volc
# keys, PATH extras) source these. They live in $HOME, not ~/.ginno, so
# the home-deny does not cover them — but we still list them so bash
# token scans and an explicit `source ~/.zshrc` stay allowed, and so
# ~/.ssh / keychains remain the only always-deny roots.
_USER_RC_NAMES = (
    ".zshrc",
    ".zprofile",
    ".zshenv",
    ".bashrc",
    ".bash_profile",
    ".profile",
)


def _is_user_rc(p: Path) -> bool:
    """True for a user's own shell rc/profile file (not ~/.ssh, not ~/.ginno)."""
    try:
        real = Path(os.path.realpath(Path(p).expanduser()))
    except OSError:
        real = Path(p).expanduser()
    if real.name not in _USER_RC_NAMES:
        return False
    return real.parent == Path.home()


def _inside(child_real: str, parent_real: str) -> bool:
    return child_real == parent_real or child_real.startswith(parent_real + os.sep)


def _realpath_str(p) -> str:
    try:
        return os.path.realpath(p)
    except OSError:
        return str(p)


# Revalidation cadence for the one LIVE value in _DenyPolicy: a project
# skills/ dir can appear mid-session, so the exempt set cannot be frozen at
# tool-build time — but it also must not cost an iterdir per checked path.
_SKILL_ROOTS_TTL_S = 5.0


class _DenyPolicy:
    """Precomputed deny/exempt regions for one (base_dir, extra_roots) pair.

    The pre-2026-10 `_path_denied` recomputed its static inputs on EVERY
    call — `_skill_exempt_roots()` alone (iterdir of ~/.ginno/projects plus
    one is_dir per project) plus realpath(home) and one realpath per mount —
    ~74µs per call, paid per directory AND per file in the glob/grep walks:
    walking this repo's ~158k files spent 21s in the check against 1.5s of
    actual traversal, blowing GLOB_TIME_BUDGET_S by itself. Everything that
    does not depend on the checked path is computed once here and reused via
    `_deny_policy`'s cache; branch order is reordered so paths OUTSIDE the
    sidecar home (the common repo case) never touch the skill-tree lookup.
    """

    __slots__ = ("always_deny", "extra_real", "home_real", "base_real", "own_ws_real", "_skill_real", "_skill_at")

    def __init__(self, base_dir: Path | None, extra_roots: list[Path] | None,
                 own_ws: Path | None = None):
        self.always_deny: list[str] = [_realpath_str(r) for r in _always_deny_roots()]
        self.extra_real: list[str] = sorted({_realpath_str(r) for r in (extra_roots or [])})
        self.home_real = _realpath_str(paths.home())
        self.base_real = _realpath_str(base_dir) if base_dir is not None else None
        # 当前会话自己的 workspace（uploads/产物/memory 所在地）。挂了
        # primary 挂载后 base_dir 指向挂载目录，但会话自己的目录仍应
        # 可读写（2026-11-10 实录：ec0c5453 读自己的 uploads/ 被拒）。
        # 与 base_real 同样的「home 的真子目录」防线上限：workspace==home
        # 的 workflow 兜底 cwd 不给豁免。
        _own = _realpath_str(own_ws) if own_ws is not None else None
        self.own_ws_real: str | None = (
            _own
            if _own is not None
            and _own != self.home_real
            and _own.startswith(self.home_real + os.sep)
            else None
        )
        self._skill_real: list[str] | None = None
        self._skill_at = 0.0

    def _skill_roots(self) -> list[str]:
        now = time.monotonic()
        if self._skill_real is None or now - self._skill_at > _SKILL_ROOTS_TTL_S:
            self._skill_real = sorted({_realpath_str(r) for r in _skill_exempt_roots()})
            self._skill_at = now
        return self._skill_real

    def denied(self, p: Path) -> bool:
        real = _realpath_str(p)
        for root in self.always_deny:
            if _inside(real, root):
                return True
        if paths.is_code_mode_private_path(real, resolved_home=self.home_real) or is_scoped_trust_path(real):
            return True
        for root in self.extra_real:
            if _inside(real, root):
                return False  # explicitly mounted → reachable
        # Skill trees and session workspaces all live INSIDE the sidecar
        # home — a path outside it needs no further checks. This fast path is
        # what keeps repo-wide walks cheap.
        if not (real == self.home_real or real.startswith(self.home_real + os.sep)):
            return False
        if (
            self.base_real is not None
            # Exempt only a workspace that is a PROPER subdir of home (a real
            # session workspace). base_dir == home is the workflow cwd fallback
            # and must stay protected, else a cwd=home run reads all of ~/.ginno.
            and self.base_real != self.home_real
            and self.base_real.startswith(self.home_real + os.sep)
            and _inside(real, self.base_real)
        ):
            return False  # inside the active session workspace → allowed
        if (
            self.own_ws_real is not None
            and _inside(real, self.own_ws_real)
        ):
            return False  # inside the session's OWN workspace → allowed even
            # when base_dir was overridden by a primary mount
        for root in self._skill_roots():
            if _inside(real, root):
                return False  # skill trees are user content, not runtime secrets
        return True


_POLICY_CACHE: dict[tuple[str, ...], _DenyPolicy] = {}


def _deny_policy(base_dir: Path | None, extra_roots: list[Path] | None,
                 own_ws: Path | None = None) -> _DenyPolicy:
    """Per-(workspace, mounts) `_DenyPolicy`, built once and reused.

    api/code.py's tree/search fences call `_path_denied` with the same
    (workspace, mount_roots) pair, so they hit this cache too and get the
    same speedup for free. ``own_ws``（会话自己的 workspace，primary 挂载
    场景下与 base_dir 不同）也参与缓存键。
    """
    key = (
        str(base_dir) if base_dir is not None else "",
        *sorted(str(p) for p in (extra_roots or [])),
        str(own_ws) if own_ws is not None else "",
    )
    pol = _POLICY_CACHE.get(key)
    if pol is None:
        pol = _POLICY_CACHE[key] = _DenyPolicy(base_dir, extra_roots, own_ws)
    return pol


def _path_denied(p: Path, base_dir: Path | None, extra_roots: list[Path] | None = None,
                 own_ws: Path | None = None) -> bool:
    """True when ``p`` sits in a protected region (master-plan §2.3 baseline).

    Layers (semantics identical to the original inline version — see
    ``_DenyPolicy`` for why the static inputs are precomputed now):
    * ``_always_deny_roots`` (ssh / keychains) are denied unconditionally.
    * EXEMPT: the active session workspace ``base_dir`` AND any mounted
      context dir (``extra_roots``) — user-chosen work locations win over the
      blanket home-dir deny below.
    * the sidecar home (``paths.home()``, e.g. ~/.ginno) is denied otherwise:
      session workspaces live *inside* the home dir
      (``projects/<slug>/sessions/<id>/``), so without the exemption a
      blanket deny would break legitimate file tools, while checkpoints,
      settings and memory stay protected.
    * EXEMPT: skill trees (``~/.ginno/skills`` and
      ``~/.ginno/projects/<slug>/skills``). Skills are user-authored
      playbooks + companion scripts; the model must be able to read
      SKILL.md and ``python3`` them. Settings / sessions / mcp / keys
      stay behind the home deny.
    """
    return _deny_policy(base_dir, extra_roots, own_ws).denied(p)


def _deny_msg(p: str, own_ws: Path | None = None) -> str:
    """Denial with the ONE reachable directory spelled out.

    The 2026-12-21 report ("自己的 session 目录怎么也禁止访问了") was a
    misread: the guard rejects the ``sessions/`` PARENT (other sessions'
    checkpoints live there) while the session's own ``sessions/<id>/`` is
    reachable. The old message only said "denied", so a ``cd`` into the own
    directory followed by a ``find`` over the parent looked like the own
    directory was blocked. Name the own workspace so the next command can be
    scoped to it without guessing.
    """
    hint_en = hint_zh = ""
    if own_ws is not None:
        hint_en = f" Your own session directory is reachable: {own_ws}. "
        hint_zh = f" 你自己的会话目录可访问：{own_ws}。"
    return t(
        f"[error] path {p!r} is in a denied region (runtime data/credential "
        f"directories are protected).{hint_en}"
        "The sessions/ parent and other sessions' directories stay protected.",
        f"[error] 路径 {p!r} 在拒绝访问区域内（运行时数据/凭据目录受保护）。{hint_zh}"
        "sessions/ 父目录与其他会话目录始终受保护。",
    )


def _base(workspace: str | None) -> Path:
    return Path(workspace).expanduser() if workspace else Path.cwd()


def _ws(base: Path, p: str) -> Path:
    return (base / p).resolve() if not Path(p).is_absolute() else Path(p)


def resolve_mounts(context_dirs: list[dict] | None) -> list[tuple[Path, str]]:
    """Turn serializable context-dir dicts into ``[(resolved_path, access)]``.

    ``missing`` entries and blank paths are skipped; the tier is ``rw`` only
    when explicitly requested, so an unknown value degrades to the safe ``ro``.
    Module-level (not a closure) so the code panel resolves the exact same
    mount set as the tools do — one implementation, no drift.
    """
    mounts: list[tuple[Path, str]] = []
    for d in context_dirs or []:
        if not isinstance(d, dict) or d.get("missing"):
            continue
        raw = (d.get("path") or "").strip()
        if not raw:
            continue
        try:
            rp = Path(raw).expanduser().resolve()
        except OSError:
            continue
        mounts.append((rp, "rw" if d.get("access") == "rw" else "ro"))
    return mounts


def mount_access(p: Path, mounts: list[tuple[Path, str]]) -> str | None:
    """Access tier of the MOST SPECIFIC mount containing ``p`` (or None).

    Nested mounts keep their own tier: an ``rw`` dir inside an ``ro`` mount
    wins for paths under it because the longest matching prefix is chosen.
    """
    try:
        real = os.path.realpath(p)
    except OSError:
        return None
    best: str | None = None
    best_len = -1
    for mp, acc in mounts:
        r = str(mp)
        if _inside(real, r) and len(r) > best_len:
            best, best_len = acc, len(r)
    return best


def _protected_search_root(path: Path) -> bool:
    real = _realpath_str(path)
    return paths.is_code_mode_private_path(real) or is_scoped_trust_path(real)
