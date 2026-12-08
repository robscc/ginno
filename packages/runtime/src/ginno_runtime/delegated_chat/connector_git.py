"""Fetch an explicitly installed HTTPS repository without checking out its worktree."""

import asyncio
import os
import re
import shutil
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from .shim import _stop_process

MANIFEST_LIMIT = 32 * 1024
ENTRY_LIMIT = 2 * 1024 * 1024
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
SEGMENT = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9._-]*")
TRUSTED_PATH = os.pathsep.join(("/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin"))


class ConnectorError(Exception):
    def __init__(self, code: str, status: int = 422):
        self.code = code
        self.status = status
        super().__init__(code)


def git_url(value: str) -> str:
    if len(value) > 512 or not value.isascii() or any(char in value for char in "\\?#%"):
        raise ConnectorError("INVALID_GIT_URL")
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (not value.startswith("https://") or any(ord(char) <= 32 or ord(char) == 127 for char in value)
                or not HOST.fullmatch(host) or parts.netloc.lower() not in (host, f"{host}:443")
                or not all(SEGMENT.fullmatch(part) for part in parts.path[1:].split("/"))):
            raise ValueError
    except ValueError:
        raise ConnectorError("INVALID_GIT_URL") from None
    return f"https://{host}{parts.path}"


async def _git(cwd: Path, *args: str, limit: int = 65536, timeout: float = 90) -> bytes:
    git = shutil.which("git", path=TRUSTED_PATH)
    if git is None:
        raise ConnectorError("GIT_UNAVAILABLE", 503)
    env = {
        "PATH": TRUSTED_PATH, "HOME": str(cwd), "XDG_CONFIG_HOME": str(cwd), "LANG": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https", "GIT_LFS_SKIP_SMUDGE": "1",
    }
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        git, "-c", "http.followRedirects=false", "-c", "credential.helper=",
        "-c", "core.hooksPath=" + os.devnull, *args, cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name == "posix",
    ))
    try:
        proc = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        with suppress(OSError):
            await _stop_process(await spawn)
        raise
    try:
        async with asyncio.timeout(timeout):
            proc.stdin.close()
            output = bytearray()
            while chunk := await proc.stdout.read(min(65536, limit + 1 - len(output))):
                output.extend(chunk)
                if len(output) > limit:
                    raise ConnectorError("GIT_OBJECT_TOO_LARGE")
            if await proc.wait():
                raise ConnectorError("GIT_COMMAND_FAILED")
            return bytes(output)
    except TimeoutError:
        raise ConnectorError("GIT_TIMEOUT") from None
    finally:
        if proc.returncode is None:
            await _stop_process(proc)


async def clone(cwd: Path, url: str) -> str:
    await _git(cwd, "clone", "--bare", "--depth=1", "--no-tags", "--single-branch", "--template=",
               "--", url, "repository.git")
    commit = (await _git(cwd, "--git-dir=repository.git", "rev-parse", "--verify", "HEAD^{commit}")).decode().strip()
    if not OID.fullmatch(commit):
        raise ConnectorError("INVALID_GIT_COMMIT")
    return commit


async def blob(cwd: Path, commit: str, path: str, limit: int) -> bytes:
    raw = await _git(cwd, "--git-dir=repository.git", "ls-tree", "-z", commit, "--", path)
    meta, tab, name = raw.partition(b"\t")
    fields = meta.split()
    if (not tab or name != path.encode() + b"\0" or len(fields) != 3
            or fields[0] not in (b"100644", b"100755") or fields[1] != b"blob"
            or not OID.fullmatch(fields[2].decode("ascii", errors="replace"))):
        raise ConnectorError("INVALID_GIT_BLOB")
    return await _git(cwd, "--git-dir=repository.git", "cat-file", "blob", fields[2].decode(), limit=limit)
