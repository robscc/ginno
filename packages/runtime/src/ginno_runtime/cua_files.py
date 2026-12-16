"""Additional dispatch guard only. Does not replace the file tool's own policy."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import context_folders, paths
from .cua_access import Blocked, local_meta
from .exec_access import MOUNT_KEY, mount_dirs, mount_is_current
from .tools.path_policy import _path_denied, mount_access, resolve_mounts


@dataclass(frozen=True)
class FileSnapshot:
    session_id: str
    requested: str
    write: bool
    path: Path
    mount_generation: tuple
    identity: tuple


def _version(path: Path) -> tuple:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ()
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns


def file_snapshot(session_id: str, path: str, *, write: bool = False) -> FileSnapshot:
    meta, slug = local_meta(session_id)
    ws = paths.session_files_dir(slug, session_id).resolve()
    # Include index/library replacement so remove + re-add cannot validate an old frame.
    generation = (
        _version(paths.session_index_path(slug)),
        _version(context_folders.folders_path()),
    )
    if mount := meta.get(MOUNT_KEY):
        if not mount_is_current(mount):
            raise Blocked("CUA_MOUNT_STALE 请重新挂载。")
        dirs, primary = mount_dirs(mount)
    else:
        dirs, primary = context_folders.resolve_session_dirs(
            meta.get("context_folders") or [], meta.get("primary_folder")
        )
    mounts = resolve_mounts(dirs)
    base = Path(primary) if primary else ws
    target = (base / path).resolve()
    tier = mount_access(target, mounts)
    if (
        not path
        or (tier is None and (mount or not target.is_relative_to(ws)))
        or (write and tier == "ro")
        or paths.is_code_mode_private_path(str(target))
        or _path_denied(target, base, [r for r, _ in mounts], ws)
    ):
        raise Blocked("CUA_FILE_DENIED 请检查工作区、挂载范围及读写权限。")
    return FileSnapshot(
        session_id, path, write, target, (*generation, tuple(mounts), primary), _version(target)
    )


def revalidate_file(frame: FileSnapshot) -> Path:
    if file_snapshot(frame.session_id, frame.requested, write=frame.write) != frame:
        raise Blocked("CUA_FILE_STALE 路径或挂载已变化，请重新准备。")
    return frame.path
