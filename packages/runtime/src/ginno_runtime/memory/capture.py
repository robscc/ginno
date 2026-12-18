"""Turn capture routing by MemoryScope (技术方案 §6「默认写入」列).

|执行环境|capture 去向|
|---|---|
|原生个人|绑定智能体的私有池 ``agents/<id>/.memory/pool``|
|团队实例|该实例的候选文件 ``teams/<tid>/members/<iid>/memory-candidates.jsonl``（不进任何私有池/全局池）|
|hindsight / off / 身份不明|不采集|

工具 ``memory_save`` 同样走这里：个人 → 私有池；团队实例 → 候选文件。
"""

from __future__ import annotations

import json
import time
from typing import Any

from .. import paths
from .pool import append_to_pool, sanitize_for_memory
from .scope import MemoryScope


def candidate_path(scope: MemoryScope):
    return paths.team_member_notes_dir(scope.team_id, scope.instance_id) / "memory-candidates.jsonl"


def append_team_candidate(scope: MemoryScope, session_id: str, text: str, *, cited: bool = False,
                          tags: list[str] | None = None, turn_id: str | None = None) -> bool:
    sanitized = sanitize_for_memory(text)
    if not sanitized:
        return False
    entry: dict[str, Any] = {
        "session_id": session_id, "agent_id": scope.agent_id, "instance_id": scope.instance_id,
        "team_id": scope.team_id, "timestamp": time.time(), "content": sanitized, "cited": cited,
        "scope": "team",
    }
    if tags:
        entry["tags"] = tags
    if turn_id:
        entry["turn_id"] = turn_id
    path = candidate_path(scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:  # append-only candidate log
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return True


def capture_turn(scope: MemoryScope, session_id: str, text: str, *, cited: bool = False,
                 tags: list[str] | None = None, turn_id: str | None = None) -> bool:
    """Route one sanitized turn into the scope's write target. Returns False when nothing was written."""
    if not scope.capture or not text.strip():
        return False
    if scope.is_team:
        return append_team_candidate(scope, session_id, text, cited=cited, tags=tags, turn_id=turn_id)
    return append_to_pool(session_id, scope.agent_id, text, cited=cited, tags=tags, target="agent")


def maybe_auto_distill_private(scope: MemoryScope, cfg, *, threshold: int | None = None) -> bool:
    """Private-pool counterpart of ``effects._maybe_auto_distill``.

    When the bound agent's private pool reaches ``pool_flush_threshold`` and no
    private draft is pending, project it into a PENDING review draft. Never LLM,
    never auto-applied: a private draft only becomes memory through
    ``accept_agent_draft`` (or the panel's 接受). Team candidates have no
    automatic distillation at all. Returns True when a draft was created.
    """
    if not scope.identity_ok or scope.is_team or not scope.capture:
        return False
    from .agent_drafts import MIN_DRAFT_SAMPLES, build_agent_draft, list_agent_drafts
    from .pool import read_pool

    limit = max(int(threshold or getattr(cfg, "pool_flush_threshold", 0) or 30), MIN_DRAFT_SAMPLES)
    if len(read_pool(scope.agent_id)) < limit:
        return False
    if list_agent_drafts(scope.agent_id, status="pending"):
        return False
    return bool(build_agent_draft(scope.agent_id).get("draft"))
