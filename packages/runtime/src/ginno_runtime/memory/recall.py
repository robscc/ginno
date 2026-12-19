"""Search blocks in the approved memory files with the Wiki ranker."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .. import paths
from ..knowledge.config import load_knowledge_config
from ..knowledge.retriever import WikiRetriever
from ..knowledge.semantic import score_in_memory
from ..knowledge.types import WikiEntry
from .pool import sanitize_for_memory

_BOUNDARY = re.compile(r"^(?:#{1,6}[ \t]+|[-*+][ \t]+|\d+[.)][ \t]+)")
_HEADING = re.compile(r"^#{1,6}[ \t]+(.+)")


@dataclass
class MemoryBlock:
    entry: WikiEntry
    start: int
    end: int


def memory_blocks(text: str, scope: str, path: Path) -> list[MemoryBlock]:
    """Map prose paragraphs and list items to their exact spans on disk."""
    blocks = []
    heading = ""
    lines = text.splitlines(keepends=True)
    version = sha256(text.encode()).hexdigest()
    start = 0
    fence = ""
    for i, line in enumerate([*lines, ""]):
        marker = re.match(r"^[ \t]*(`{3,}|~{3,})", line)
        if fence and i < len(lines):
            if marker and marker[1].startswith(fence):
                fence = ""
            continue
        if not line.strip() or _BOUNDARY.match(line) or marker:
            content = "".join(lines[start:i]).strip()
            summary = sanitize_for_memory(content) if content else ""
            if summary:
                key = f"{scope}:{sha256(f'{path}:{version}:{start}:{i}'.encode()).hexdigest()}"
                entry = WikiEntry(path=str(path), relative_path=key, title=heading, summary=summary)
                blocks.append(MemoryBlock(entry, start, i))
            title = _HEADING.match(line)
            if title:
                heading = sanitize_for_memory(title[1])
            start = i if line.strip() and not title else i + 1
        if marker:
            fence = marker[1]
    return blocks


def read_memory_file(path: Path) -> str:
    try:
        # Keep the original line endings for exact replacement on approval.
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return ""


def _drop_ineffective(blocks: list[MemoryBlock], agent_id: str | None) -> list[MemoryBlock]:
    """Remove private index rows of entries whose P1 state is not ``effective`` (archived / superseded)."""
    if not isinstance(agent_id, str) or not agent_id:
        return blocks
    from .inject import ineffective_states
    from .store import agent_store

    dead = ineffective_states(agent_store(agent_id))
    if not dead:
        return blocks
    tags = tuple(f"[{eid}]" for eid in dead)
    return [b for b in blocks if not any(tag in b.entry.summary for tag in tags)]


def recall_memory(
    query: str, agent_id: str | None, limit: int, *, include_global: bool = True, include_private: bool = True,
) -> list[dict]:
    """Search approved memory blocks. Both scopes are opt-in flags so callers
    pass the MemoryScope decision — never "agent_id given ⇒ read private"."""
    cfg = load_knowledge_config()
    blocks = []
    if include_private and isinstance(agent_id, str) and not re.fullmatch(r"[\w-]+", agent_id):
        include_private = False  # 非法 id 既不读文件也不抛错
    if include_global:
        global_path = paths.memory_index_path()
        blocks += memory_blocks(read_memory_file(global_path), "global", global_path)
    if include_private and isinstance(agent_id, str) and re.fullmatch(r"[\w-]+", agent_id):
        private = paths.agent_memory_index_path(agent_id)
        blocks += memory_blocks(read_memory_file(private), "private", private)
    # 只让有效条目生效：私有索引的受管块里每条目一行 ``- [id] summary``，archived / superseded 的条目
    # 行不参与检索（状态一次批量加载；全局块与本无关）。
    blocks = _drop_ineffective(blocks, agent_id if include_private else None)
    entries = [block.entry for block in blocks]
    semantic = score_in_memory(cfg, entries, query) if entries else None
    hits = WikiRetriever(entries).retrieve(
        query, top_k=limit, min_score=0.14, semantic=semantic, semantic_weight=cfg.semantic_weight,
    )
    return [
        {
            "memory_id": hit.entry.relative_path,
            "scope": hit.entry.relative_path.split(":", 1)[0],
            "heading": hit.entry.title,
            "text": hit.entry.summary[:700],
            "score": round(hit.score, 4),
        }
        for hit in hits
    ]


def recall_granted(scope, query: str, limit: int, *, include_global: bool = True) -> list[dict]:
    """Team-session recall: global blocks plus ONLY the private entries this
    team session was explicitly granted (never the agent's whole index)."""
    from .inject import granted_entries

    cfg = load_knowledge_config()
    blocks = []
    if include_global:
        global_path = paths.memory_index_path()
        blocks += memory_blocks(read_memory_file(global_path), "global", global_path)
    entries = [
        WikiEntry(path="", relative_path=f"private:{e.id}", title=e.summary, summary=e.text[:700])
        for e in granted_entries(scope)
    ]
    semantic = score_in_memory(cfg, entries, query) if entries else None
    hits = WikiRetriever(entries).retrieve(
        query, top_k=limit, min_score=0.14, semantic=semantic, semantic_weight=cfg.semantic_weight,
    )
    return [
        {"memory_id": hit.entry.relative_path, "scope": "private", "heading": hit.entry.title,
         "text": hit.entry.summary, "score": round(hit.score, 4)}
        for hit in hits
    ]
