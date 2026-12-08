"""Install, configure and activate a pinned managed delegated-chat shim."""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

from pydantic import Field

from .connector_contract import (
    ConnectionTest,
    ConnectorConfig,
    ConnectorManifest,
    ConnectorView,
    Contract,
    InstallView,
    Mode,
)
from .connector_git import ENTRY_LIMIT, MANIFEST_LIMIT, ConnectorError, blob, clone, git_url
from .shim import ShimError, ShimPool, _binding, _connect, _decode, _hello, _Instance

log = logging.getLogger(__name__)
_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
_GENERATION = re.compile(r"[a-f0-9]{32}")
_CHECK_TIMEOUT = 30.0
_MAX_JOBS = 64
_MAX_RUNNING = 4


class _Record(Contract):
    manifest: ConnectorManifest
    url: str
    commit: str
    digest: str
    revision: int = 0
    generation: str | None = None
    binding_ref: str | None = None
    mode: Mode = "review"
    values: dict[str, str] = Field(default_factory=dict)
    secret_fields_set: list[str] = Field(default_factory=list)

    @property
    def instance_id(self) -> str | None:
        return f"managed:{self.manifest.id}:{self.generation}" if self.generation else None


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir() or (os.name == "posix" and path.stat().st_mode & 0o077):
        raise ConnectorError("UNSAFE_STORAGE", 503)


