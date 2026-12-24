"""Local, explicit file transfers. Run synchronously after stopping child writers.

The scheduler owns Attempt and Delivery records. Never reconstruct either from
agent text or an untrusted manifest. Give the child only its relative inputs and
output directory. Copies and read-only modes prevent accidental cross-writes,
not chmod by the same OS user. This module grants no filesystem capabilities.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

from . import paths

MAX_FILES = 128
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class ExchangeError(ValueError):
    """Invalid selection, unsafe file, or changed transfer. OS errors also propagate."""


@dataclass(frozen=True)
class Artifact:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Attempt:
    slug: str
    parent_session_id: str
    child_session_id: str
    plan_id: str | None
    item_id: str | None
    attempt_id: str
    inputs: tuple[Artifact, ...]
    expected: tuple[tuple[str, bool], ...] | None
    identities: tuple[tuple[int, int], ...]

    # Direct exchange edges, including successful deliveries with no files.
    upstream: tuple[tuple[str, str, str], ...] = ()

    @property
    def parent(self) -> Path:
        return paths.session_files_dir(self.slug, self.parent_session_id)

    @property
    def child(self) -> Path:
        return paths.session_files_dir(self.slug, self.child_session_id)

    @property
    def input_dir(self) -> Path:
        return self.child / "exchange" / self.attempt_id / "inputs"

    @property
    def output_dir(self) -> Path:
        return self.input_dir.with_name("outputs")

    @property
    def destination(self) -> Path:
        plan = "standalone" if self.plan_id is None else "plan-" + self.plan_id
        task = "child-" + self.child_session_id if self.item_id is None else "item-" + self.item_id
        return self.parent / "collaboration" / plan / task / self.attempt_id


@dataclass(frozen=True)
class Delivery:
    attempt: Attempt
    files: tuple[Artifact, ...]
    identity: tuple[int, int]

    # Live rollback journal only. Directory keys have a trailing slash.
    created: dict[str, tuple[int, int]] = field(default_factory=dict, compare=False)

    @property
    def manifest_path(self) -> Path:
        return self.attempt.destination / "manifest.json"

    def _manifest(self) -> bytes:
        a = self.attempt
        data = dict(
            version=1,
            slug=a.slug,
            parent_session_id=a.parent_session_id,
            child_session_id=a.child_session_id,
            plan_id=a.plan_id,
            item_id=a.item_id,
            attempt_id=a.attempt_id,
            files=[asdict(f) for f in self.files],
        )
        return json.dumps(data, sort_keys=True, ensure_ascii=False).encode()


def _parts(name: str) -> list[str]:
    if not isinstance(name, str) or len(name) > 2048 or any(c in name for c in "\\:\0"):
        raise ExchangeError("Invalid relative path")
    parts = name.split("/")
    if len(parts) > 32 or any(p in ("", ".", "..") or len(p.encode()) > 255 for p in parts):
        raise ExchangeError("Invalid path component")
    return parts


def _selection(names: Iterable[str]) -> list[str]:
    if isinstance(names, (str, bytes)):
        raise ExchangeError("Expected a list of paths")
    result = []
    seen = set()
    for name in names:
        _parts(name)
        key = unicodedata.normalize("NFC", name).casefold()
        if len(result) >= MAX_FILES or any(
            key == k or key.startswith(k + "/") or k.startswith(key + "/") for k in seen
        ):
            raise ExchangeError("Conflicting paths or too many files")
        seen.add(key)
        result.append(name)
    return result


@contextmanager
def _dir(
    root: int, parts: Iterable[str], *, create=False, exclusive=False, created=None
) -> Iterator[int]:
    fd = os.dup(root)
    try:
        components = tuple(parts)
        for i, part in enumerate(components):
            made = False
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    made = True
                except FileExistsError:
                    if exclusive and i == len(components) - 1:
                        raise
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            if created is not None:
                key = "/".join(components[: i + 1]) + "/"
                if made:
                    created[key] = _identity(fd)
                elif created.get(key) != _identity(fd):
                    raise ExchangeError("Unexpected staging directory")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _root(path: Path, *, create=False) -> Iterator[int]:
    # GINNO_HOME is the trusted anchor. Never resolve session paths through links.
    home = paths.home()
    fd = os.open(home, _DIR)
    try:
        with _dir(fd, path.relative_to(home).parts, create=create) as directory:
            yield directory
    finally:
        os.close(fd)


def _identity(fd: int) -> tuple[int, int]:
    s = os.fstat(fd)
    return s.st_dev, s.st_ino


def _check(path: Path, identity: tuple[int, int]) -> None:
    with _root(path) as fd:
        if _identity(fd) != identity:
            raise ExchangeError("Directory replaced")


@contextmanager
def _reader(root: int, name: str) -> Iterator[BinaryIO]:
    *parents, leaf = _parts(name)
    with _dir(root, parents) as directory:
        before = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ExchangeError("Expected a single-link regular file")
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(before, os.fstat(fd)):
                raise ExchangeError("File replaced")
            yield stream
            with _dir(root, parents) as current:
                if _identity(current) != _identity(directory):
                    raise ExchangeError("File parent replaced")
            after = os.fstat(fd)
            if (
                after.st_nlink != 1
                or after.st_ctime_ns != before.st_ctime_ns
                or not os.path.samestat(
                    after, os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                )
            ):
                raise ExchangeError("File changed during read")


@contextmanager
def _writer(root: int, name: str, *, created=None, prefix=None) -> Iterator[BinaryIO]:
    *parents, leaf = _parts(name)
    if prefix:
        parents.insert(0, prefix)
        name = prefix + "/" + name
    with _dir(root, parents, create=True, created=created) as directory:
        fd = os.open(
            leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
        )
        with os.fdopen(fd, "wb") as stream:
            if created is not None:
                created[name] = _identity(fd)
            yield stream
            stream.flush()
            os.fchmod(fd, 0o400)


def _transfer(
    src: int,
    name: str,
    remaining: int,
    dest: int | BytesIO | None = None,
    *,
    staging: Delivery | None = None,
) -> Artifact:
    with (
        _reader(src, name) as source,
        _writer(
            dest,
            name,
            created=staging.created if staging else None,
            prefix="files" if staging else None,
        )
        if isinstance(dest, int)
        else nullcontext(dest) as out,
    ):
        limit = min(MAX_FILE_BYTES, remaining)
        size = 0
        digest = hashlib.sha256()
        while chunk := source.read(min(65536, limit - size + 1)):
            size += len(chunk)
            if size > limit:
                raise ExchangeError("Transfer size limit exceeded")
            digest.update(chunk)
            if out is not None:
                out.write(chunk)
        return Artifact(name, size, digest.hexdigest())


def _validate(root: int, files: tuple[Artifact, ...]) -> None:
    for file in files:
        if _transfer(root, file.path, file.size) != file:
            raise ExchangeError("Artifact changed")


def _walk(root: int, prefix="", *, freeze=False, budget=None) -> Iterator[str]:
    if budget is None:
        budget = iter(range(MAX_FILES * 32))
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            name = prefix + entry.name
            _parts(name)
            if index >= MAX_FILES or next(budget, None) is None:
                raise ExchangeError("Too many entries")
            if entry.is_dir(follow_symlinks=False):
                with _dir(root, [entry.name]) as subdir:
                    yield from _walk(subdir, name + "/", freeze=freeze, budget=budget)
            else:
                yield name
    if freeze:
        os.fchmod(root, 0o500)


def validate_request(inputs, expected_outputs):
    """Validate the public tool contract before persisting a plan or spawning."""
    if not isinstance(inputs, (list, tuple)) or (
        expected_outputs is not None and not isinstance(expected_outputs, (list, tuple))
    ):
        raise ExchangeError("input_files and expected_outputs must be lists")
    return _rules(inputs, expected_outputs)


def _rules(inputs, expected_outputs):
    expected = None
    if expected_outputs is not None:
        rules = []
        for rule in expected_outputs:
            if (
                len(rules) >= MAX_FILES
                or not isinstance(rule, Mapping)
                or set(rule) - {"path", "required"}
                or not isinstance(rule.get("required", True), bool)
            ):
                raise ExchangeError("Invalid output rule")
            rules.append((rule.get("path"), rule.get("required", True)))
        _selection(name for name, _ in rules)
        expected = tuple(rules)
    names = _selection(inputs)
    if any(
        unicodedata.normalize("NFC", n.split("/")[0]).casefold() == "collaboration" for n in names
    ):
        raise ExchangeError("Use explicit dependencies for delivered artifacts")
    return names, expected


def prepare(
    *,
    slug: str,
    parent_session_id: str,
    child_session_id: str,
    attempt_id: str,
    plan_id: str | None = None,
    item_id: str | None = None,
    inputs: Iterable[str] = (),
    predecessors: Iterable[Delivery] = (),
    dependencies: Iterable[tuple[Delivery, str]] = (),
    expected_outputs: Iterable[Mapping] | None = None,
) -> Attempt:
    """Snapshot selected parent paths and explicit (trusted receipt, artifact path) pairs.

    Dependencies retain their original relative paths. Reuse is always an error.
    """
    for key in (
        slug,
        parent_session_id,
        child_session_id,
        attempt_id,
        *[v for v in (plan_id, item_id) if v is not None],
    ):
        if len(_parts(key)) != 1:
            raise ExchangeError("Invalid identifier")
    names, expected = _rules(inputs, expected_outputs)
    upstream = []
    for receipt in predecessors:
        source = receipt.attempt
        if not source.item_id or (source.slug, source.parent_session_id, source.plan_id) != (
            slug,
            parent_session_id,
            plan_id,
        ):
            raise ExchangeError("Invalid predecessor scope")
        if not receipt.files:
            verify(receipt)
        upstream.append((source.item_id, source.child_session_id, source.attempt_id))
    deps = []
    for delivery, name in dependencies:
        if (
            len(deps) >= MAX_FILES
            or delivery.attempt.slug != slug
            or delivery.attempt.parent_session_id != parent_session_id
        ):
            raise ExchangeError("Invalid dependency scope")
        deps.append((delivery, name))
    _selection(names + [n for _, n in deps])
    args = (slug, parent_session_id, child_session_id, plan_id, item_id, attempt_id)
    a = Attempt(*args, (), expected, ())
    snapshots = []
    remaining = MAX_TOTAL_BYTES
    with _root(a.parent, create=True) as parent, _root(a.child, create=True) as child:
        if _identity(parent) == _identity(child):
            raise ExchangeError("Sessions must differ")
        with (
            _dir(child, ["exchange", attempt_id], create=True, exclusive=True) as task,
            _dir(task, ["inputs"], create=True, exclusive=True) as inp,
            _dir(task, ["outputs"], create=True, exclusive=True) as out,
        ):
            ids = tuple(map(_identity, (parent, child, inp, out)))
            for name in names:
                file = _transfer(parent, name, remaining, inp)
                remaining -= file.size
                snapshots.append(file)
            for delivery, name in deps:
                original = next((f for f in delivery.files if f.path == name), None)
                if original is None:
                    raise ExchangeError("Undeclared dependency")
                # Never write unverified bytes into the next child's workspace.
                with BytesIO() as buffer:
                    with _verified_dir(delivery) as src:
                        file = _transfer(src, name, min(remaining, original.size), buffer)
                    if file != original:
                        raise ExchangeError("Dependency changed")
                    with _writer(inp, name) as stream:
                        stream.write(buffer.getvalue())
                remaining -= file.size
                snapshots.append(file)
            list(_walk(inp, freeze=True))
            _validate(inp, tuple(snapshots))
            for path, identity in zip(
                (a.parent, a.child, a.input_dir, a.output_dir), ids, strict=True
            ):
                _check(path, identity)
    return Attempt(*args, tuple(snapshots), expected, ids, tuple(sorted(upstream)))


def collect(attempt: Attempt, *, success: bool) -> Delivery | None:
    """Consume once, including failures. Only a completed manifest constitutes delivery.

    Single-consumption contract: the first call claims the attempt by creating
    the exclusive ``consumed`` marker (whether it succeeds or not); any later
    call raises ``ExchangeError("Outputs already collected")`` instead of
    leaking a raw ``FileExistsError``. Callers should treat this as a duplicate
    finalize — the first caller owns the outcome.
    """
    a = attempt
    roots = (a.parent, a.child, a.input_dir, a.output_dir)
    with _root(a.output_dir.parent) as task:
        try:
            os.mkdir("consumed", 0o700, dir_fd=task)
        except FileExistsError:
            raise ExchangeError("Outputs already collected") from None
    if success is not True:
        return None
    with _root(a.output_dir) as out:
        for path, identity in zip(roots, a.identities, strict=True):
            _check(path, identity)
        if _identity(out) != a.identities[-1]:
            raise ExchangeError("Output directory replaced")
        with _root(a.input_dir) as inp:
            _validate(inp, a.inputs)
        rules = (
            a.expected
            if a.expected is not None
            else [(n, True) for n in sorted(_selection(_walk(out)))]
        )
        files = []
        remaining = MAX_TOTAL_BYTES
        for name, required in rules:
            try:
                file = _transfer(out, name, remaining)
            except FileNotFoundError:
                if not required:
                    continue
                raise ExchangeError(f"Missing required output: {name}") from None
            if a.expected is not None and not file.size:
                raise ExchangeError(f"Empty expected output: {name}")
            remaining -= file.size
            files.append(file)
        with _staging(a, tuple(files)) as (dest, receipt):
            with _dir(
                dest, ["files"], create=True, exclusive=True, created=receipt.created
            ) as published:
                for file in files:
                    if _transfer(out, file.path, file.size, dest, staging=receipt) != file:
                        raise ExchangeError("Output changed")
                _validate(published, receipt.files)
            for path, identity in zip(roots, a.identities, strict=True):
                _check(path, identity)
            _check(a.destination, receipt.identity)
            manifest = receipt._manifest()
            if len(manifest) > MAX_MANIFEST_BYTES:
                raise ExchangeError("Manifest too large")
            with _writer(dest, "manifest.json", created=receipt.created) as stream:
                stream.write(manifest)
            verify(receipt)
            return receipt


def discard(delivery: Delivery) -> None:
    """Roll back only known files in the exclusive attempt, never recurse into unknown trees."""
    a = delivery.attempt
    *parents, leaf = a.destination.relative_to(a.parent).parts
    with (
        _root(a.parent) as parent,
        _dir(parent, parents) as container,
        _dir(container, [leaf]) as dest,
    ):
        if _identity(parent) != a.identities[0] or _identity(dest) != delivery.identity:
            raise ExchangeError("Refusing cleanup of replaced delivery")
        # Reverse creation order removes children before their directories.
        for name, identity in reversed(delivery.created.items()):
            *parts, filename = name.rstrip("/").split("/")
            if name != "manifest.json" and name != "files/":
                if not name.startswith("files/"):
                    raise ExchangeError("Invalid staging entry")
                _parts(name.removeprefix("files/").removesuffix("/"))
            with _dir(dest, parts, created=delivery.created) as fd:
                st = os.stat(filename, dir_fd=fd, follow_symlinks=False)
                if (st.st_dev, st.st_ino) != identity:
                    raise ExchangeError("Refusing cleanup of replaced entry")
                remove = os.rmdir if name.endswith("/") else os.unlink
                remove(filename, dir_fd=fd)
        _check(a.destination, delivery.identity)
        os.rmdir(leaf, dir_fd=container)


@contextmanager
def _staging(a: Attempt, files: tuple[Artifact, ...]):
    with _root(a.parent) as parent:
        if _identity(parent) != a.identities[0]:
            raise ExchangeError("Parent replaced")
        with _dir(
            parent, a.destination.relative_to(a.parent).parts, create=True, exclusive=True
        ) as dest:
            receipt = Delivery(a, files, _identity(dest))
            try:
                yield dest, receipt
            except BaseException:
                try:
                    discard(receipt)
                except (OSError, ExchangeError):
                    logging.getLogger(__name__).exception(
                        "Incomplete rollback of %s", a.destination
                    )
                raise


@contextmanager
def _verified_dir(delivery: Delivery) -> Iterator[int]:
    a = delivery.attempt
    _check(a.parent, a.identities[0])
    with _root(a.destination) as dest:
        if _identity(dest) != delivery.identity:
            raise ExchangeError("Delivery directory replaced")
        with _reader(dest, "manifest.json") as stream:
            if stream.read(MAX_MANIFEST_BYTES + 1) != delivery._manifest():
                raise ExchangeError("Manifest changed")
        with _dir(dest, ["files"]) as published:
            yield published
        _check(a.destination, delivery.identity)


def verify(delivery: Delivery) -> tuple[Artifact, ...]:
    """Re-read the manifest and hash every listed file against the trusted receipt."""
    with _verified_dir(delivery) as published:
        _validate(published, delivery.files)
    return delivery.files
