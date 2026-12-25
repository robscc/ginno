"""Scoped memory stores (agent-product-review 技术方案 §6).

一个作用域（global / agent）对应一个 :class:`MemoryStore`。内容目录与工作目录分离：

|作用域|索引|条目目录|工作目录（池 / 草稿 / 备份 / 墓碑）|
|---|---|---|---|
|agent|``agents/<id>/MEMORY.md``|``agents/<id>/memory/``|``agents/<id>/.memory/``|
|global|``MEMORY.md``|—（沿用 pool/drafts 旧布局）|``memory/``|

* 新条目 ``memory/<uuid>.md`` 带 frontmatter；无 frontmatter 的旧文件只读展示，需显式导入。
* 索引中 ``<!-- ginno:entries:start/end -->`` 之间是可重建投影，块外为用户手写内容，原样保留。
* 候选、草稿、备份、墓碑都在 ``.memory/``，不会被条目扫描读到。
* 删除写墓碑；同 ``entry_id`` 的迟到写入（旧草稿、并发候选）一律拒绝，不复活。
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any

from .. import paths
from ..atomic_json import write_text

SCOPE_GLOBAL = "global"
SCOPE_AGENT = "agent"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_ENTRY_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_FM_SPLIT = re.compile(r"^---\s*$")
_BLOCK_START = "<!-- ginno:entries:start -->"
_BLOCK_END = "<!-- ginno:entries:end -->"
_BOOL = {"true": True, "false": False}
_LOCKS: dict[str, RLock] = {}
_LOCKS_GUARD = RLock()


class MemoryStoreError(Exception):
    def __init__(self, code: str, message: str, status: int = 422, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra
        for key, value in extra.items():
            setattr(self, key, value)

    def payload(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


_MARKER = re.compile(r"<!--\s*ginno\s*:\s*entries\b", re.I)


def read_document(path: Path) -> str:
    if path.is_symlink():
        raise MemoryStoreError("unsafe_path", "memory links are not supported", 409)
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return ""


def _split_index(content: str) -> tuple[str, str, str]:
    """Allow no managed block or one exact, ordered pair of reserved markers."""
    head, start, rest = content.partition(_BLOCK_START)
    body, end, tail = rest.partition(_BLOCK_END)
    if bool(start) != bool(end) or any(_MARKER.search(part) for part in (head, body, tail)):
        raise MemoryStoreError("invalid_index", "invalid or reserved index marker")
    return head, start + body + end, tail


def valid_agent_id(agent_id: str) -> bool:
    return bool(_ID_RE.fullmatch(agent_id or "")) and agent_id not in {"memory", ".memory"}


@dataclass
class MemoryEntry:
    id: str
    text: str
    revision: int = 1
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    source_session: str | None = None
    turn_id: str | None = None
    actor: str = "user"
    pinned: bool = False
    summary: str = ""
    legacy: bool = False  # 无 frontmatter 的旧文件：只读，待显式导入

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def filename(self) -> str:
        return f"{self.id}.md"


def _lock(key: str) -> RLock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, RLock())


def _frontmatter(entry: MemoryEntry) -> str:
    lines = ["---"]
    for key in ("id", "revision", "created", "updated", "source_session", "turn_id", "actor", "pinned"):
        value = getattr(entry, key)
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        lines.append(f"{key}: {value}")
    lines.append("---")
    return "\n".join(lines)


def _parse(text: str, filename: str) -> MemoryEntry | None:
    lines = text.split("\n")
    if not lines or not _FM_SPLIT.match(lines[0]):
        return None
    meta: dict[str, Any] = {}
    end = None
    for i in range(1, len(lines)):
        if _FM_SPLIT.match(lines[i]):
            end = i
            break
        key, sep, value = lines[i].partition(":")
        if sep:
            meta[key.strip()] = value.strip()
    if end is None:
        return None
    entry_id = str(meta.get("id") or filename.removesuffix(".md"))
    if filename != f"{entry_id}.md":
        return None
    try:
        revision = int(meta.get("revision") or 1)
    except ValueError:
        return None
    created = updated = time.time()
    try:
        created = float(meta.get("created") or created)
        updated = float(meta.get("updated") or created)
    except ValueError:
        return None
    return MemoryEntry(
        id=entry_id,
        text="\n".join(lines[end + 1 :]).strip(),
        revision=max(revision, 1),
        created=created,
        updated=updated,
        source_session=(str(meta["source_session"]) if meta.get("source_session") not in (None, "") else None),
        turn_id=(str(meta["turn_id"]) if meta.get("turn_id") not in (None, "") else None),
        actor=str(meta.get("actor") or "user"),
        pinned=_BOOL.get(str(meta.get("pinned")).lower(), False),
    )


def _summary(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip().lstrip("#-*> ")[:80]
    return ""


class MemoryStore:
    def __init__(self, scope: str, agent_id: str | None = None) -> None:
        if scope == SCOPE_AGENT and not valid_agent_id(agent_id or ""):
            raise MemoryStoreError("invalid_agent", "invalid agent id", 404)
        self.scope = scope
        self.agent_id = agent_id if scope == SCOPE_AGENT else None

    # -- paths -------------------------------------------------------------
    @property
    def base(self) -> Path:
        return paths.agents_dir() / str(self.agent_id) if self.agent_id else paths.home()

    @property
    def index_path(self) -> Path:
        if self.agent_id:
            return paths.agent_memory_index_path(self.agent_id)
        return paths.memory_index_path()

    @property
    def entries_dir(self) -> Path | None:
        return self.base / "memory" if self.agent_id else None

    @property
    def work_dir(self) -> Path:
        return self.base / ".memory" if self.agent_id else paths.memory_dir()

    @property
    def pool_dir(self) -> Path:
        return self.work_dir / "pool"

    @property
    def drafts_dir(self) -> Path:
        return self.work_dir / "drafts"

    @property
    def backups_dir(self) -> Path:
        return self.work_dir / "backups"

    @property
    def state_path(self) -> Path:
        return self.work_dir / "state.json"

    @property
    def key(self) -> str:
        return self.agent_id or SCOPE_GLOBAL

    # -- index revision + tombstones ---------------------------------------
    def _state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8") or "{}")
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        write_text(self.state_path, json.dumps(state, ensure_ascii=False, indent=2), replace=True)

    @property
    def revision(self) -> int:
        """Store revision: bumps on every entry/index change (draft base-version check)."""
        return int(self._state().get("revision") or 0)

    def _bump(self, state: dict[str, Any]) -> None:
        state["revision"] = int(state.get("revision") or 0) + 1
        self._save_state(state)

    def tombstones(self) -> list[str]:
        return list(self._state().get("tombstones") or [])

    def is_deleted(self, entry_id: str) -> bool:
        return entry_id in self.tombstones()

    # -- entries -----------------------------------------------------------
    def entries(self, *, include_deleted: bool = False) -> list[MemoryEntry]:
        if not self.agent_id or self.entries_dir.is_symlink():
            return []
        out: list[MemoryEntry] = []
        dead = set(self.tombstones())
        directory = self.entries_dir
        try:
            files = sorted(directory.glob("*.md")) if directory.exists() else []
            for f in files:
                if f.is_symlink() or not f.is_file() or (not include_deleted and f.stem in dead):
                    continue
                try:
                    text = f.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    continue
                entry = _parse(text, f.name)
                if entry is None:
                    out.append(MemoryEntry(id=f.stem, text=text.strip(), legacy=True, summary=_summary(text)))
                    continue
                entry.summary = _summary(entry.text)
                out.append(entry)
        except OSError:
            return out
        return sorted(out, key=lambda e: (not e.pinned, -(e.updated or 0), e.id))

    def get(self, entry_id: str) -> MemoryEntry | None:
        for entry in self.entries(include_deleted=True):
            if entry.id == entry_id:
                return None if self.is_deleted(entry_id) else entry
        return None

    def create(
        self,
        text: str,
        *,
        source_session: str | None = None,
        turn_id: str | None = None,
        actor: str = "user",
        pinned: bool = False,
        entry_id: str | None = None,
    ) -> MemoryEntry:
        if not self.agent_id:
            raise MemoryStoreError("read_only", "global memory is managed via /api/memory", 403)
        if any("\n" in value or "\r" in value for value in (source_session or "", turn_id or "", actor)):
            raise MemoryStoreError("invalid_source", "source metadata must be single-line")
        text = (text or "").strip()
        if not text or len(text) > 4000:
            raise MemoryStoreError("invalid_text", "text must be 1..4000 chars")
        with _lock(self.key):
            eid = entry_id or secrets.token_hex(16)
            if not _ENTRY_ID_RE.fullmatch(eid):
                raise MemoryStoreError("invalid_entry_id", "entry id must be 32 hex chars")
            if self.is_deleted(eid):
                raise MemoryStoreError("entry_deleted", "entry was deleted and cannot be revived", 409)
            path = self.entries_dir / f"{eid}.md"  # type: ignore[union-attr]
            if path.exists():
                raise MemoryStoreError("entry_exists", "entry already exists", 409)
            now = time.time()
            entry = MemoryEntry(
                id=eid, text=text, created=now, updated=now, source_session=source_session,
                turn_id=turn_id, actor=actor, pinned=pinned,
            )
            index = self._validated_index()
            self.entries_dir.mkdir(parents=True, exist_ok=True)  # type: ignore[union-attr]
            write_text(path, _frontmatter(entry) + "\n" + text + "\n", replace=False)
            state = self._state()
            self._bump(state)
            self._rebuild_block(index)
        entry.summary = _summary(text)
        return entry

    def update(self, entry_id: str, *, text: str | None = None, pinned: bool | None = None,
               expected_revision: int | None = None) -> MemoryEntry:
        return self.update_many([(entry_id, expected_revision, text, pinned)])[0]

    def update_many(self, edits: list[tuple[str, int | None, str | None, bool | None]]) -> list[MemoryEntry]:
        """Validate the whole set before publishing. Caller owns multi-file rollback."""
        with _lock(self.key):
            live = {entry.id: entry for entry in self.entries()}
            updated = []
            for entry_id, expected_revision, text, pinned in edits:
                current = live.get(entry_id)
                if current is None:
                    raise MemoryStoreError("entry_not_found", "entry not found", 404)
                if current.legacy:
                    raise MemoryStoreError("legacy_read_only", "legacy entry must be imported before editing", 409)
                if expected_revision is not None and expected_revision != current.revision:
                    raise MemoryStoreError("revision_conflict", "entry changed since it was read", 409,
                                           current_revision=current.revision, retryable=True)
                new_text = current.text if text is None else text.strip()
                if not new_text or len(new_text) > 4000:
                    raise MemoryStoreError("invalid_text", "text must be 1..4000 chars")
                entry = MemoryEntry(
                    **{**current.to_dict(), "text": new_text, "revision": current.revision + 1, "updated": time.time(),
                       "pinned": current.pinned if pinned is None else bool(pinned)},
                )
                entry.summary = _summary(entry.text)
                updated.append(entry)
            index = self._validated_index()
            for entry in updated:
                write_text(self.entries_dir / entry.filename,
                           _frontmatter(entry) + "\n" + entry.text + "\n", preserve_mode=True)
            state = self._state()
            self._bump(state)
            self._rebuild_block(index)
            return updated

    def delete(self, entry_id: str, *, expected_revision: int | None = None) -> bool:
        with _lock(self.key):
            current = self.get(entry_id)
            if current is None:
                raise MemoryStoreError("entry_not_found", "entry not found", 404)
            if expected_revision is not None and expected_revision != current.revision:
                raise MemoryStoreError("revision_conflict", "entry changed since it was read", 409,
                                       current_revision=current.revision, retryable=True)
            state = self._state()
            index = self._validated_index()
            state["tombstones"] = sorted(set(state.get("tombstones") or []) | {entry_id})
            state["deleted_at"] = {**(state.get("deleted_at") or {}), entry_id: time.time()}
            self._bump(state)
            self._rebuild_block(index)
        return True

    def import_legacy(self, entry_id: str, actor: str = "user") -> MemoryEntry:
        """Wrap a frontmatter-less file into the managed format (explicit user action)."""
        with _lock(self.key):
            for entry in self.entries():
                if entry.id == entry_id and entry.legacy:
                    path = self.entries_dir / entry.filename  # type: ignore[union-attr]
                    index = self._validated_index()
                    entry.legacy = False
                    entry.actor = actor
                    write_text(path, _frontmatter(entry) + "\n" + entry.text + "\n", replace=True)
                    state = self._state()
                    self._bump(state)
                    self._rebuild_block(index)
                    return entry
        raise MemoryStoreError("entry_not_found", "legacy entry not found", 404)

    # -- index projection --------------------------------------------------
    def read_index(self) -> str:
        if self.index_path.is_symlink():
            return ""
        try:
            return self.index_path.read_bytes().decode("utf-8")
        except OSError:
            return ""

    def user_index(self) -> str:
        """Index text without the managed entries block (the user's own words)."""
        text = self.read_index()
        if _BLOCK_START not in text or _BLOCK_END not in text:
            return text
        head, _, rest = text.partition(_BLOCK_START)
        _, _, tail = rest.partition(_BLOCK_END)
        return (head.rstrip() + "\n" + tail.lstrip("\n")).strip()

    def _render_block(self) -> str:
        rows = []
        for entry in self.entries():
            label = "📌 " if entry.pinned else ""
            src = f" (from {entry.source_session})" if entry.source_session else ""
            legacy = " (legacy, read-only)" if entry.legacy else ""
            row = f"- {label}[{entry.id}]{legacy}{src} {entry.summary}"
            rows.append(row.replace("<!--", "&lt;!--"))
        body = "\n".join(rows)
        return f"{_BLOCK_START}\n## Entries ({len(rows)})\n{body}\n{_BLOCK_END}" if rows else ""

    def _validated_index(self) -> tuple[str, str, str]:
        # Read once under the store lock, before publishing any entry or state.
        return _split_index(read_document(self.index_path))

    def _rebuild_block(self, index: tuple[str, str, str]) -> None:
        if not self.agent_id:
            return
        head, generated, tail = index
        block = self._render_block()
        if generated:
            new = head + block + tail
        else:
            new = head + (("\n\n" if head else "") + block + "\n" if block else "")
        if new != head + generated + tail:
            self.index_path.parent.mkdir(parents=True, exist_ok=True)
            write_text(self.index_path, new, preserve_mode=True)

    def rebuild_index(self) -> None:
        with _lock(self.key):
            self._rebuild_block(self._validated_index())

    def share_to_global(self, entry_id: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        """Explicit, one-way copy of a private entry into the public global MEMORY.md."""
        entry = self.get(entry_id)
        if entry is None:
            raise MemoryStoreError("entry_not_found", "entry not found", 404)
        if expected_revision is not None and expected_revision != entry.revision:
            raise MemoryStoreError("revision_conflict", "entry changed since it was read", 409,
                                   current_revision=entry.revision, retryable=True)
        from .documents import replace_global

        marker = f"<!-- shared from agent:{self.agent_id} entry:{entry.id} rev:{entry.revision} -->"
        with _lock(SCOPE_GLOBAL):
            current = read_document(global_store().index_path)
            duplicate = marker in current
            if not duplicate:
                replace_global(current.rstrip() + f"\n\n{marker}\n{entry.text}\n")
            result = {"ok": True, "shared": True, "duplicate": duplicate, "revision": entry.revision}
            if not duplicate:
                result["_shared_text"] = entry.text
            return result


def agent_store(agent_id: str) -> MemoryStore:
    return MemoryStore(SCOPE_AGENT, agent_id)


def global_store() -> MemoryStore:
    return MemoryStore(SCOPE_GLOBAL)


@dataclass
class Selection:
    """Actual injection manifest: what rode the prompt and why the rest did not."""

    index_text: str
    entries: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    chars: int
    truncated: bool
    budget: int

    def manifest(self) -> dict[str, Any]:
        return {
            "entries": self.entries,
            "skipped": self.skipped,
            "chars": self.chars,
            "truncated": self.truncated,
            "budget": self.budget,
        }


def select_entries(store: MemoryStore, budget: int, *, exclude: set[str] | None = None) -> tuple[list[MemoryEntry], list[dict[str, Any]], bool]:
    """Pick entries by pinned → updated, stop at budget. Returns (chosen, skipped, truncated).

    ``exclude`` = ``{entry_id: reason}`` for entries that must not take effect (archived /
    superseded, decided by the caller from a bulk-loaded state table). They are dropped
    **before** the budget is consumed and reported as skipped with that reason."""
    chosen: list[MemoryEntry] = []
    skipped: list[dict[str, Any]] = []
    used = 0
    truncated = False
    for entry in store.entries():
        if exclude and entry.id in exclude:
            skipped.append({"entry_id": entry.id, "reason": exclude[entry.id]})
            continue
        size = len(entry.text) + len(entry.summary) + 24
        if entry.legacy:
            skipped.append({"entry_id": entry.id, "reason": "legacy_unparsed"})
            continue
        if budget > 0 and used + size > budget:
            truncated = True
            skipped.append({"entry_id": entry.id, "reason": "budget"})
            continue
        used += size
        chosen.append(entry)
    return chosen, skipped, truncated
