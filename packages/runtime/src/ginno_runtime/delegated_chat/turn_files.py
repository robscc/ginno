"""Read the intersection of a mandate's selected files and its owner's workspace."""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path

from .. import context_folders, paths, settings_store
from ..exec_access import MOUNT_KEY, mount_dirs, mount_is_current
from ..permission.policy import PermissionPolicy
from ..session_meta import _session_meta_list
from ..tools.path_policy import _always_deny_roots, _path_denied, resolve_mounts

_MAX_FILE_BYTES = 64 * 1024


def owner_meta(context: dict) -> dict | None:
    slug, sid = context["project_slug"], context["session_id"]
    if any(Path(value).name != value or value in ("", ".", "..") for value in (slug, sid)):
        raise ValueError("Invalid delegated chat owner")
    return next((meta for meta in _session_meta_list(slug) if meta.get("id") == sid), None)


def _workspace(context: dict) -> tuple[Path, Path, list[Path]]:
    meta = owner_meta(context)
    if meta is None:
        raise PermissionError("Owner workspace unavailable")
    workspace = paths.session_files_dir(context["project_slug"], context["session_id"])
    # Resolve the runtime home, then require its session directory hierarchy to
    # be intact. A symlink in internal state cannot add a workspace root.
    home = paths.home()
    own = home.resolve() / workspace.relative_to(home)
    if own.resolve() != own:
        raise PermissionError("Owner workspace unavailable")
    mount = meta.get(MOUNT_KEY)
    if mount:
        if not mount_is_current(mount):
            raise PermissionError("Workspace authorization changed")
        dirs, primary = mount_dirs(mount)
    else:
        dirs, primary = context_folders.resolve_session_dirs(
            meta.get("context_folders") or [], meta.get("primary_folder")
        )
    roots = [path for path, _ in resolve_mounts(dirs)]
    base = Path(primary).expanduser().resolve() if primary else own
    if primary and base not in roots:
        raise PermissionError("Primary workspace unavailable")
    return own, base, roots


def _path(base: Path, value: str) -> Path:
    return Path(os.path.abspath(base / Path(value).expanduser()))


def _matches_protected_root(path: Path, root: Path) -> bool:
    # macOS can resolve differently cased or canonically equivalent spellings
    # to the same inode. Use the conservative match only to deny access.
    folded_path = unicodedata.normalize("NFC", str(path).casefold())
    folded_root = unicodedata.normalize("NFC", str(root).casefold())
    return Path(folded_path).is_relative_to(folded_root)


def _authorized_path(context: dict, value: str) -> Path:
    own, base, mounts = _workspace(context)
    path = _path(base, value).resolve(strict=True)
    # The owner session's uploads are the only eligible files under the
    # runtime home, even if the user mounted a broader directory for chat.
    if _matches_protected_root(path, paths.home().resolve()) and not path.is_relative_to(own):
        raise PermissionError("Protected runtime file")
    if not any(path.is_relative_to(root) for root in [own, *mounts]):
        raise PermissionError("Outside owner workspace")
    # Stored grants name concrete paths. Normalizing a grant lexically avoids
    # following a symlink substituted for an approved file after approval.
    if not any(
        path == _path(base, value) for value in context.get("resources") or []
        if isinstance(value, str) and value
    ):
        raise PermissionError("File not selected for this mandate")
    if _path_denied(path, base, mounts, own) or any(
        _matches_protected_root(path, Path(root).resolve()) for root in _always_deny_roots()
    ):
        raise PermissionError("Protected local file")

    settings = settings_store.load_doc()
    if settings.corrupt:
        raise PermissionError("Local permission settings unavailable")
    policy = PermissionPolicy.from_settings(settings.data)
    # A file selection is an explicit read approval. Explicit deny/ask rules
    # still take precedence, including when the regular chat uses bypass mode.
    if any(rule.matches("read_file", repr({"path": str(path)})) for rule in [*policy.deny, *policy.ask]):
        raise PermissionError("Local policy requires owner action")
    return path


def _read_regular(path: Path) -> str:
    # Open each component without following symlinks, including any installed
    # between resolution/permission checks and open(). Non-blocking open plus
    # fstat also prevents a substituted FIFO from hanging the tool.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, directory_flags)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise PermissionError("Only regular files are readable")
            data = stream.read(_MAX_FILE_BYTES + 1)
    finally:
        os.close(directory)
    if len(data) > _MAX_FILE_BYTES or b"\0" in data:
        raise ValueError("Expected a UTF-8 text file up to 64 KiB")
    return data.decode("utf-8")


def read_authorized_file(context: dict, value: str) -> tuple[str, str]:
    """Return the canonical source path and the bounded UTF-8 result."""
    path = _authorized_path(context, value)
    return str(path), _read_regular(path)


def file_still_authorized(context: dict, path: str) -> bool:
    try:
        return _authorized_path(context, path) == Path(path)
    except (OSError, RuntimeError, ValueError):
        return False