def _private_json(path: Path, value: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json(path: Path, limit: int = 1024 * 1024) -> dict:
    if path.is_symlink() or path.resolve() != path or not path.is_file() or path.stat().st_size > limit:
        raise ConnectorError("INVALID_STORAGE", 503)
    return _decode(path.read_text(encoding="utf-8"))


def _python() -> str:
    if not getattr(sys, "frozen", False):
        return sys.executable
    path = os.pathsep.join(("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"))
    for name in ("python3.13", "python3.12", "python3.11", "python3"):
        if executable := shutil.which(name, path=path):
            return executable
    raise ConnectorError("PYTHON_UNAVAILABLE", 503)


def _launch(record: _Record, entry: Path, workdir: Path, action: str) -> _Instance:
    argv = (_python(), "-I", "-S", "-B", str(entry), f"--ginno-{action}")
    if action != "probe":
        argv += ("--config", str(workdir.parent / "config.json"),
                 "--secrets", str(workdir.parent / "secrets.json"), "--data-dir", str(workdir))
    return _Instance(record.instance_id or f"probe:{record.manifest.id}", argv,
                     workdir=workdir, entry=entry, entry_digest=record.digest, managed_auto=record.mode == "auto",
                     binding_ref=record.binding_ref)


async def _no_events(_instance_id: str, _event: dict) -> None:
    raise ShimError("UNEXPECTED_EVENT")


async def _protocol_probe(record: _Record, entry: Path, workdir: Path) -> None:
    connection = await _connect(_launch(record, entry, workdir, "probe"), _no_events, workdir)
    try:
        await _hello(connection, 10.0)
        if bool(connection.capabilities.get("auto_reply_cursor")) != record.manifest.auto_reply:
            raise ConnectorError("INCONSISTENT_AUTO_CAPABILITY")
    finally:
        await connection.close()


async def _connection_test(record: _Record, entry: Path, workdir: Path) -> tuple[ConnectionTest, str | None]:
    result = ConnectionTest(ok=False)
    phase = "account_binding"
    connection = None
    binding_ref = None
    try:
        connection = await _connect(_launch(record, entry, workdir, "check"), _no_events, workdir)
        await _hello(connection, 10.0)
        if record.mode == "auto" and not connection.capabilities.get("auto_reply_cursor"):
            raise ShimError("UNSUPPORTED")
        payload = await connection.request("bindings.list", {}, _CHECK_TIMEOUT)
        rows = payload.get("bindings")
        if not isinstance(rows, list) or len(rows) != 1:
            raise ShimError("INVALID_FRAME")
        binding = _binding(rows[0], connection.instance_id, connection.capabilities)
        result.stages[phase] = "passed"
        phase = "history_read"
        await connection.request("sync.head", {"binding_ref": binding["binding_ref"]}, _CHECK_TIMEOUT)
        result.stages[phase] = "passed"
        result.ok = True
        binding_ref = binding["binding_ref"]
    except (ConnectorError, ShimError, OSError, ValueError):
        result.stages[phase] = "failed"
        result.error = "ACCOUNT_OR_BINDING_UNREADABLE" if phase == "account_binding" else "HISTORY_UNREADABLE"
    finally:
        if connection is not None:
            await connection.close()
    return result, binding_ref


class ConnectorManager:
    def __init__(self, root: Path, get_pool: Callable[[], ShimPool | None], ensure_pool: Callable[[], Awaitable[ShimPool]]):
        self.root = root.parent.resolve() / root.name
        self._get_pool = get_pool
        self._ensure_pool = ensure_pool
        self._jobs: dict[str, InstallView] = {}
        self._running: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _load(self, plugin_id: str) -> _Record:
        if not _ID.fullmatch(plugin_id):
            raise ConnectorError("PLUGIN_NOT_FOUND", 404)
        path = self.root / plugin_id / "record.json"
        if not path.exists():
            raise ConnectorError("PLUGIN_NOT_FOUND", 404)
        try:
            record = _Record.model_validate(_read_json(path))
            if record.manifest.id != plugin_id or (record.generation and (
                not _GENERATION.fullmatch(record.generation) or not record.binding_ref
            )):
                raise ValueError
            return record
        except (OSError, ValueError, RecursionError):
            raise ConnectorError("INVALID_STORAGE", 503) from None

    def _records(self) -> list[_Record]:
        if not self.root.exists():
            return []
        _private_dir(self.root)
        records = []
        for item in sorted(self.root.iterdir()):
            if _ID.fullmatch(item.name):
                try:
                    records.append(self._load(item.name))
                except ConnectorError:
                    log.warning("Skipping unreadable delegated connector record")
        return records

    def instances(self) -> tuple[_Instance, ...]:
        instances = []
        for record in self._records():
            if record.generation:
                try:
                    directory = self.root / record.manifest.id
                    workdir = directory / record.generation / "data"
                    instances.append(_launch(record, directory / "entry.py", workdir, "run"))
                except ConnectorError:
                    log.warning("Delegated connector interpreter unavailable")
        return tuple(instances)

    def _view(self, record: _Record, online: bool) -> ConnectorView:
        status = "unconfigured" if record.instance_id is None else "online" if online else "offline"
        return ConnectorView(**record.model_dump(exclude={"digest", "generation", "binding_ref"}),
                             instance_id=record.instance_id, status=status)

    async def _online_ids(self, records: list[_Record]) -> set[str]:
        pool = self._get_pool()
        ids = {record.instance_id for record in records if record.instance_id is not None}
        if not pool or not ids:
            return set()
        return {binding["instance_id"] for binding in await pool.list_bindings(instance_ids=ids)}

    async def list(self) -> list[ConnectorView]:
        records = self._records()
        online = await self._online_ids(records)
        return [self._view(record, record.instance_id in online) for record in records]

    def job(self, job_id: str) -> InstallView:
        job = self._jobs.get(job_id)
        if job is None:
            raise ConnectorError("INSTALL_NOT_FOUND", 404)
        return job.model_copy(deep=True)

    def install(self, value: str) -> InstallView:
        url = git_url(value)
        for job in self._jobs.values():
            if job.url == url and job.state == "running":
                return self.job(job.id)
        if any(record.url == url for record in self._records()):
            raise ConnectorError("ALREADY_INSTALLED", 409)
        if len(self._running) >= _MAX_RUNNING:
            raise ConnectorError("TOO_MANY_INSTALLS", 429)
        if len(self._jobs) >= _MAX_JOBS:
            old = next(key for key, job in self._jobs.items() if job.state != "running")
            del self._jobs[old]
        job = InstallView(id=uuid4().hex, url=url)
        self._jobs[job.id] = job
        self._running[job.id] = asyncio.create_task(self._install(job))
        return self.job(job.id)

    async def _install(self, job: InstallView) -> None:
        phase = "clone"
        job.stages[phase] = "running"
        try:
            _private_dir(self.root)
            with tempfile.TemporaryDirectory(dir=self.root, prefix=".install-") as temp:
                staging = Path(temp) / "plugin"
                staging.mkdir(mode=0o700)
                with tempfile.TemporaryDirectory(dir=temp, prefix="git-") as git_temp:
                    git_dir = Path(git_temp)
                    commit = await clone(git_dir, job.url)
                    job.stages[phase] = "passed"
                    phase = "manifest"
                    job.stages[phase] = "running"
                    manifest = ConnectorManifest.model_validate(_decode(
                        (await blob(git_dir, commit, "ginno-connector.json", MANIFEST_LIMIT)).decode("utf-8")
                    ))
                    content = await blob(git_dir, commit, manifest.entry, ENTRY_LIMIT)
                    # Compile for syntax only. No checkout, import, hook or dependency installer.
                    compile(content, manifest.entry, "exec")
                    entry = staging / "entry.py"
                    entry.write_bytes(content)
                    entry.chmod(0o400)
                target = self.root / manifest.id
                lock = self._locks.setdefault(manifest.id, asyncio.Lock())
                async with lock:
                    if target.exists() or target.is_symlink():
                        raise ConnectorError("PLUGIN_ID_CONFLICT", 409)
                    record = _Record(manifest=manifest, url=job.url, commit=commit,
                                     digest=hashlib.sha256(content).hexdigest())
                    job.stages[phase] = "passed"
                    phase = "protocol"
                    job.stages[phase] = "running"
                    with tempfile.TemporaryDirectory(dir=temp, prefix="probe-") as probe:
                        await _protocol_probe(record, entry, Path(probe))
                    _private_json(staging / "record.json", record.model_dump())
                    staging.rename(target)
                    job.stages[phase] = "passed"
                    job.state = "succeeded"
                    job.plugin_id = manifest.id
        except asyncio.CancelledError:
            job.error = "INSTALL_CANCELLED"
            raise
        except ConnectorError as exc:
            job.error = exc.code
        except (ValueError, SyntaxError, RecursionError, ShimError, OSError):
            job.error = {"clone": "CLONE_FAILED", "manifest": "INVALID_MANIFEST_OR_ENTRY",
                         "protocol": "PROTOCOL_OR_STORAGE_FAILED"}[phase]
        finally:
            if job.state != "succeeded":
                job.stages[phase] = "failed"
                job.state = "failed"
                job.error = job.error or "INSTALL_FAILED"
            self._running.pop(job.id, None)

    def _prepare(self, plugin_id: str, config: ConnectorConfig) -> tuple[_Record, dict, dict]:
        record = self._load(plugin_id)
        if config.revision != record.revision:
            raise ConnectorError("STALE_CONFIG", 409)
        if config.mode == "auto" and not record.manifest.auto_reply:
            raise ConnectorError("AUTO_REPLY_UNSUPPORTED")
        public_ids = {field.id for field in record.manifest.fields if not field.secret}
        private_ids = {field.id for field in record.manifest.fields if field.secret}
        if config.values.keys() - public_ids or config.secrets.keys() - private_ids:
            raise ConnectorError("UNKNOWN_CONFIG_FIELD")
        old_secrets = {}
        if record.generation:
            try:
                old_secrets = _read_json(self.root / plugin_id / record.generation / "secrets.json")
            except (OSError, ValueError, RecursionError):
                raise ConnectorError("INVALID_STORAGE", 503) from None
        secrets = dict(old_secrets)
        for key, value in config.secrets.items():
            if value is None:
                secrets.pop(key, None)
            else:
                secrets[key] = value.get_secret_value()
        values = {**config.values, **secrets}
        for field in record.manifest.fields:
            value = values.get(field.id, "")
            if (not isinstance(value, str) or len(value) > 4096 or "\0" in value
                    or (field.required and not value.strip())):
                raise ConnectorError("INVALID_CONFIG_FIELD")
        return record, secrets, old_secrets

    async def _test(self, record: _Record, values: dict, secrets: dict) -> tuple[ConnectionTest, str | None]:
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".check-") as temp:
            workdir = self._write_config(Path(temp), record, values, secrets)
            return await _connection_test(record, self.root / record.manifest.id / "entry.py", workdir)

    async def test(self, plugin_id: str, config: ConnectorConfig) -> ConnectionTest:
        record, secrets, _ = self._prepare(plugin_id, config)
        result, _ = await self._test(record.model_copy(update={"mode": config.mode}), config.values, secrets)
        return result

    @staticmethod
    def _write_config(directory: Path, record: _Record, values: dict, secrets: dict) -> Path:
        _private_dir(directory)
        workdir = directory / "data"
        _private_dir(workdir)
        _private_json(directory / "config.json", {"mode": record.mode, "values": values})
        _private_json(directory / "secrets.json", secrets)
        return workdir

    async def save(self, plugin_id: str, config: ConnectorConfig) -> ConnectorView:
        if not _ID.fullmatch(plugin_id):
            raise ConnectorError("PLUGIN_NOT_FOUND", 404)
        self._load(plugin_id)
        lock = self._locks.setdefault(plugin_id, asyncio.Lock())
        async with lock:
            previous, secrets, old_secrets = self._prepare(plugin_id, config)
            same_binding_config = (previous.generation is not None
                                   and config.values == previous.values and secrets == old_secrets)
            if same_binding_config and config.mode == previous.mode:
                return self._view(previous, previous.instance_id in await self._online_ids([previous]))
            record = previous.model_copy(update={
                "mode": config.mode, "values": config.values, "secret_fields_set": sorted(secrets),
                "revision": previous.revision + 1, "generation": uuid4().hex,
            })
            if not (same_binding_config and config.mode == "review"):
                result, binding_ref = await self._test(record, config.values, secrets)
                if not result.ok:
                    raise ConnectorError(result.error or "CONNECTION_TEST_FAILED")
                record.binding_ref = binding_ref
            pool = await self._ensure_pool()
            directory = self.root / plugin_id
            generation = directory / record.generation
            committed = False

            def publish() -> None:
                nonlocal committed
                _private_json(directory / "record.json", record.model_dump())
                committed = True

            try:
                workdir = self._write_config(generation, record, config.values, secrets)
                instance = _launch(record, directory / "entry.py", workdir, "run")
                activation = asyncio.create_task(pool.replace_managed(previous.instance_id, instance, publish))
                try:
                    await asyncio.shield(activation)
                except asyncio.CancelledError:
                    await activation
                    raise
            finally:
                if not committed:
                    shutil.rmtree(generation, ignore_errors=True)
                elif previous.generation:
                    # Keep retired local delivery data. Remove their old credentials after reaping the process.
                    try:
                        (directory / previous.generation / "secrets.json").unlink(missing_ok=True)
                    except OSError:
                        log.warning("Could not remove retired delegated connector credentials")
            return self._view(record, record.instance_id in await self._online_ids([record]))

    async def close(self) -> None:
        tasks = tuple(self._running.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
