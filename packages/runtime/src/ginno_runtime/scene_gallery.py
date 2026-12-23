"""Scene gallery: browse, install, update and uninstall external session scenes.

A gallery is a public HTTPS Git repository. ``gallery.json`` at its root is an
optional index; without one, ``plugins/*/`` is enumerated. Installation never
executes scene code: the manifest and ``scene.mjs`` are read as blobs from a
bare clone (the hardened ``git`` call the connector installer uses: anonymous
HTTPS only, no checkout, no hooks, no user credentials), validated with the
scanner's own rules, staged under a dotted directory the scanner ignores, then
moved into place atomically. An update keeps the previous directory until the
new one is in place and puts it back if anything fails.

The gallery list and installs share one cached clone per source, so what the
user saw is exactly what gets installed (same commit), and an install works
offline as long as a clone was fetched before.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from . import scenes
from .delegated_chat import connector_git

DEFAULT_SOURCE = "https://github.com/robscc/ginno-animation-gallery"
DEFAULT_LABEL = "Ginno Animation Gallery"
INDEX_NAME = "gallery.json"
INDEX_MAX_BYTES = 256 * 1024
MAX_INDEX_ITEMS = 200
PLUGINS_DIR = "plugins"
RECORD_NAME = ".installed.json"
RECORD_MAX_BYTES = 1024 * 1024
CACHE_DIR = ".gallery"
STAGING_PREFIX = ".staging-"
BACKUP_PREFIX = ".backup-"
PREVIEW_MAX_BYTES = 1024 * 1024
PREVIEW_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
SUPPORTED_API = 1
CACHE_TTL_S = 3600.0
JOB_TTL_S = 3600.0
MAX_JOBS = 20
STAGES = ("fetch", "validate", "activate")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
PLUGIN_PATH = re.compile(r"^plugins/(?P<id>[a-z][a-z0-9-]{0,47})$")

class GalleryError(Exception):
    def __init__(self, code: str, message: str = "", status: int = 422) -> None:
        self.code = code
        self.message = message
        self.status = status
        super().__init__(code)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class InstallRequest(_Contract):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,47}$")]
    source: Annotated[str, StringConstraints(min_length=1, max_length=512)] | None = None
    takeover: bool = False


# --------------------------------------------------------------------- helpers


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _from_git(error: connector_git.ConnectorError, *, missing: str, large: str) -> GalleryError:
    """Map a git failure while reading a cached clone to a gallery error."""
    if error.code == "INVALID_GIT_BLOB":
        return GalleryError(missing, "missing or not a regular file")
    if error.code == "GIT_OBJECT_TOO_LARGE":
        return GalleryError(large, "over the size limit")
    if error.code in ("GIT_TIMEOUT", "GIT_COMMAND_FAILED", "GIT_UNAVAILABLE"):
        return GalleryError("SOURCE_UNREADABLE", error.code, 503)
    return GalleryError("SOURCE_UNREADABLE", error.code, 502)


def _clone_failure(error: connector_git.ConnectorError) -> GalleryError:
    """Why fetching the source failed, in terms the UI can act on.

    "No git on this machine" stays its own code; a failed or timed-out clone is an
    unreachable source; everything else is a source that could not be read.
    """
    if error.code == "GIT_UNAVAILABLE":
        return GalleryError("GIT_UNAVAILABLE", error.code, 503)
    if error.code in ("GIT_COMMAND_FAILED", "GIT_TIMEOUT"):
        return GalleryError("SOURCE_UNREACHABLE", error.code, 503)
    if error.code == "GIT_OBJECT_TOO_LARGE":
        return GalleryError("SOURCE_TOO_LARGE", error.code, 413)
    return GalleryError("SOURCE_UNREADABLE", error.code, 502)


def _without_clone(catalog: dict) -> GalleryError:
    """The gallery has no clone to read from. The reason is kept when it is actionable."""
    error = catalog.get("error") or {}
    code = "GIT_UNAVAILABLE" if error.get("code") == "GIT_UNAVAILABLE" else "SOURCE_UNREACHABLE"
    return GalleryError(code, error.get("code", ""), 503)


def _safe_rel_path(value: object, *, max_segments: int = 6) -> str | None:
    """A repo-relative path made of plain segments only (no ``..``, no absolute)."""
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        return None
    parts = value.split("/")
    if len(parts) > max_segments or any(not SEGMENT.fullmatch(part) or part in ("..", ".") for part in parts):
        return None
    return value


def _text(row: dict, key: str, limit: int) -> str:
    value = row.get(key, "")
    if not isinstance(value, str) or len(value) > limit:
        raise GalleryError("INVALID_INDEX", f"{key} must be a string of at most {limit} characters")
    return value.strip()


def _index_item(row: object) -> dict:
    """Validate one ``gallery.json`` entry. The manifest in the repo stays the source of truth."""
    if not isinstance(row, dict):
        raise GalleryError("INVALID_INDEX", "each plugin must be an object")
    path = row.get("path")
    match = PLUGIN_PATH.fullmatch(path) if isinstance(path, str) and len(path) <= 120 else None
    if match is None or row.get("id") != match.group("id"):
        raise GalleryError("INVALID_INDEX", "path must be plugins/<id> and match id")
    item: dict = {
        "id": match.group("id"),
        "path": match.group(0),
        "listed": {},
        "description": _text(row, "description", 500),
        "author": _text(row, "author", 80),
        "license": _text(row, "license", 40),
        "preview": None,
        "bytes": None,
        "digest": None,
        "minHostApi": 1,
        "origin": "index",
    }
    name = row.get("name")
    version = row.get("version")
    renderer = row.get("renderer")
    actors = row.get("maxActors")
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise GalleryError("INVALID_INDEX", "name must be a non-empty string of at most 80 characters")
    if (not isinstance(version, str) or not scenes.VERSION.fullmatch(version)
            or renderer not in scenes.RENDERERS or isinstance(renderer, bool)
            or isinstance(actors, bool) or not isinstance(actors, int)
            or not scenes.MAX_ACTORS_MIN <= actors <= scenes.MAX_ACTORS_MAX):
        raise GalleryError("INVALID_INDEX", "version, renderer or maxActors is invalid")
    item["listed"] = {"name": name.strip(), "version": version, "renderer": renderer, "maxActors": actors}
    preview = row.get("preview")
    if preview is not None:
        safe = _safe_rel_path(preview)
        if safe is None or Path(safe).suffix.lower() not in PREVIEW_TYPES:
            raise GalleryError("INVALID_INDEX", "preview must be a relative path to a jpg, png, gif or webp")
        item["preview"] = safe
    size = row.get("bytes")
    if size is not None:
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise GalleryError("INVALID_INDEX", "bytes must be a non-negative integer")
        item["bytes"] = size
    digest = row.get("sha256")
    if digest is not None:
        if not isinstance(digest, dict) or not digest or any(
            key not in ("manifest", "code") or not isinstance(value, str) or not HEX64.fullmatch(value)
            for key, value in digest.items()
        ):
            raise GalleryError("INVALID_INDEX", "sha256 must map manifest and/or code to a hex digest")
        item["digest"] = dict(digest)
    api = row.get("minHostApi", 1)
    if isinstance(api, bool) or not isinstance(api, int) or not 1 <= api <= 99:
        raise GalleryError("INVALID_INDEX", "minHostApi must be an integer between 1 and 99")
    item["minHostApi"] = api
    return item


def parse_index(raw: bytes) -> list[dict]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise GalleryError("INVALID_INDEX", "gallery.json is not valid JSON") from None
    if (not isinstance(data, dict) or data.get("apiVersion") != 1 or isinstance(data.get("apiVersion"), bool)
            or not isinstance(data.get("plugins"), list)):
        raise GalleryError("INVALID_INDEX", "apiVersion must be 1 and plugins must be a list")
    if len(data["plugins"]) > MAX_INDEX_ITEMS:
        raise GalleryError("INVALID_INDEX", f"more than {MAX_INDEX_ITEMS} plugins")
    items, seen = [], set()
    for row in data["plugins"]:
        item = _index_item(row)
        if item["id"] in seen:
            raise GalleryError("INVALID_INDEX", f"duplicate plugin {item['id']}")
        seen.add(item["id"])
        items.append(item)
    return items


# --------------------------------------------------------------------- gallery


def _new_job(scene_id: str, kind: str) -> dict:
    return {
        "id": uuid.uuid4().hex[:16],
        "scene": scene_id,
        "kind": kind,
        "state": "running",
        "stages": dict.fromkeys(STAGES, "waiting"),
        "error": None,
        "version": None,
        "startedAt": time.time(),
    }


class SceneGallery:
    """One process-wide gallery. Bound to ``$GINNO_HOME/scenes`` per call."""

    def __init__(self) -> None:
        self._root: Path | None = None
        self._source_locks: dict[str, asyncio.Lock] = {}
        self._scene_locks: dict[str, asyncio.Lock] = {}
        self._jobs: dict[str, dict] = {}
        # One background clone per source (stale-while-revalidate) + the last failure
        # of that clone, so a later read can report ``stale`` without re-fetching.
        self._refreshes: dict[str, asyncio.Task] = {}
        self._failures: dict[str, dict] = {}

    # -- plumbing -----------------------------------------------------------

    def _bind(self) -> Path:
        root = scenes.scenes_dir()
        if root != self._root:
            for job in self._jobs.values():
                if (task := job.get("_task")) is not None:
                    task.cancel()
            for task in self._refreshes.values():
                task.cancel()
            self._source_locks.clear()
            self._scene_locks.clear()
            self._jobs.clear()
            self._refreshes.clear()
            self._failures.clear()
            self._root = root
        now = time.time()
        finished = sorted(
            (job for job in self._jobs.values() if job["state"] != "running"), key=lambda j: j["startedAt"]
        )
        for job in finished:
            if now - job["startedAt"] > JOB_TTL_S or len(self._jobs) > MAX_JOBS:
                self._jobs.pop(job["id"], None)
        return root

    @staticmethod
    def _repo_name(url: str) -> str:
        return hashlib.sha256(url.encode()).hexdigest()[:16]

    @staticmethod
    def _repo_dir(root: Path, url: str) -> Path:
        """Working directory for the git helpers: the clone lives at ``repository.git`` inside it."""
        return root / CACHE_DIR / hashlib.sha256(url.encode()).hexdigest()[:16]

    @staticmethod
    def _records(root: Path) -> dict:
        try:
            path = root / RECORD_NAME
            stat = path.lstat()
            if not path.is_file() or path.is_symlink() or stat.st_size > RECORD_MAX_BYTES:
                return {}
            data = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            return {}
        scenes_ = data.get("scenes") if isinstance(data, dict) and data.get("version") == 1 else None
        return dict(scenes_) if isinstance(scenes_, dict) else {}

    @staticmethod
    def _write_records(root: Path, records: dict) -> None:
        path = root / RECORD_NAME
        temp = root / f".{uuid.uuid4().hex}.tmp"
        payload = json.dumps({"version": 1, "scenes": records}, ensure_ascii=False, indent=1).encode()
        with open(temp, "xb") as handle:
            handle.write(payload)
        temp.chmod(0o600)
        os.replace(temp, path)

    @staticmethod
    def _public(job: dict) -> dict:
        return {key: (dict(value) if isinstance(value, dict) else value) for key, value in job.items()
                if not key.startswith("_")}

    # -- fetching -----------------------------------------------------------

    async def _fetch(self, root: Path, url: str) -> str:
        """Clone ``url`` into the cache, swapping the previous clone out atomically.

        The network clone itself runs without the source lock so readers keep
        answering from the previous clone; only the swap takes the lock, which
        also keeps a reader from seeing the repository directory mid-replace.
        """
        cache = root / CACHE_DIR
        cache.mkdir(parents=True, exist_ok=True)
        work = cache / f".refresh-{uuid.uuid4().hex}"
        work.mkdir(mode=0o700)
        try:
            commit = await connector_git.clone(work, url)
            async with self._source_locks.setdefault(url, asyncio.Lock()):
                holder = self._repo_dir(root, url)
                previous = None
                if holder.exists():
                    previous = cache / f".previous-{uuid.uuid4().hex}"
                    os.replace(holder, previous)
                holder.mkdir(mode=0o700)
                os.replace(work / "repository.git", holder / "repository.git")
                (cache / f"{self._repo_name(url)}.json").write_text(
                    json.dumps({"commit": commit, "fetchedAt": time.time()}), encoding="utf-8"
                )
                if previous is not None:
                    shutil.rmtree(previous, ignore_errors=True)
            return commit
        except connector_git.ConnectorError as error:
            raise _clone_failure(error) from None
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _cached(self, root: Path, url: str) -> dict | None:
        """The commit of a clone fetched earlier, if its repository is still on disk."""
        try:
            state = json.loads((root / CACHE_DIR / f"{self._repo_name(url)}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(state, dict) or not isinstance(state.get("commit"), str)
                or not connector_git.OID.fullmatch(state["commit"])
                or not (self._repo_dir(root, url) / "repository.git" / "HEAD").is_file()
                or not isinstance(state.get("fetchedAt"), (int, float))):
            return None
        return state

    async def _catalog_items(self, repo: Path, commit: str) -> tuple[list[dict], list[dict]]:
        """Index first; without one, enumerate ``plugins/*/`` and read each manifest."""
        try:
            tree = await connector_git._git(
                repo, "--git-dir=repository.git", "ls-tree", "-z", commit, "--", INDEX_NAME
            )
            if tree:
                return parse_index(await connector_git.blob(repo, commit, INDEX_NAME, INDEX_MAX_BYTES)), []
            raw = await connector_git._git(
                repo, "--git-dir=repository.git", "ls-tree", "-z", commit, "--", f"{PLUGINS_DIR}/"
            )
        except connector_git.ConnectorError as error:
            raise _from_git(error, missing="INVALID_INDEX", large="INVALID_INDEX") from None
        items, skipped = [], []
        for entry in filter(None, raw.split(b"\0")):
            meta, tab, name = entry.partition(b"\t")
            fields = meta.split()
            if len(fields) != 3 or fields[1] != b"tree":
                continue
            directory = name.decode("utf-8", errors="replace")
            match = PLUGIN_PATH.fullmatch(directory)
            if match is None:
                if directory.startswith(f"{PLUGINS_DIR}/"):
                    skipped.append({"id": directory[len(PLUGINS_DIR) + 1:], "reason": "invalid scene id"})
                continue
            scene_id = match.group("id")
            try:
                manifest = scenes.parse_manifest(
                    (await connector_git.blob(
                        repo, commit, f"{directory}/{scenes.MANIFEST_NAME}", scenes.MANIFEST_MAX_BYTES
                    )).decode("utf-8"),
                    scene_id,
                )
            except (connector_git.ConnectorError, scenes.SceneError, UnicodeDecodeError) as error:
                reason = getattr(error, "code", None) or getattr(error, "reason", "unreadable")
                skipped.append({"id": scene_id, "reason": reason})
                continue
            items.append({
                "id": scene_id, "path": directory, "listed": dict(manifest), "description": "", "author": "",
                "license": "", "preview": None, "bytes": None, "digest": None, "minHostApi": 1, "origin": "tree",
            })
        return items, skipped

    def _refreshing(self, url: str) -> bool:
        task = self._refreshes.get(url)
        return task is not None and not task.done()

    def _start_refresh(self, root: Path, url: str) -> asyncio.Task:
        """Start (or reuse) the one background clone for ``url``.

        It never raises to a waiter: success lands in the cache, failure is kept in
        ``_failures`` for the next read to report as ``stale``. Awaiters shield the
        task so a dropped request cannot cancel the shared clone.
        """
        task = self._refreshes.get(url)
        if task is not None and not task.done():
            return task
        self._failures.pop(url, None)

        async def run() -> None:
            try:
                await self._fetch(root, url)
            except GalleryError as failure:
                self._failures[url] = {"code": failure.code, "message": failure.message}
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - one bad clone must not take the gallery down
                self._failures[url] = {"code": "SOURCE_UNREACHABLE", "message": type(error).__name__}

        task = asyncio.create_task(run())
        self._refreshes[url] = task
        return task

    async def _catalog_view(self, root: Path, url: str) -> dict | None:
        """The clone sitting on disk as a catalog payload, or None before any clone."""
        # The swap in ``_fetch`` takes this same lock, so the commit read here is the
        # commit whose objects are in the repository for the whole read.
        async with self._source_locks.setdefault(url, asyncio.Lock()):
            cached = self._cached(root, url)
            if cached is None:
                return None
            commit, fetched_at = cached["commit"], cached["fetchedAt"]
            read_error: dict | None = None
            try:
                items, skipped = await self._catalog_items(self._repo_dir(root, url), commit)
            except GalleryError as failure:
                items, skipped = [], []
                read_error = {"code": failure.code, "message": failure.message}
            # Snapshot the background state *after* the read and refresh first: the task
            # records a failure before it finishes, so a payload can never say "not
            # refreshing" while a failed refresh is not yet reflected as stale.
            refreshing = self._refreshing(url)
            failure = self._failures.get(url)
            stale = failure is not None or read_error is not None
            error = read_error or (dict(failure) if failure else None)
            return {"source": url, "label": self._label(url), "commit": commit, "fetchedAt": fetched_at,
                    "stale": stale, "refreshing": refreshing, "error": error,
                    "items": items, "skipped": skipped}

    async def catalog(self, source: str | None = None, *, refresh: bool = False) -> dict:
        """Everything a gallery offers right now, plus how the local install state compares.

        Stale-while-revalidate: a clone already on disk is answered at once even when
        ``refresh`` is asked for or the hour-long TTL expired, while the network clone
        (5–100 s to GitHub on a slow link) runs in the background — the payload carries
        ``refreshing: true`` until it settles and the next read sees the new commit.
        Only the very first fetch waits for git, which the connector bounds at 90 s.
        """
        root = self._bind()
        try:
            url = connector_git.git_url(source or DEFAULT_SOURCE)
        except connector_git.ConnectorError as error:
            raise GalleryError(error.code, "source must be a public https Git URL") from None
        cached = self._cached(root, url)
        if cached is None:
            await asyncio.shield(self._start_refresh(root, url))
        elif refresh or time.time() - cached["fetchedAt"] > CACHE_TTL_S or self._refreshing(url):
            self._start_refresh(root, url)
        view = await self._catalog_view(root, url)
        if view is not None:
            return view
        failure = self._failures.get(url) or {"code": "SOURCE_UNREACHABLE", "message": ""}
        return {"source": url, "label": self._label(url), "commit": None, "fetchedAt": None,
                "stale": False, "refreshing": self._refreshing(url),
                "error": {"code": failure["code"], "message": failure["message"]},
                "items": [], "skipped": []}

    @staticmethod
    def _label(url: str) -> str:
        return DEFAULT_LABEL if url == DEFAULT_SOURCE else url.split("/", 3)[-1]

    # -- views --------------------------------------------------------------

    async def view(self, source: str | None = None, *, refresh: bool = False) -> dict:
        """The gallery as shown in the UI: each item with its local install state."""
        catalog = await self.catalog(source, refresh=refresh)
        root = self._bind()
        found, _ = scenes.scan_scenes()
        local = {scene["id"]: scene for scene in found}
        records = self._records(root)
        rows = []
        for item in catalog["items"]:
            scene = local.get(item["id"])
            record = records.get(item["id"])
            managed = "gallery" if record and record.get("source") else ("manual" if scene else None)
            if item["minHostApi"] > SUPPORTED_API:
                state = "incompatible"
            elif item["id"] in scenes.RESERVED_IDS:
                state = "conflict"
            elif scene is None:
                state = "installable"
            elif managed == "gallery" and self._differs(item, record, scene):
                state = "update"
            else:
                state = "installed"
            rows.append({
                "id": item["id"], "name": item["listed"]["name"], "version": item["listed"]["version"],
                "renderer": item["listed"]["renderer"], "maxActors": item["listed"]["maxActors"],
                "description": item["description"], "author": item["author"], "license": item["license"],
                "preview": item["preview"], "bytes": item["bytes"], "minHostApi": item["minHostApi"],
                "origin": item["origin"], "installed": scene is not None, "installedVersion": scene["version"] if scene else None,
                "installedAt": (record or {}).get("installedAt"), "managed": managed, "state": state,
            })
        shown = {row["id"] for row in rows}
        return {**catalog, "items": rows,
                "skipped": [row for row in catalog["skipped"] if row["id"] not in shown]}

    @staticmethod
    def _differs(item: dict, record: dict, scene: dict) -> bool:
        """A managed scene has an update when the listed version or a known digest moved."""
        if item["listed"]["version"] != scene["version"]:
            return True
        return any(
            item["digest"] and item["digest"].get(name)
            and (record.get("digest") or {}).get(name) != item["digest"][name]
            for name in ("manifest", "code")
        )

    def list_scenes(self) -> dict:
        """Scanner output, unchanged in shape; gallery-managed scenes carry their provenance.

        A scene without a record is a manual one and stays byte-identical to what the
        scanner returned before the gallery existed.
        """
        root = self._bind()
        found, _skipped = scenes.scan_scenes()
        records = self._records(root)
        for scene in found:
            record = records.get(scene["id"])
            if record and record.get("source"):
                scene["managed"] = "gallery"
                scene["source"] = record["source"]
                scene["installedAt"] = record.get("installedAt")
        return {"scenes": found}

    async def preview(self, scene_id: str, source: str | None = None) -> tuple[bytes, str]:
        catalog = await self.catalog(source)
        if catalog["commit"] is None:
            raise _without_clone(catalog)
        item = next((row for row in catalog["items"] if row["id"] == scene_id), None)
        if item is None:
            raise GalleryError("NOT_FOUND_IN_SOURCE", scene_id, 404)
        if item["preview"] is None:
            raise GalleryError("NO_PREVIEW", scene_id, 404)
        media_type = PREVIEW_TYPES[Path(item["preview"]).suffix.lower()]
        try:
            data = await connector_git.blob(
                self._repo_dir(self._bind(), catalog["source"]), catalog["commit"], item["preview"],
                PREVIEW_MAX_BYTES,
            )
        except connector_git.ConnectorError as error:
            raise _from_git(error, missing="NO_PREVIEW", large="PREVIEW_TOO_LARGE") from None
        return data, media_type

    # -- install / update ---------------------------------------------------

    async def install(self, request: InstallRequest) -> dict:
        """Start installing (or updating) one scene; returns the running job."""
        root = self._bind()
        try:
            url = connector_git.git_url(request.source or DEFAULT_SOURCE)
        except connector_git.ConnectorError as error:
            raise GalleryError(error.code, "source must be a public https Git URL") from None
        catalog = await self.catalog(url)
        if catalog["commit"] is None:
            raise _without_clone(catalog)
        item = next((row for row in catalog["items"] if row["id"] == request.id), None)
        if item is None:
            if (catalog["error"] or {}).get("code") == "INVALID_INDEX":
                raise GalleryError("INVALID_INDEX", catalog["error"]["message"], 503)
            raise GalleryError("NOT_FOUND_IN_SOURCE", request.id, 404)
        if item["minHostApi"] > SUPPORTED_API:
            raise GalleryError("UNSUPPORTED_API", f"requires protocol {item['minHostApi']}")
        if request.id in scenes.RESERVED_IDS:
            raise GalleryError("ID_CONFLICT", "shadows a built-in scene", 409)
        lock = self._scene_locks.setdefault(request.id, asyncio.Lock())
        if lock.locked():
            raise GalleryError("INSTALL_IN_PROGRESS", request.id, 409)
        await lock.acquire()
        try:
            found, _ = scenes.scan_scenes()
            local = next((scene for scene in found if scene["id"] == request.id), None)
            record = self._records(root).get(request.id)
            kind = "install"
            if local is not None:
                if not record or not record.get("source"):
                    if not request.takeover:
                        raise GalleryError(
                            "ID_CONFLICT", "a manually installed scene uses this id; takeover replaces it", 409
                        )
                elif record["source"] != url:
                    raise GalleryError("SOURCE_MISMATCH", "this scene is managed by another source", 409)
                else:
                    kind = "update"
        except BaseException:
            lock.release()
            raise
        job = _new_job(request.id, kind)
        self._jobs[job["id"]] = job
        job["_lock"] = lock
        job["_task"] = asyncio.create_task(self._run(job, url, catalog["commit"], item, request.takeover))
        return self._public(job)

    def _validate(self, item: dict, manifest_raw: bytes, code: bytes) -> dict:
        try:
            manifest = scenes.parse_manifest(manifest_raw.decode("utf-8"), item["id"])
        except UnicodeDecodeError:
            raise GalleryError("INVALID_MANIFEST", "manifest.json is not UTF-8") from None
        except scenes.SceneError as error:
            raise GalleryError("INVALID_MANIFEST", error.reason) from None
        try:
            code.decode("utf-8")
        except UnicodeDecodeError:
            raise GalleryError("INVALID_CODE", "scene.mjs is not UTF-8") from None
        digest = {"manifest": _digest(manifest_raw), "code": _digest(code)}
        for name, actual in digest.items():
            expected = (item.get("digest") or {}).get(name)
            if expected and expected != actual:
                raise GalleryError("DIGEST_MISMATCH", f"{name} does not match the gallery index")
        return {"manifest": manifest, "digest": digest}

    async def _fetch_files(self, repo: Path, commit: str, item: dict) -> tuple[bytes, bytes]:
        try:
            manifest_raw = await connector_git.blob(
                repo, commit, f"{item['path']}/{scenes.MANIFEST_NAME}", scenes.MANIFEST_MAX_BYTES
            )
            code = await connector_git.blob(repo, commit, f"{item['path']}/{scenes.CODE_NAME}", scenes.CODE_MAX_BYTES)
        except connector_git.ConnectorError as error:
            raise _from_git(error, missing="INVALID_SOURCE_FILES", large="TOO_LARGE") from None
        return manifest_raw, code

    async def _run(self, job: dict, url: str, commit: str, item: dict, takeover: bool) -> None:
        repo = self._repo_dir(self._root or Path(), url)
        inner: asyncio.Future | None = None
        version: str | None = None
        try:
            job["stages"]["fetch"] = "running"
            manifest_raw, code = await self._fetch_files(repo, commit, item)
            job["stages"]["fetch"] = "passed"
            job["stages"]["validate"] = "running"
            checked = self._validate(item, manifest_raw, code)
            version = checked["manifest"]["version"]
            job["stages"]["validate"] = "passed"
            job["stages"]["activate"] = "running"
            # Moving files runs on a thread and cannot be interrupted: shield it so a
            # cancellation during this stage reports what really happened to the files.
            inner = asyncio.ensure_future(asyncio.to_thread(
                self._activate, self._root or Path(), job, checked["manifest"]["id"], manifest_raw, code,
                url, commit, checked["digest"], version, takeover,
            ))
            await asyncio.shield(inner)
            job["stages"]["activate"] = "passed"
            job["version"] = version
            job["state"] = "succeeded"
        except asyncio.CancelledError:
            if inner is not None:
                if not inner.done():
                    with suppress(Exception, asyncio.CancelledError):
                        await inner
                if inner.done() and not inner.cancelled():
                    failure = inner.exception()
                    if failure is None:
                        job["stages"]["activate"] = "passed"
                        job["version"] = version
                        job["state"] = "succeeded"
                    else:
                        job["state"] = "failed"
                        job["error"] = {"code": getattr(failure, "code", "WRITE_FAILED"),
                                        "message": getattr(failure, "message", type(failure).__name__)}
            if job["state"] == "running":
                job["state"] = "cancelled"
                job["error"] = {"code": "CANCELLED", "message": ""}
            raise
        except GalleryError as error:
            job["state"], job["error"] = "failed", {"code": error.code, "message": error.message}
        except connector_git.ConnectorError as error:
            failure = _from_git(error, missing="INVALID_SOURCE_FILES", large="TOO_LARGE")
            job["state"], job["error"] = "failed", {"code": failure.code, "message": failure.message}
        except OSError as error:
            job["state"], job["error"] = "failed", {"code": "WRITE_FAILED", "message": type(error).__name__}
        finally:
            for stage in STAGES:
                if job["stages"][stage] == "running":
                    job["stages"][stage] = "failed"
            lock = job.pop("_lock", None)
            if lock is not None:
                lock.release()

    def _activate(self, root: Path, job: dict, scene_id: str, manifest_raw: bytes, code: bytes, url: str,
                  commit: str, digest: dict, version: str, takeover: bool) -> None:
        """Stage two files, swap them in atomically, and put the previous directory back on failure."""
        staging = root / f"{STAGING_PREFIX}{job['id']}"
        target = root / scene_id
        backup: Path | None = None
        placed = done = False
        try:
            root.mkdir(parents=True, exist_ok=True)
            staging.mkdir(mode=0o700)
            for name, payload in ((scenes.MANIFEST_NAME, manifest_raw), (scenes.CODE_NAME, code)):
                path = staging / name
                with open(path, "xb") as handle:
                    handle.write(payload)
                path.chmod(0o400)
            if target.exists() or target.is_symlink():
                if job["kind"] == "install" and not takeover:
                    raise GalleryError("ID_CONFLICT", "the scene appeared while it was being installed", 409)
                backup = root / f"{BACKUP_PREFIX}{job['id']}"
                os.replace(target, backup)
            os.replace(staging, target)
            placed = True
            records = self._records(root)
            records[scene_id] = {
                "source": url, "commit": commit, "installedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "version": version, "digest": digest,
            }
            self._write_records(root, records)
            done = True
        except OSError as error:
            raise GalleryError("WRITE_FAILED", f"{type(error).__name__}: {error}", 500) from None
        finally:
            if not done and placed:
                shutil.rmtree(target, ignore_errors=True)
            if not done and backup is not None and not (target.exists() or target.is_symlink()):
                os.replace(backup, target)
            elif done and backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
            shutil.rmtree(staging, ignore_errors=True)

    # -- jobs / uninstall ---------------------------------------------------

    def job(self, job_id: str) -> dict:
        self._bind()
        job = self._jobs.get(job_id)
        if job is None:
            raise GalleryError("JOB_NOT_FOUND", job_id, 404)
        return self._public(job)

    async def cancel(self, job_id: str) -> dict:
        self._bind()
        job = self._jobs.get(job_id)
        if job is None:
            raise GalleryError("JOB_NOT_FOUND", job_id, 404)
        task = job.get("_task")
        if job["state"] == "running" and task is not None:
            if job["stages"]["activate"] != "running":
                task.cancel()
            # Files already being moved are left to finish; the job reports their real outcome.
            with suppress(asyncio.CancelledError, Exception):
                await task
        return self._public(job)

    async def uninstall(self, scene_id: str) -> dict:
        """Remove an external scene directory and its record. Built-in ids are refused."""
        root = self._bind()
        if scene_id in scenes.RESERVED_IDS:
            raise GalleryError("BUILT_IN_SCENE", scene_id, 400)
        if not scenes.SCENE_ID.fullmatch(scene_id):
            raise GalleryError("SCENE_NOT_FOUND", scene_id, 404)
        lock = self._scene_locks.setdefault(scene_id, asyncio.Lock())
        if lock.locked():
            raise GalleryError("INSTALL_IN_PROGRESS", scene_id, 409)
        async with lock:
            def remove() -> bool:
                target = root / scene_id
                try:
                    target.lstat()
                except OSError:
                    raise GalleryError("SCENE_NOT_FOUND", scene_id, 404) from None
                if target.is_symlink() or not target.is_dir():
                    raise GalleryError("SCENE_NOT_FOUND", scene_id, 404)
                records = self._records(root)
                managed = bool(records.get(scene_id, {}).get("source"))
                shutil.rmtree(target)
                if scene_id in records:
                    records.pop(scene_id)
                    self._write_records(root, records)
                return managed

            try:
                managed = await asyncio.to_thread(remove)
            except OSError as error:
                raise GalleryError("WRITE_FAILED", f"{type(error).__name__}: {error}", 500) from None
        return {"ok": True, "id": scene_id, "managed": managed}


_gallery: SceneGallery | None = None


def gallery() -> SceneGallery:
    global _gallery
    if _gallery is None:
        _gallery = SceneGallery()
    return _gallery
