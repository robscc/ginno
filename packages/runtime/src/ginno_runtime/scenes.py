"""External session scenes: ``$GINNO_HOME/scenes/<id>/{manifest.json, scene.mjs}``.

Session-scene protocol v1 (``examples/session-scenes/README.md``). The runtime
only discovers, validates and serves the two files; the scene code is executed
in a sandboxed worker in the webview (``chat/race/scenes/external``), never here.

Trust boundary: a scene directory is user-writable input. Everything below is
checked before a byte leaves the process — id shape, real path (no symlink or
traversal out of the scenes dir), regular file, size cap, manifest schema.
"""

from __future__ import annotations

import json
import re
import stat as stat_module
from pathlib import Path

from . import paths

SCENE_ID = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
MANIFEST_NAME = "manifest.json"
CODE_NAME = "scene.mjs"
MANIFEST_MAX_BYTES = 16 * 1024
CODE_MAX_BYTES = 2 * 1024 * 1024
MAX_ACTORS_MIN = 1
MAX_ACTORS_MAX = 60
#: Names a built-in scene already owns; an external one may not shadow it.
RESERVED_IDS = frozenset({"orbit"})
RENDERERS = ("canvas2d", "webgl")


class SceneError(Exception):
    """A scene was refused; ``reason`` is safe to show (never a file's content)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def scenes_dir(home: Path | None = None) -> Path:
    return (home if home is not None else paths.home()) / "scenes"


def valid_scene_id(scene_id: str) -> bool:
    return bool(SCENE_ID.match(scene_id)) and scene_id not in RESERVED_IDS


def parse_manifest(text: str, scene_id: str) -> dict:
    """Validate one manifest for the directory it lives in, or raise SceneError."""
    try:
        data = json.loads(text)
    except ValueError:
        raise SceneError("manifest is not valid JSON") from None
    if not isinstance(data, dict):
        raise SceneError("manifest is not an object")
    if data.get("apiVersion") != 1 or isinstance(data.get("apiVersion"), bool):
        raise SceneError("unsupported apiVersion")
    if data.get("id") != scene_id:
        raise SceneError("manifest id does not match the directory")
    renderer = data.get("renderer")
    if renderer not in RENDERERS or isinstance(renderer, bool) or data.get("entry") != CODE_NAME:
        raise SceneError("unsupported renderer or entry")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise SceneError("invalid name")
    version = data.get("version")
    if not isinstance(version, str) or not VERSION.match(version):
        raise SceneError("invalid version")
    actors = data.get("maxActors")
    if isinstance(actors, bool) or not isinstance(actors, int) or not MAX_ACTORS_MIN <= actors <= MAX_ACTORS_MAX:
        raise SceneError("invalid maxActors")
    return {"id": scene_id, "name": name.strip(), "version": version, "maxActors": actors, "renderer": renderer}


def _check_file(path: Path, limit: int, label: str) -> None:
    # lstat first: a symlink is refused even when it points at a small regular file.
    try:
        stat = path.lstat()
    except OSError:
        raise SceneError(f"{label} is missing") from None
    if not stat_module.S_ISREG(stat.st_mode):
        raise SceneError(f"{label} is not a regular file")
    if stat.st_size > limit:
        raise SceneError(f"{label} is too large")


def _read_file(path: Path, limit: int, label: str) -> str:
    _check_file(path, limit, label)
    try:
        return path.read_bytes()[: limit + 1].decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise SceneError(f"{label} cannot be read") from None


def _scene_dir(scene_id: str, root: Path) -> Path:
    if not valid_scene_id(scene_id):
        raise SceneError("invalid scene id")
    directory = root / scene_id
    # The id cannot contain a separator, so `root / scene_id` is always a direct
    # child; refusing symlinks here keeps every byte read below inside the scenes dir.
    try:
        if directory.is_symlink() or not directory.is_dir():
            raise SceneError("scene directory is missing or a symlink")
    except OSError:
        raise SceneError("scene directory cannot be inspected") from None
    return directory


def scan_scenes(home: Path | None = None) -> tuple[list[dict], list[dict]]:
    """List installable external scenes and the ones skipped, both sorted by id.

    A broken scene never blocks the others: it is reported under ``skipped``
    with a reason, and the rest of the directory is still served.
    """
    root = scenes_dir(home)
    scenes: list[dict] = []
    skipped: list[dict] = []
    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError:
        return scenes, skipped
    for entry in entries:
        name = entry.name
        if not SCENE_ID.match(name):
            continue
        if name in RESERVED_IDS:
            skipped.append({"id": name, "reason": "shadows a built-in scene"})
            continue
        try:
            directory = _scene_dir(name, root)
            # A scene is only offered when both files are sound, so the user never
            # picks one that is doomed to fail on download.
            _read_file(directory / CODE_NAME, CODE_MAX_BYTES, CODE_NAME)
            scenes.append(parse_manifest(
                _read_file(directory / MANIFEST_NAME, MANIFEST_MAX_BYTES, MANIFEST_NAME), name))
        except SceneError as error:
            skipped.append({"id": name, "reason": error.reason})
    return scenes, skipped


def read_scene_code(scene_id: str, home: Path | None = None) -> str:
    """Return ``scene.mjs`` of an installable scene, or raise SceneError."""
    root = scenes_dir(home)
    directory = _scene_dir(scene_id, root)
    # The code is only served for a scene that lists, so a broken manifest
    # cannot be paired with executable bytes.
    _check_file(directory / CODE_NAME, CODE_MAX_BYTES, CODE_NAME)
    parse_manifest(_read_file(directory / MANIFEST_NAME, MANIFEST_MAX_BYTES, MANIFEST_NAME), scene_id)
    return _read_file(directory / CODE_NAME, CODE_MAX_BYTES, CODE_NAME)
