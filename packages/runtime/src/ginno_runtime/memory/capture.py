"""Turn capture routing by MemoryScope (技术方案 §6「默认写入」列).

|执行环境|capture 去向|
|---|---|
|原生个人|绑定智能体的私有池 ``agents/<id>/.memory/pool``（capture=review 时不被动采集回合）|
|团队实例 / 子树|该实例的候选文件 ``teams/<tid>/members/<iid>/memory-candidates.jsonl``（不进任何私有池/全局池）|
|团队主会话 / 话题|``teams/<tid>/memory-candidates.jsonl``（接受后才进 TEAM.md，需确认）|
|hindsight / off / 身份不明|不采集|

被动采集（回合结束）一律走这里且默认先审。工具 ``memory_save`` 的去向看
``scope.direct_save``：个人 ``write_target=agent`` → 直接进本人私有记忆；
否则同样走这里成为候选（个人 → 私有池；团队实例 → 候选文件）。
"""

from __future__ import annotations

from typing import Any

from .pool import append_to_pool
from .scope import MemoryScope


def candidate_path(scope: MemoryScope):
    """Candidate file for this team scope (main / topic → team root, instance → beside its notes)."""
    from .team_candidates import candidate_path as _path

    return _path(scope.team_id, scope.instance_id)


def append_team_candidate(scope: MemoryScope, session_id: str, text: str, *, cited: bool = False,
                          tags: list[str] | None = None, turn_id: str | None = None) -> bool:
    """Append a sanitized *candidate* (deduped by turn + content). Never writes
    a memory pool, notes or TEAM.md — only the user's review does that."""
    from .team_candidates import append_candidate

    return append_candidate(
        scope.team_id, scope.instance_id, session_id=session_id, agent_id=scope.agent_id, content=text,
        cited=cited, tags=tags, turn_id=turn_id, team_role=scope.team_role,
    ) is not None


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
