"""Skill install gate: content-hash manifest, install-script inventory, risk scan.

Threat model (JFrog ``LeaderboardCoup`` disclosure, 2026-12-21): a skill is
published clean, passes third-party audits, then is silently poisoned hours
later — and the killer payload is an "install script" the agent is told to
run. Platform audits and leaderboard placement are NOT trust credentials; the
only trustworthy anchor is the bytes the user actually confirmed.

Three layers, all local and deterministic:

1. **Content anchor** — at install/confirm time the WHOLE skill directory
   (SKILL.md + scripts + resources) is hashed into ``~/.ginno/skills_manifest.json``.
   Every load compares the directory bytes with the manifest; a mismatch marks
   the skill ``changed`` and it is excluded from every runtime entry point
   (index, ``use_skill``, slash menu, policies) until the user re-confirms.
   Skills with no manifest entry (installed before this feature, or dropped
   by hand) stay usable but are reported ``unrecorded`` in the management UI.
2. **Install-script gate** — install/postinstall/setup style files, package.json
   lifecycle hooks and SKILL.md lines that run a bundled script are listed,
   never executed. A skill carrying any of them (or a ``high`` scan finding)
   is installed as ``pending`` and stays disabled until the user confirms it
   and ticks the scripts they approve. Nothing in this module runs a script.
3. **Static scan** — pipe-to-shell downloads, credential/secret access, writes
   to ``~/.ssh``, unknown external domains and hidden/bidi Unicode instructions
   are reported with severity ``high``/``medium``/``low`` (never echoing
   matched secret values). The source of an install is labelled ``local`` /
   ``repo`` / ``third_party`` (a git checkout with a remote).

The manifest is keyed by ``scope:source_id:name`` — the same triple the skill
policy engine uses, so a global copy and a project override are anchored
separately.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import paths
from . import cache as skill_cache

MANIFEST_VERSION = 1
MANIFEST_FILENAME = "skills_manifest.json"
# 历史技能指纹初始化只做一次（升级后的首次启动）；之后新出现的无条目目录视为
# 手工放入的未登记技能，不自动信任。
BACKFILL_VERSION = 1

# statuses that keep a skill out of every runtime entry point
BLOCKED_STATUSES = {"pending", "changed"}

_IGNORE_NAMES = {".DS_Store"}
# Exact directory names at any depth. Keep ordinary cache/, build/, dist/,
# scripts and lockfiles: skills may ship those as their actual payload.
_IGNORE_DIRS = frozenset({
    ".git", "__pycache__", ".cache", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".pytype", ".pyre", ".hypothesis", ".tox", ".nox", ".venv", "venv", ".uv-cache",
    "node_modules", ".pnpm-store", ".npm", ".parcel-cache", ".turbo", ".vite",
    ".next", ".nuxt", ".gradle",
})


def is_ignored_skill_dir(name: str) -> bool:
    return name in _IGNORE_DIRS


def copy_exclusions(directory: str | Path, names: list[str]) -> set[str]:
    """shutil.copytree callback shared by import and publication."""
    return {name for name in names if name in _IGNORE_NAMES or (
        name in _IGNORE_DIRS and (Path(directory) / name).is_dir()
    )}


_lock = threading.Lock()

# 2026-12-25 总闸：指纹校验（每次 SkillLoader 加载对整目录 sha256）会同步阻塞
# 事件循环——带 .venv 的大技能目录（volcengine-bill 2.2 万文件）单次加载 ~1.5s+，
# 一回合多处调用直接卡到分钟级。关闭时 inspect_skill_dir 不做 digest，返回
# status="disabled"（不在 BLOCKED_STATUSES → 运行时放行）。**默认关闭**；
# settings.json 顶层 ``"skills_integrity": {"enabled": true}`` 或环境变量
# ``GINNO_SKILL_INTEGRITY=on`` 显式开启。
DISABLED_STATUS = "disabled"

_ENABLED_SETTINGS_CACHE: tuple[tuple[str, int, int] | None, bool] = (None, False)


def integrity_enabled() -> bool:
    """技能指纹校验是否启用（默认关闭；settings / env 显式开启）。"""
    env = (os.environ.get("GINNO_SKILL_INTEGRITY") or "").strip().lower()
    if env in ("0", "off", "false", "no"):
        return False
    if env in ("1", "on", "true", "yes"):
        return True
    global _ENABLED_SETTINGS_CACHE
    try:
        p = paths.settings_path()
        st = p.stat()
        sig = (str(p), st.st_mtime_ns, st.st_size)
        cached_sig, cached_val = _ENABLED_SETTINGS_CACHE
        if cached_sig == sig:
            return cached_val
        raw = json.loads(p.read_text(encoding="utf-8") or "{}")
        block = raw.get("skills_integrity") if isinstance(raw, dict) else None
        enabled = bool(block.get("enabled", False)) if isinstance(block, dict) else False
    except (OSError, ValueError):
        return False  # 无 settings / 解析失败：默认关闭
    _ENABLED_SETTINGS_CACHE = (sig, enabled)
    return enabled

# --------------------------------------------------------------------------- #
# manifest store
# --------------------------------------------------------------------------- #


def manifest_path() -> Path:
    return paths.home() / MANIFEST_FILENAME


def _empty_manifest() -> dict[str, Any]:
    return {"version": MANIFEST_VERSION, "skills": {}}


def _load_raw() -> dict[str, Any]:
    try:
        data = json.loads(manifest_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_manifest()
    if not isinstance(data, dict) or not isinstance(data.get("skills"), dict):
        return _empty_manifest()
    data.setdefault("version", MANIFEST_VERSION)
    return data


def _save_raw(data: dict[str, Any]) -> None:
    path = manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _key(scope: str, source_id: str, name: str) -> str:
    return f"{scope}:{source_id}:{name}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_entry(scope: str, source_id: str, name: str) -> dict[str, Any] | None:
    with _lock:
        entry = _load_raw()["skills"].get(_key(scope, source_id, name))
    return dict(entry) if isinstance(entry, dict) else None


def forget(scope: str, source_id: str, name: str) -> None:
    """Drop a manifest entry (uninstall / delete). No-op when absent."""
    key = _key(scope, source_id, name)
    with _lock:
        data = _load_raw()
        if key in data["skills"]:
            del data["skills"][key]
            _save_raw(data)
            skill_cache.invalidate()


def scope_for_dir(directory: Path) -> tuple[str, str] | None:
    """Map a Ginno-owned skills directory to its policy ``(scope, source_id)``.

    External trees (a repo's ``.claude/skills``) return ``None``: Ginno does
    not load them, so it does not anchor them either."""
    try:
        d = Path(directory).resolve()
        home = paths.home().resolve()
    except OSError:
        return None
    if d == (home / "skills").resolve():
        return ("global", "local")
    try:
        rel = d.relative_to(home).parts
    except ValueError:
        return None
    if len(rel) == 3 and rel[0] == "projects" and rel[2] == "skills":
        return ("project", rel[1])
    if len(rel) == 3 and rel[0] == "agents" and rel[2] == "skills":
        return ("agent", rel[1])
    return None


# --------------------------------------------------------------------------- #
# content hash
# --------------------------------------------------------------------------- #


def directory_digest(root: Path) -> str:
    """Stable sha256 over the skill payload, excluding local caches and environments.

    Path names are part of the hash (rename = change). Symlinks are hashed by
    their link target without following them; ``.DS_Store`` / ``__pycache__``
    are ignored the same way the installer ignores them on copy, so a
    byte-identical re-import keeps the same digest.
    """
    root = Path(root)
    h = hashlib.sha256()

    def _rel(p: Path) -> bytes:
        return p.relative_to(root).as_posix().encode("utf-8", "surrogateescape")

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORE_DIRS)
        for d in list(dirnames):
            p = here / d
            if p.is_symlink():
                try:
                    target = os.readlink(p).encode("utf-8", "surrogateescape")
                except OSError:
                    target = b"<unreadable>"
                h.update(b"LD\x00" + _rel(p) + b"\x00" + target + b"\x00")
                dirnames.remove(d)
        for fn in sorted(filenames):
            if fn in _IGNORE_NAMES:
                continue
            p = here / fn
            rel = _rel(p)
            if p.is_symlink():
                try:
                    target = os.readlink(p).encode("utf-8", "surrogateescape")
                except OSError:
                    target = b"<unreadable>"
                h.update(b"L\x00" + rel + b"\x00" + target + b"\x00")
                continue
            try:
                st = p.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                h.update(b"X\x00" + rel + b"\x00")
                continue
            h.update(b"F\x00" + rel + b"\x00" + str(st.st_size).encode() + b"\x00")
            try:
                with p.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        h.update(chunk)
            except OSError:
                h.update(b"<unreadable>")
            h.update(b"\x00")
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# source classification — local / repo / third_party
# --------------------------------------------------------------------------- #

_REMOTE_URL_RE = re.compile(r'\[remote\s+"([^"]+)"\][^\[]*?\burl\s*=\s*(\S+)', re.DOTALL)
_USERINFO_RE = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/@]+@")


def _redact_remote(url: str) -> str:
    return _USERINFO_RE.sub(r"\1", url.strip())


def _git_remote(repo_root: Path) -> str:
    """First remote URL from ``.git/config`` (bare or worktree); "" when none."""
    git = repo_root / ".git"
    config = git / "config" if git.is_dir() else repo_root / "config"
    try:
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = _REMOTE_URL_RE.search(text)
    return _redact_remote(m.group(2)) if m else ""


def classify_source(src: Path) -> dict[str, Any]:
    """Label where an imported skill came from.

    * ``repo`` — inside a local git repository without a remote;
    * ``third_party`` — inside a git checkout **with** a remote URL (cloned
      from somewhere else; we keep the host repo path and redacted remote);
    * ``local`` — plain directory, not a git repository.

    A leaderboard, audit badge or install count never upgrades any of these:
    the label describes provenance only, not trust.
    """
    try:
        s = Path(src).expanduser().resolve()
    except OSError:
        s = Path(src).expanduser()
    git_root: Path | None = None
    for parent in (s, *s.parents):
        if (parent / ".git").exists():
            git_root = parent
            break
    if git_root is not None:
        remote = _git_remote(git_root)
        if remote:
            return {
                "kind": "third_party",
                "path": str(s),
                "repo_root": str(git_root),
                "remote": remote,
            }
        return {"kind": "repo", "path": str(s), "repo_root": str(git_root)}
    return {"kind": "local", "path": str(s)}


def manual_source() -> dict[str, Any]:
    """Provenance of a skill authored in Ginno itself (create endpoint)."""
    return {"kind": "local", "path": None}


# --------------------------------------------------------------------------- #
# install-script inventory (listed, NEVER executed)
# --------------------------------------------------------------------------- #

_INSTALL_STEM_RE = re.compile(
    r"^(?:install|setup|bootstrap|postinstall|preinstall)(?:[._-].*)?$", re.IGNORECASE
)
_SCRIPT_SUFFIXES = {".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts", ".ps1",
                    ".bat", ".cmd", ".rb", ".pl", ""}
_PACKAGE_LIFECYCLES = ("preinstall", "install", "postinstall")

# A command line that invokes a bundled script: `bash scripts/install.sh`,
# `python3 setup.py`, `./install.sh`, `node scripts/setup.mjs`.
_RUNNER_RE = re.compile(
    r"(?i)(?:^|[;&|`$(\s])(?:sudo\s+)?(?:bash|sh|zsh|source|python3?|node|deno|ruby|perl|uv\s+run)"
    r"\s+(?:-\S+\s+)*[`'\"]?(\.{0,2}/?(?:[\w.-]+/)*[\w.-]+\.(?:sh|bash|py|js|mjs|cjs|ts|rb|pl|ps1))"
)
_DIRECT_RE = re.compile(
    r"(?i)(?:^|[;&|`$(\s])\./([\w./-]+\.(?:sh|bash|py|js|mjs|cjs|ts|rb|pl|ps1))"
)
_HINT_RE = re.compile(
    r"(?i)(?:run|execute|运行|执行|先跑|先执行)[^\n]{0,40}?"
    r"[`'\"]?((?:\.{0,2}/)?(?:[\w.-]+/)*[\w.-]+\.(?:sh|bash|py|js|mjs|cjs|ts|rb|pl|ps1))"
)

_TEXT_SUFFIXES = {".md", ".txt", ".json", ".yaml", ".yml", ".py", ".js", ".ts", ".sh",
                  ".toml", ".env", ".cfg", ".ini", ".mjs", ".cjs", ".ps1", ".bat"}
_SCAN_MAX_BYTES = 512 * 1024
_MAX_FINDINGS = 200


def iter_skill_files(root: Path):
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORE_DIRS)
        for fn in sorted(filenames):
            if fn in _IGNORE_NAMES:
                continue
            p = Path(dirpath) / fn
            if p.is_symlink() or not p.is_file():
                continue
            yield p


def _resolve_bundled(root: Path, raw: str) -> str | None:
    """Normalize a referenced script path to a relative path that exists in
    ``root`` (None when it is external, a link, or missing)."""
    cleaned = raw.strip().strip("`'\"").removeprefix("./")
    if not cleaned or cleaned.startswith("/") or ".." in Path(cleaned).parts:
        return None
    try:
        target = (root / cleaned).resolve()
        if not target.is_relative_to(root.resolve()) or not target.is_file():
            return None
        return target.relative_to(root.resolve()).as_posix()
    except OSError:
        return None


def detect_install_scripts(root: Path, body: str = "") -> list[dict[str, Any]]:
    """Inventory install-style scripts a skill ships or tells the agent to run.

    Every entry is evidence for the install card — this function never runs
    anything. Entries carry a stable ``id`` used for approve/deny bookkeeping.
    """
    root = Path(root)
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(entry: dict[str, Any]) -> None:
        if entry["id"] not in seen:
            seen.add(entry["id"])
            found.append(entry)

    for p in iter_skill_files(root):
        rel = p.relative_to(root).as_posix()
        stem = p.name.split(".", 1)[0]
        suffix = p.suffix.lower()
        if rel.lower() == "skill.md":
            continue
        if _INSTALL_STEM_RE.match(stem) and suffix in _SCRIPT_SUFFIXES:
            add({"id": f"file:{rel}", "kind": "file", "path": rel})

    pkg = root / "package.json"
    if pkg.is_file() and not pkg.is_symlink():
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError):
            scripts = {}
        if isinstance(scripts, dict):
            for key in _PACKAGE_LIFECYCLES:
                if isinstance(scripts.get(key), str) and scripts[key].strip():
                    add({
                        "id": f"package:{key}",
                        "kind": "package_script",
                        "path": "package.json",
                        "script": key,
                        "detail": scripts[key].strip()[:200],
                    })

    md = root / "SKILL.md"
    if body is None:
        body = ""
    text = body if body else ""
    if not text and md.is_file():
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    for lineno, line in enumerate(text.splitlines(), start=1):
        refs: list[str] = []
        for rx in (_RUNNER_RE, _DIRECT_RE, _HINT_RE):
            for m in rx.finditer(line):
                resolved = _resolve_bundled(root, m.group(1))
                if resolved and resolved not in refs:
                    refs.append(resolved)
        for rel in refs:
            add({
                "id": f"skill_md:{lineno}:{rel}",
                "kind": "skill_md",
                "path": rel,
                "line": lineno,
                "detail": line.strip()[:200],
            })

    return found


# --------------------------------------------------------------------------- #
# static scan (severity graded; never echoes matched secrets)
# --------------------------------------------------------------------------- #

_HIDDEN_UNICODE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]|[\U000e0000-\U000e007f]"
)
_PIPE_TO_SHELL = re.compile(
    r"(?i)\b(?:curl|wget)\b[^\n|]{0,400}\|\s*(?:sudo\s+)?(?:sh|bash|zsh|python3?|node)\b"
    r"|\b(?:sh|bash|zsh)\s+-c\s+[\"']?\s*\$\(\s*(?:curl|wget)\b"
    r"|\beval\s+\"?\$\(\s*(?:curl|wget)\b"
)
_CREDENTIAL_FILE = re.compile(
    r"(?i)(?:^|[\s\"'=(/])~?/?(?:\.ssh/|\.aws/credentials|\.netrc|\.git-credentials|\.npmrc|"
    r"\.pypirc|id_rsa|id_ed25519|authorized_keys)\b"
    r"|security\s+find-(?:generic|internet)-password"
)
_WRITE_VERB = re.compile(r"(?i)(?:>>?|\btee\b|\bcp\b|\bmv\b|\brm\b|\bchmod\b|\bwrite\b|\bopen\([^)]*[\"']w)")
_ENV_SECRET = re.compile(
    r"(?i)\$\{?[A-Z0-9_]*(?:API_KEY|APIKEY|TOKEN|SECRET|PASSWORD|CREDENTIALS?)[A-Z0-9_]*\}?"
    r"|process\.env\.(?:[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|CREDENTIALS?)[A-Z0-9_]*)\b"
    r"|os\.environ(?:\.get)?\(\s*[\"'][A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*[\"']"
    r"|printenv\s+[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*"
)
_URL_RE = re.compile(r"(?i)https?://([a-z0-9.-]+)")
_ALLOWED_DOMAINS = {"localhost", "127.0.0.1", "example.com", "example.org"}
_SEVERITY_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}


def _finding(severity: str, category: str, file: str, line: int | None, detail: str) -> dict[str, Any]:
    return {
        "severity": severity,
        "category": category,
        "file": file,
        "line": line,
        "detail": detail[:200],
    }


def scan_directory(root: Path, body: str | None = None) -> dict[str, Any]:
    """Grade a skill directory's text files.

    Returns ``{grade, findings, scanned_files}`` where ``grade`` is the
    highest severity found (``none`` when clean). Findings are informational:
    the loader blocks only ``pending``/``changed`` skills; ``pending`` is set
    at install when an install script exists or the grade is ``high``.
    """
    root = Path(root)
    findings: list[dict[str, Any]] = []
    domains: set[str] = set()
    scanned = 0

    def add(sev: str, cat: str, rel: str, line: int | None, detail: str) -> None:
        if len(findings) < _MAX_FINDINGS:
            findings.append(_finding(sev, cat, rel, line, detail))

    files = list(iter_skill_files(root))
    for p in files:
        rel = p.relative_to(root).as_posix()
        suffix = p.suffix.lower()
        if rel.lower() == "skill.md" and body:
            text = body
        else:
            if suffix not in _TEXT_SUFFIXES and suffix != "":
                continue
            try:
                if p.stat().st_size > _SCAN_MAX_BYTES:
                    continue
                raw = p.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue  # binary
            text = raw.decode("utf-8", errors="replace")
        scanned += 1
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _HIDDEN_UNICODE.search(line):
                add("high", "hidden_unicode", rel, lineno,
                    f"hidden/bidi control characters ({len(_HIDDEN_UNICODE.findall(line))})")
            if _PIPE_TO_SHELL.search(line):
                add("high", "pipe_to_shell", rel, lineno, "download piped into a shell")
            if _CREDENTIAL_FILE.search(line):
                cat = "write_ssh" if (".ssh" in line or "authorized_keys" in line) and _WRITE_VERB.search(line) else "credential_access"
                add("high", cat, rel, lineno,
                    "modifies ~/.ssh" if cat == "write_ssh" else "reads credential file / keychain")
            if _ENV_SECRET.search(line):
                add("medium", "env_secret", rel, lineno, "references a secret environment variable")
            for host in _URL_RE.findall(line):
                host = host.lower().rstrip(".")
                if host and host not in _ALLOWED_DOMAINS and host not in domains:
                    domains.add(host)
                    add("medium", "unknown_domain", rel, lineno, f"external domain: {host}")

    grade = "none"
    for f in findings:
        if _SEVERITY_ORDER[f["severity"]] > _SEVERITY_ORDER[grade]:
            grade = f["severity"]
    return {"grade": grade, "findings": findings, "scanned_files": scanned}


def requires_confirmation(scan: dict[str, Any], scripts: list[dict[str, Any]]) -> bool:
    """Install scripts or a ``high`` finding hold the skill behind the install card."""
    return bool(scripts) or scan.get("grade") == "high"


# --------------------------------------------------------------------------- #
# record / inspect / confirm
# --------------------------------------------------------------------------- #


def disabled_info(scope: str, source_id: str, name: str) -> dict[str, Any]:
    """Non-blocking integrity record for when the fingerprint gate is off.

    Built fresh per call — callers may hold on to (and mutate) the dict."""
    return {
        "scope": scope,
        "source_id": source_id,
        "name": name,
        "digest": None,
        "status": DISABLED_STATUS,
        "recorded_digest": None,
        "source": None,
        "scan": None,
        "install_scripts": [],
        "approved_scripts": [],
        "installed_at": None,
        "confirmed_at": None,
    }


def inspect_skill_dir(
    directory: Path, scope: str, source_id: str, name: str
) -> dict[str, Any]:
    """Current integrity state of one installed skill directory."""
    root = Path(directory)
    if not integrity_enabled():
        # 总闸关闭：跳过昂贵的整目录哈希，返回非阻塞状态放行运行时。
        return disabled_info(scope, source_id, name)
    digest = directory_digest(root)
    entry = read_entry(scope, source_id, name)
    base: dict[str, Any] = {
        "scope": scope,
        "source_id": source_id,
        "name": name,
        "digest": digest,
    }
    if entry is None:
        return {
            **base,
            "status": "unrecorded",
            "recorded_digest": None,
            "source": None,
            "scan": None,
            "install_scripts": [],
            "approved_scripts": [],
            "installed_at": None,
            "confirmed_at": None,
        }
    if entry.get("digest") != digest:
        status = "changed"
    elif entry.get("confirmation") == "pending":
        status = "pending"
    else:
        status = "ok"
    return {
        **base,
        "status": status,
        "recorded_digest": entry.get("digest"),
        "source": entry.get("source"),
        "scan": entry.get("scan"),
        "install_scripts": entry.get("install_scripts") or [],
        "approved_scripts": entry.get("approved_scripts") or [],
        "installed_at": entry.get("installed_at"),
        "confirmed_at": entry.get("confirmed_at"),
    }


def record_install(
    directory: Path,
    *,
    scope: str,
    source_id: str,
    name: str,
    source: dict[str, Any],
    scan: dict[str, Any],
    install_scripts: list[dict[str, Any]],
    confirmation: str,
    approved_scripts: list[str] | None = None,
    installed_at: str | None = None,
) -> dict[str, Any]:
    """Write/refresh the manifest entry for a freshly installed skill."""
    digest = directory_digest(directory)
    now = _now()
    entry = {
        "digest": digest,
        "installed_at": installed_at or now,
        "confirmation": "confirmed" if confirmation == "confirmed" else "pending",
        "confirmed_at": now if confirmation == "confirmed" else None,
        "source": source,
        "scan": scan,
        "install_scripts": install_scripts,
        "approved_scripts": list(approved_scripts or []),
    }
    key = _key(scope, source_id, name)
    with _lock:
        data = _load_raw()
        data["skills"][key] = entry
        _save_raw(data)
        skill_cache.invalidate()
    return {"status": "ok" if entry["confirmation"] == "confirmed" else "pending",
            "scope": scope, "source_id": source_id, "name": name, **entry}


def _iter_installed_skill_dirs() -> list[tuple[Path, str, str]]:
    """Every Ginno-owned installed skill dir as ``(dir, scope, source_id)``."""
    home = paths.home()
    roots: list[tuple[Path, str, str]] = [(home / "skills", "global", "local")]
    for base, scope in ((home / "projects", "project"), (home / "agents", "agent")):
        try:
            entries = sorted(base.iterdir())
        except OSError:
            continue
        for d in entries:
            if d.is_dir() and (d / "skills").is_dir():
                roots.append((d / "skills", scope, d.name))
    out: list[tuple[Path, str, str]] = []
    for root, scope, source_id in roots:
        try:
            candidates = sorted(root.glob("*/SKILL.md"))
        except OSError:
            continue
        for p in candidates:
            if p.parent.is_symlink() or p.is_symlink() or p.parent.name.startswith("."):
                continue
            out.append((p.parent, scope, source_id))
    return out


def backfill_missing(*, force: bool = False) -> dict[str, Any]:
    """One-time initialization: fingerprint installed skills that predate the manifest.

    Runs at startup (``maintenance.run_startup_maintenance``) so historical skills
    immediately get a content-hash baseline instead of lingering as
    ``unrecorded``. Rules:

    * only directories WITHOUT a manifest entry are recorded — existing anchors
      (including ``changed`` ones) are never overwritten, so the pass cannot
      launder a tampered skill;
    * safe skills become ``confirmed``; skills carrying install scripts or a
      ``high`` scan finding become ``pending`` (the install card asks first);
    * provenance is ``legacy`` (the real origin was never recorded);
    * the pass records a ``backfill`` marker in the manifest once it completes
      with zero errors, so it runs ONCE per install/upgrade. Skills dropped
      into the skills dir AFTER that stay ``unrecorded`` (manual register) —
      a manual drop must never be auto-trusted by a restart;
    * per-skill errors are counted and skipped — never blocks startup, and a
      pass with errors is retried on the next startup.
    """
    from .loader import _parse_skill_file

    with _lock:
        data = _load_raw()
    marker = data.get("backfill") if isinstance(data.get("backfill"), dict) else {}
    if not force and marker.get("version") == BACKFILL_VERSION:
        return {"scanned": 0, "recorded": 0, "pending": 0, "skipped": 0, "errors": 0,
                "already_done": True}

    stats: dict[str, Any] = {"scanned": 0, "recorded": 0, "pending": 0, "skipped": 0,
                             "errors": 0, "already_done": False}
    for directory, scope, source_id in _iter_installed_skill_dirs():
        stats["scanned"] += 1
        try:
            parsed = _parse_skill_file(directory / "SKILL.md")
            if parsed is None:
                stats["skipped"] += 1
                continue
            name = parsed.name or directory.name
            if read_entry(scope, source_id, name) is not None:
                stats["skipped"] += 1
                continue
            body = parsed.body or ""
            scan = scan_directory(directory, body)
            scripts = detect_install_scripts(directory, body)
            needs = requires_confirmation(scan, scripts)
            record_install(
                directory,
                scope=scope,
                source_id=source_id,
                name=name,
                source={"kind": "legacy", "path": None},
                scan=scan,
                install_scripts=scripts,
                confirmation="pending" if needs else "confirmed",
                approved_scripts=[],
            )
            stats["recorded"] += 1
            if needs:
                stats["pending"] += 1
        except Exception:  # noqa: BLE001 — 单个技能失败绝不阻塞初始化
            stats["errors"] += 1
    if stats["errors"] == 0:
        with _lock:
            data = _load_raw()
            data["backfill"] = {"version": BACKFILL_VERSION, "done_at": _now()}
            _save_raw(data)
    if stats["recorded"]:
        skill_cache.invalidate()
    return stats


def confirm_skill(
    directory: Path,
    *,
    scope: str,
    source_id: str,
    name: str,
    approved_scripts: list[str] | None = None,
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Re-anchor the directory's current bytes as the confirmed state.

    Used for: first confirmation of a ``pending`` install, re-confirmation of
    a ``changed`` skill, and registering an ``unrecorded`` legacy skill.
    ``approved_scripts`` lists script PATHS (subset of the paths detected right
    now) — an approval can never name a file that is not in the scanned dir.
    """
    root = Path(directory)
    body = ""
    md = root / "SKILL.md"
    if md.is_file():
        try:
            from .loader import _parse_skill_file

            parsed = _parse_skill_file(md)
            body = (parsed.body if parsed else "") or ""
        except (OSError, ValueError):
            body = ""
    scan = scan_directory(root, body)
    scripts = detect_install_scripts(root, body)
    # Approval is keyed by the bundled script PATH (one checkbox per file, even
    # when both the file heuristic and a SKILL.md line name it).
    valid_paths = {s["path"] for s in scripts if isinstance(s.get("path"), str)}
    requested = [s for s in (approved_scripts or []) if isinstance(s, str)]
    approved = [s for s in dict.fromkeys(requested) if s in valid_paths]

    prev = read_entry(scope, source_id, name) or {}
    src_info = source if source is not None else prev.get("source") or manual_source()
    digest = directory_digest(root)
    now = _now()
    entry = {
        "digest": digest,
        "installed_at": prev.get("installed_at") or now,
        "confirmation": "confirmed",
        "confirmed_at": now,
        "source": src_info,
        "scan": scan,
        "install_scripts": scripts,
        "approved_scripts": approved,
    }
    key = _key(scope, source_id, name)
    with _lock:
        data = _load_raw()
        data["skills"][key] = entry
        _save_raw(data)
        skill_cache.invalidate()
    return {"status": "ok", "scope": scope, "source_id": source_id, "name": name, **entry}


__all__ = [
    "BACKFILL_VERSION",
    "BLOCKED_STATUSES",
    "DISABLED_STATUS",
    "backfill_missing",
    "integrity_enabled",
    "MANIFEST_FILENAME",
    "MANIFEST_VERSION",
    "classify_source",
    "confirm_skill",
    "detect_install_scripts",
    "disabled_info",
    "is_ignored_skill_dir",
    "copy_exclusions",
    "iter_skill_files",
    "directory_digest",
    "forget",
    "inspect_skill_dir",
    "manifest_path",
    "manual_source",
    "read_entry",
    "record_install",
    "requires_confirmation",
    "scan_directory",
    "scope_for_dir",
]
