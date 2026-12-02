"""Local authority for SOPFlow dispatches, shared by session creation and tools."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import jsonx as json, paths

MOUNT_KEY = "exec_mount"
MOUNT_ID = "exec-workspace"
DENIED = "[exec:permission_denied]"


class ExecRejected(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def runner_root() -> Path:
    return Path.home() / "Library" / "Application Support" / "SOPFlow" / "Runner"


def exec_root() -> Path:
    return paths.home() / "exec-dispatch"


def _private_directory(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    st = os.fstat(fd)
    if st.st_uid == os.geteuid() and not st.st_mode & 0o077:
        return fd
    os.close(fd)
    raise PermissionError("local state directory is not private")


def _read_local_file(parent: Path, name: str, limit: int, *, private: bool = False) -> bytes:
    directory = _private_directory(parent)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            mask = 0o077 if private else 0o022
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & mask:
                raise PermissionError("local state file has an unexpected owner or mode")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("local state file exceeds its size limit")
            return data
    finally:
        os.close(directory)


def create_token() -> None:
    root = exec_root()
    root.mkdir(mode=0o700, exist_ok=True)
    directory = _private_directory(root)
    try:
        try:
            fd = os.open("token", os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=directory)
        except FileExistsError:
            return
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(secrets.token_hex(32))
    finally:
        os.close(directory)


def read_token(home: Path | None = None) -> str:
    root = exec_root() if home is None else home / "exec-dispatch"
    raw = _read_local_file(root, "token", 64, private=True)
    token = raw.decode("ascii")
    if len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
        raise ValueError("invalid local exec token")
    return token


def verify_mount(runner_id: str, pa_id: str, cwd: str, access: str) -> dict:
    try:
        root = Path(cwd).resolve(strict=True)
        info = root.stat()
        if not stat.S_ISDIR(info.st_mode) or not os.access(root, os.R_OK | os.X_OK):
            raise OSError("directory is not readable")
    except (OSError, RuntimeError, ValueError):
        raise ExecRejected("directory_unavailable", "The requested directory is missing or unreadable.") from None

    for protected in (paths.home().resolve(), runner_root().resolve()):
        if root.is_relative_to(protected) or protected.is_relative_to(root):
            raise ExecRejected("permission_denied", "The directory overlaps protected runtime or runner state.")

    try:
        journal = json.loads(_read_local_file(runner_root(), f"{runner_id}.json", 8 * 1024 * 1024))
        url = urlsplit(journal["directories"][pa_id])
        if url.scheme != "file" or url.netloc not in ("", "localhost") or url.query or url.fragment:
            raise ValueError("expected a local file URL")
        approved = Path(unquote(url.path))
        tier = journal.get("directoryAccess", {}).get(pa_id, "ro")
        if not approved.is_absolute() or approved != root or tier not in ("ro", "rw"):
            raise ValueError("directory does not match local approval")
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        raise ExecRejected("permission_denied", "No matching directory approval in the local SOPFlow runner.") from None
    if access == "rw" and (tier != "rw" or not os.access(root, os.W_OK | os.X_OK)):
        raise ExecRejected("permission_denied", "This directory does not have a read-write approval.")
    return {
        "runner_id": runner_id, "pa_id": pa_id, "path": str(root),
        "access": access, "device": info.st_dev, "inode": info.st_ino,
    }


def mount_is_current(mount: dict) -> bool:
    try:
        current = verify_mount(mount["runner_id"], mount["pa_id"], mount["path"], mount["access"])
    except ExecRejected:
        return False
    return current == mount


def mount_dirs(mount: dict) -> tuple[list[dict], str]:
    path = mount["path"]
    return [{
        "id": MOUNT_ID, "path": path, "name": Path(path).name,
        "access": mount["access"], "load_rules": True, "missing": not mount_is_current(mount),
        MOUNT_KEY: mount,
    }], path


def public_mount_dirs(dirs: list[dict]) -> list[dict]:
    return [{key: value for key, value in folder.items() if key != MOUNT_KEY} for folder in dirs]
