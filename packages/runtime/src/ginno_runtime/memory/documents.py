"""Versioned MEMORY.md documents and audited private edits under the P1 → store locks."""

from __future__ import annotations

import hashlib
import re
import time
from contextlib import contextmanager
from pathlib import Path

from ..atomic_json import write_text
from .store import (
    SCOPE_GLOBAL,
    MemoryStore,
    MemoryStoreError,
    _MARKER,
    _split_index,
    read_document,
    _lock,
    global_store,
)

_VERSION = re.compile(r"MEMORY-\d{8}-\d{6}(?:-\d+)?\.md")


def revision(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def check_revision(expected: str | int, current: str | int) -> None:
    if expected != current:
        raise MemoryStoreError(
            "revision_conflict",
            "memory changed since it was read",
            409,
            current_revision=current,
            retryable=True,
        )


def _versions() -> list[Path]:
    directory = global_store().backups_dir
    if directory.is_symlink() or directory.parent.is_symlink():
        raise MemoryStoreError("unsafe_path", "invalid memory backup directory", 409)
    return sorted(
        (
            p
            for p in directory.glob("MEMORY-*.md")
            if _VERSION.fullmatch(p.name) and not p.is_symlink() and p.is_file()
        ),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )


def global_document(version_id: str | None = None) -> dict:
    with _lock(SCOPE_GLOBAL):
        current = read_document(global_store().index_path)
        versions = _versions()
        result = {"ok": True, "revision": revision(current)}
        if version_id is not None:
            path = next((p for p in versions if p.name == version_id), None)
            if path is None:
                raise MemoryStoreError("version_not_found", "memory version not found", 404)
            return {**result, "id": path.name, "content": path.read_bytes().decode()}
        return {
            **result,
            "content": current,
            "versions": [
                {"id": p.name, "at": p.stat().st_mtime, "bytes": p.stat().st_size} for p in versions
            ],
        }


def replace_global(content: str, expected: str | None = None) -> dict:
    """All global writers serialize with version validation and previous-content backup."""
    with _lock(SCOPE_GLOBAL):
        store = global_store()
        current = read_document(store.index_path)
        if expected is not None:
            check_revision(expected, revision(current))
        backup = None
        if current != content:
            older = _versions()
            if store.index_path.exists():
                store.backups_dir.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                backup = store.backups_dir / f"MEMORY-{stamp}-{time.time_ns()}.md"
                write_text(backup, current, replace=False)
            try:
                store.index_path.parent.mkdir(parents=True, exist_ok=True)
                write_text(store.index_path, content, preserve_mode=True)
            except OSError:
                if backup:
                    backup.unlink(missing_ok=True)
                raise
            for path in older[9 if backup else 10 :]:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass  # Retention is best effort after publishing.
        return {
            "ok": True,
            "content": content,
            "revision": revision(content),
            **({"backup": str(backup)} if backup else {}),
        }


@contextmanager
def editing(store: MemoryStore):
    with _lock(f"p1:{store.key}"), _lock(store.key):
        yield


@contextmanager
def _rollback(paths: list[Path]):
    snapshots = {path: read_document(path) if path.exists() else None for path in paths}
    try:
        yield
    except Exception as exc:
        failed = []
        for path, original in snapshots.items():
            try:
                if original is None:
                    path.unlink(missing_ok=True)
                elif not path.exists() or read_document(path) != original:
                    write_text(path, original, preserve_mode=True)
            except OSError:
                failed.append(path.name)
        if failed:
            raise MemoryStoreError(
                "rollback_failed", "reload before retrying", 500, files=failed
            ) from exc
        if isinstance(exc, OSError):
            raise MemoryStoreError("write_failed", "memory write rolled back", 500) from exc
        raise


def index_document(store: MemoryStore) -> dict:
    with editing(store):
        content = read_document(store.index_path)
        try:
            head, generated, tail = _split_index(content)
            valid = True
        except MemoryStoreError:
            head, generated, tail = content, "", ""
            valid = False
        return {
            "ok": True,
            "content": content,
            "revision": revision(content),
            "editable": valid,
            "before": head,
            "generated": generated,
            "after": tail,
        }


def save_index(store: MemoryStore, before: str, after: str, expected: str) -> dict:
    from . import p1_core as p1

    with editing(store):
        doc = index_document(store)
        check_revision(expected, doc["revision"])
        if (
            not doc["editable"]
            or _MARKER.search(before)
            or _MARKER.search(after)
            or (after and not doc["generated"])
        ):
            raise MemoryStoreError("invalid_index", "invalid or reserved index marker")
        content = before + doc["generated"] + after
        if content != doc["content"]:
            with _rollback([store.index_path, store.state_path, p1._changes_path(store)]):
                store.index_path.parent.mkdir(parents=True, exist_ok=True)
                write_text(store.index_path, content, preserve_mode=True)
                store._bump(store._state())
                p1.record_change(
                    store.agent_id,
                    "edit",
                    detail="MEMORY.md",
                    target="index",
                    before=[doc["before"], doc["after"]],
                    after=[before, after],
                )
        return index_document(store)


def edit_entries(store: MemoryStore, edits: list[tuple], expected: int | None) -> dict:
    from . import p1_core as p1

    with editing(store):
        if expected is not None:
            check_revision(expected, store.revision)
        live = {e.id: e for e in store.entries()}
        records = p1._load_entries(store)
        paths = [
            store.state_path,
            store.index_path,
            p1._changes_path(store),
            p1._p1_dir(store) / "entries.json",
        ]
        seen = set()
        for eid, _, _, _ in edits:
            if eid in seen:
                raise MemoryStoreError("duplicate_entry", "duplicate entry id")
            seen.add(eid)
            if eid not in live:
                raise MemoryStoreError("entry_not_found", "entry not found", 404)
            if (
                expected is not None
                and records.get(eid, {}).get("state", "effective") != "effective"
            ):
                raise MemoryStoreError(
                    "inactive_entry", "entry is archived or superseded", 409, entry_id=eid
                )
            paths.append(store.entries_dir / live[eid].filename)
        with _rollback(paths):
            updated = store.update_many(edits)
            changes = []
            for entry in updated:
                if entry.id in records:
                    records[entry.id]["dedupe_key"] = p1._dedupe_key(entry.text)
                old = live[entry.id]
                p1.record_change(
                    store.agent_id,
                    "pin" if old.pinned != entry.pinned and old.text == entry.text else "edit",
                    entry_id=entry.id,
                    detail=entry.summary,
                    before=old.text,
                    after=entry.text,
                    batch=changes,
                )
            p1._append_changes(store, changes)
            if seen.intersection(records):
                p1._save_json(store, "entries.json", records)
        return {
            "ok": True,
            "revision": store.revision,
            "entries": [p1.fact_of(store, e, records).to_dict() for e in updated],
        }
