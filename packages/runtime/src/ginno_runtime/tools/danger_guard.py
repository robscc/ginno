"""Semantic fuse for destructive ``rm`` commands (home / disk / system roots).

The existing path-policy scan only looks at path-like tokens literally present
on the command line.  It misses ``rm -rf ~`` when the target is built by the
shell, and it misses scripts (``sh -c``, here-docs, ``bash script.sh``).  This
module understands the *intent* of an ``rm`` invocation: resolve its targets
(``~``, ``$HOME``, relative paths, globs) and refuse when a recursive/forced
delete would remove the user's home, a disk root, or a top-level system
directory.  Deleting ordinary subdirectories (``node_modules``, a project
folder, ``/tmp/x``) stays allowed.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

# Top-level directories whose removal is catastrophic on a real machine.
# Keep this list intentionally shallow: only the directory itself (or a glob
# rooted at it) is protected, never arbitrary descendants.
_SYSTEM_ROOTS = frozenset({
    "/", "/System", "/Library", "/Applications", "/Users", "/Volumes",
    "/usr", "/bin", "/sbin", "/etc", "/var", "/opt", "/private",
    "/dev", "/proc", "/sys", "/boot", "/home", "/root", "/srv",
    "/mnt", "/media", "/lib", "/lib64",
    # macOS resolves /etc and /var to /private/...; protect the real paths too.
    "/private/etc", "/private/var",
})

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
_WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "time", "nice"}
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _home(home: str | Path | None) -> str:
    if home is not None:
        return os.path.normpath(os.path.abspath(os.path.expanduser(str(home))))
    return os.path.normpath(os.path.abspath(os.path.expanduser("~")))


def _expand(token: str, home: str, cwd: str) -> str:
    """Expand shell variables and ``~`` for a single rm target."""
    value = token
    value = value.replace("${HOME}", home).replace("$HOME", home)
    value = value.replace("${PWD}", cwd).replace("$PWD", cwd)
    if value == "~" or value.startswith("~/"):
        value = home + value[1:]
    elif value.startswith("~"):
        value = os.path.expanduser(value)
    return value


def _protected(path: str, home: str) -> bool:
    if path in _SYSTEM_ROOTS or path == home:
        return True
    # /Users/<name> and /home/<name> are home directories too.
    parts = [p for p in path.split("/") if p]
    if len(parts) == 2 and parts[0] in ("Users", "home"):
        return True
    # A mounted volume root (/Volumes/<name>) is a whole disk.
    if len(parts) == 2 and parts[0] == "Volumes":
        return True
    return False


def _target_path(raw: str, home: str, cwd: str) -> str:
    value = _expand(raw.strip(), home, cwd)
    # Strip a trailing glob: `~/*`, `/Users/*`, `/System/**` all mean the
    # protected directory itself is the deletion root.
    if "*" in value or "?" in value or "[" in value:
        value = re.split(r"[*?\[/]", value, maxsplit=1)[0]
        if not value:
            value = "/"
    if not value:
        value = "."
    if not os.path.isabs(value):
        value = os.path.join(cwd, value)
    value = os.path.normpath(value)
    # Resolve symlinks where possible (a symlink to home must not slip by).
    try:
        value = os.path.realpath(value)
    except OSError:
        pass
    return os.path.normpath(value)


def _segment_rm_targets(tokens: list[str]) -> list[str]:
    """Return rm target tokens from one simple-command segment."""
    # Skip leading wrappers (`sudo`, `env`, `command`, ...).
    i = 0
    while i < len(tokens) and tokens[i] in _WRAPPERS:
        i += 1
        # `env KEY=value rm ...` / `sudo -u user rm ...` — skip wrapper options.
        while i < len(tokens) and (tokens[i].startswith("-") or "=" in tokens[i]):
            i += 1
    if i >= len(tokens):
        return []
    cmd = os.path.basename(tokens[i])
    if cmd != "rm":
        return []
    targets: list[str] = []
    after_dd = False
    for token in tokens[i + 1:]:
        if not after_dd and token == "--":
            after_dd = True
            continue
        if not after_dd and token.startswith("-") and token != "-":
            continue
        targets.append(token)
    return targets


def _script_bodies(command: str, cwd: str) -> list[str]:
    """Extract here-doc bodies and .sh file contents reachable from a command."""
    bodies: list[str] = []
    # Here-docs: capture lines between the delimiter and its closing line.
    lines = command.splitlines()
    idx = 0
    while idx < len(lines):
        match = _HEREDOC.search(lines[idx])
        if match:
            delimiter = match.group(2)
            body: list[str] = []
            idx += 1
            while idx < len(lines) and lines[idx].strip() != delimiter:
                body.append(lines[idx])
                idx += 1
            if body:
                bodies.append("\n".join(body))
        idx += 1
    # `bash script.sh` / `sh ./x.sh`: read the script file when it exists.
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        tokens = []
    for token in tokens:
        if token.endswith(".sh") and not token.startswith("-"):
            candidate = token if os.path.isabs(token) else os.path.join(cwd, token)
            try:
                if os.path.isfile(candidate) and os.path.getsize(candidate) <= 1_000_000:
                    bodies.append(Path(candidate).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    return bodies


def _check(command: str, home: str, cwd: str, depth: int) -> str | None:
    if depth > 3 or not command.strip():
        return None
    # 1) Inspect nested scripts (here-doc / .sh file / sh -c) first.
    for body in _script_bodies(command, cwd):
        if found := _check(body, home, cwd, depth + 1):
            return found

    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        # Unbalanced quotes: fall back to a conservative regex scan of rm lines.
        tokens = re.findall(r"rm\s+[^\n;&|]+", command)
        tokens = " ".join(tokens).split() if tokens else []

    # Split into simple-command segments at shell operators.
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in (";", "&&", "||", "|", "&", "(", ")"):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)

    for segment in segments:
        # `sh -c 'rm -rf ~'` / `bash -c "..."`: recurse into the script string.
        for i, token in enumerate(segment):
            if os.path.basename(token) in _SHELLS and i + 2 < len(segment) and segment[i + 1] == "-c":
                if found := _check(segment[i + 2], home, cwd, depth + 1):
                    return found
        for raw in _segment_rm_targets(segment):
            target = _target_path(raw, home, cwd)
            if _protected(target, home):
                return (
                    f"[error] 危险命令已阻止：rm 目标「{raw}」解析为受保护目录「{target}」"
                    "（home / 磁盘根 / 系统目录）。请改为删除具体子目录，或先确认目标路径。"
                )
    return None


def check_command(command: str, *, cwd: str | Path | None = None,
                  home: str | Path | None = None) -> str | None:
    """Return a refusal message when ``command`` would delete a protected root."""
    home_path = _home(home)
    cwd_path = os.path.normpath(os.path.abspath(str(cwd))) if cwd else os.getcwd()
    return _check(command, home_path, cwd_path, 0)
