"""Session create request models + pure create-path helpers.

Split out of ``api/sessions/crud.py``: the request/result models, the
create-key idempotency intent + digest, and the provider/model, thinking-effort
and agent-binding resolution used by ``_create_session_locked``. Every name is
re-exported from :mod:`api.sessions.crud`, so existing imports keep working.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ... import paths
from ... import providers as prov_mod
from ... import session_env
from ...mcp import session as session_mcp
from ...memory.hindsight import MemoryMode
from ...model_tags import resolve_model_effort
from ...reasoning_mode import ReasoningMode
from ...service_tier import ServiceTier
from ...session_meta import _session_meta_list
from ..config import _agent_lookup
from ._base import _first_agent_id

class CreateSessionRequest(BaseModel):
    memory_mode: MemoryMode | None = None
    project_slug: str
    workspace: str
    agent_id: str | None = None
    title: str | None = None
    icon: str | None = None
    # Session kind (docs/floating-window-design.md §1.1): "quick" marks sessions
    # created by the floating quick-chat window; None/absent = regular session.
    type: str | None = None
    # 创建幂等键（agent 方案 v1.3 P02-02）：客户端为首条消息的建会话请求生成，
    # 同键重试返回同一会话（不再建第二个）。只接受 [A-Za-z0-9_-]，≤128。
    create_key: str | None = None
    # 渠道来源标记（wecom-connector-design.md / dingtalk-connector-design.md）：
    # 由 channels.ensure_channel_session 写入，值如 "wecom"/"dingtalk"。与
    # type="channel" 成对出现——前端据此渲染只读视图（对话在 IM 侧进行）。
    channel: str | None = None
    provider: str | None = None
    model: str | None = None
    # 远端会话（remote-session-design.md R1/B）：挂 A2A peer slug 后，本会话
    # 每轮都在该远端节点执行，本地不跑图。空/缺省=本地。与 agent_id 同层落盘。
    remote_peer: str | None = None
    # Context folder mounts (context-folders-design.md): library ids; the
    # session starts with these attached. Unknown ids are dropped silently.
    context_folders: list[str] = []
    primary_folder: str | None = None
    # Session-scoped skill dirs (skill-paths design): SKILL.md roots beyond
    # the three fixed discovery tiers. Validated at creation (absolute dir);
    # Invalid entries fail with HTTP 422; no implicit filesystem grants.
    skill_paths: list[str] = []
    mcp_servers: session_mcp.ServerList = Field(default_factory=list, description="Session-owned MCP servers, subject to local trust policy.")
    mcp_trust_dir: str | None = Field(
        default=None,
        description="Allowlisted absolute trust directory for this session. Requires non-empty mcp_servers.",
    )
    env_passthrough: session_env.SessionEnv = Field(
        default_factory=dict, repr=False,
        description="Allowlisted Multica task environment for this session's bash subprocesses.",
    )
    # Bound workflow for workflow-dev refine sessions (docs/workflow-dsl-design.md
    # §8.3). Injected into every turn's [turn context] as the current DSL.
    workflow_id: str | None = None
    # Subagent parentage (subagent-design.md §4). Set by the runtime scheduler
    # (subagent_scheduler.create_subagent), never by ordinary clients: the child
    # inherits the parent's slug-context and its depth caps the toolset.
    parent_session_id: str | None = None
    subagent: dict | None = None
    # Subagent type-registry tightening (P3 contract 1): fnmatch patterns the
    # matched type imposes ON TOP of the parent persona's tools_allow (the
    # persona filter keeps running at request time; this one filters the bound
    # toolset at graph-build time). Set only by the scheduler's spawn path.
    restrict_tools: list[str] = []
    # legacy aliases
    model_provider: str | None = None
    model_name: str | None = None
    # 思考档位(thinking-effort-design §2):"off"/"low"/"medium"/"high";
    # None/"auto" = 跟随 provider 配置(现状行为)。解析链:req > agent 默认
    # > auto(见 _resolve_thinking_effort)。
    thinking_effort: str | None = None
    reasoning_mode: ReasoningMode = "standard"
    service_tier: ServiceTier | None = None


def _validate_skill_paths(paths: list[str], context: dict | None = None) -> list[str]:
    from ...skills.loader import session_access_roots, validate_skill_paths

    try:
        return validate_skill_paths(paths, session_access_roots(context or {}))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _resolve_provider_model(req: CreateSessionRequest) -> tuple[str, str, str | None]:
    agent = _agent_lookup(req.agent_id)
    # P04-05 / P02-03：显式指定的目标已归档 → 拒绝创建并保留草稿，不静默换成
    # 默认人。未指明身份时 _first_agent_id 已排除归档角色。
    if req.agent_id and agent is not None and getattr(agent, "archived_at", None):
        raise HTTPException(
            status_code=409,
            detail={"ok": False, "code": "AGENT_ARCHIVED", "error": "agent is archived",
                    "agent_id": agent.id},
        )
    providers = prov_mod.load_providers()

    def _enabled(pid: str | None) -> bool:
        return bool(pid) and bool((providers.get(pid) or {}).get("enabled"))

    # Prefer an *enabled* provider, in this order:
    #   1. explicit request (newSession opts / pin app)
    #   2. the agent's DELIBERATE provider choice — i.e. one that DIFFERS from
    #      the global default (设置 → 通用 → 默认模型提供商). Seed agents carry
    #      provider="custom", which equals the seeded default; letting that
    #      placeholder outrank the user's global choice made the General
    #      Settings selector dead (2026-10-02 fix). An agent binding that
    #      matches the default is the same outcome either way.
    #   3. the enabled global default ("enable a provider and use it" without
    #      editing every agent still works).
    default_pid = prov_mod.get_default_provider()
    from ...agents.registry import provider_is_deliberate

    candidates = [
        req.provider,
        req.model_provider,
        (agent.provider if provider_is_deliberate(agent) else None),
        default_pid,
    ]
    provider = next((c for c in candidates if _enabled(c)), None) or prov_mod.get_default_provider()
    model = (
        req.model
        or req.model_name
        or (agent.model if agent and agent.model else None)
        or prov_mod.model_for_provider(providers, provider)
    )
    return provider, model, (agent.id if agent else req.agent_id)


def _resolve_thinking_effort(
    req: CreateSessionRequest, model: str | None = None, *, cfg: dict | None = None,
    strict: bool = True,
) -> str:
    """创建时档位解析链(§9 P1):显式请求 > agent 默认 > auto。"""
    if req.thinking_effort is not None:
        return resolve_model_effort(cfg, model, req.thinking_effort, strict=strict) or "auto"
    agent = _agent_lookup(req.agent_id)
    return resolve_model_effort(cfg, model, agent.thinking_effort if agent else None) or "auto"


def _bind_create_agent(req: "CreateSessionRequest", agent_id: str | None) -> str | None:
    """个人会话创建时的身份落定（agent 技术方案 §2/§3，P02）。

    个人入口（本地、无父会话、非团队/子代理/定时等特殊类型）：

    - 显式指定的目标必须存在，否则 422 ``AGENT_UNAVAILABLE``——绝不静默换成
      别人（旧实现 ``_agent_lookup`` 查不到就当没传，落到默认人）。
    - 未指定时读设置 ``default_agent_id``，缺失再回退列表首位；创建即落盘，
      之后不可变（见 ``agents.identity.guard_session_agent`` 与 PATCH 锁）。

    子代理 / 团队成员 / 远端 / 工作流运行等特殊会话沿用各自的身份来源。
    """
    from ...agents.identity import default_agent_id

    personal_entry = (
        not req.parent_session_id
        and not req.remote_peer
        and not req.channel
        and req.type in (None, "main", "quick", "channel", "delegation")
    )
    if not personal_entry:
        return agent_id
    if req.agent_id:
        if _agent_lookup(req.agent_id) is None:
            raise HTTPException(
                status_code=422,
                detail={"ok": False, "code": "AGENT_UNAVAILABLE",
                        "error": f"agent '{req.agent_id}' is unavailable; pick another agent"},
            )
        return req.agent_id
    return default_agent_id() or _first_agent_id()


# ---- sessions CRUD ----

_CREATE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _find_by_create_key(create_key: str) -> tuple[dict, str] | None:
    """按创建幂等键找已落盘的会话（P02-02）；没有返回 None。"""
    for slug_dir in paths.home().glob("projects/*/sessions/_index.json"):
        slug = slug_dir.parent.parent.name
        for m in _session_meta_list(slug):
            if m.get("create_key") == create_key:
                return m, slug
    return None


def _create_intent(req: CreateSessionRequest, agent_id: str | None) -> dict:
    """规范化后的**创建意图**（P02-02 幂等键的「同一创建」判定依据）。

    只收决定「这是哪一次创建」的有效载荷：项目、落定的角色、远端节点、
    标题、挂载目录、模型与档位等。不收任何对话正文；env / MCP headers 等
    敏感值不进摘要（MCP 只取服务器名）。列表排序、空白归一，保证「同一意图
    的等价写法」重放成立。
    """
    folders = sorted({f.strip() for f in (req.context_folders or []) if f and f.strip()})
    return {
        "v": 1,
        "project_slug": req.project_slug,
        "agent_id": agent_id or None,
        "remote_peer": (req.remote_peer or "").strip() or None,
        "title": (req.title or "").strip() or None,
        "context_folders": folders,
        "primary_folder": req.primary_folder if req.primary_folder in folders else None,
        "provider": req.provider or req.model_provider or None,
        "model": req.model or req.model_name or None,
        "memory_mode": req.memory_mode,
        "type": req.type or None,
        "workflow_id": req.workflow_id or None,
        "thinking_effort": req.thinking_effort or None,
        "reasoning_mode": req.reasoning_mode,
        "service_tier": req.service_tier,
        "skill_paths": sorted(req.skill_paths),
        "mcp_servers": sorted(s.name for s in req.mcp_servers),
    }


def _create_digest(req: CreateSessionRequest, agent_id: str | None) -> str:
    """创建意图摘要（sha256）：落盘只存这一串，不存载荷本身。"""
    canon = json.dumps(_create_intent(req, agent_id), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


# 同一创建键的串行锁：「查键 → 建会话 → 落盘」是一段临界区。单事件循环里创建
# 路径基本同步，但 MCP scope 启动等 await 点会让两个同键请求交错——都查不到
# 键、都建一个。按键加锁后同键并发只创建一次，其余等第一个落盘后重放。
_CREATE_KEY_LOCKS: dict[str, asyncio.Lock] = {}


def _create_key_lock(create_key: str) -> asyncio.Lock:
    if len(_CREATE_KEY_LOCKS) > 256:
        # 回收已无人持有的锁（等价键的创建是低频事件，表不该只增不减）。
        for k, lk in list(_CREATE_KEY_LOCKS.items()):
            if not lk.locked() and not getattr(lk, "_waiters", None):
                _CREATE_KEY_LOCKS.pop(k, None)
    return _CREATE_KEY_LOCKS.setdefault(create_key, asyncio.Lock())


class CreateSessionResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool
    id: str | None = None
    reasoning_mode: ReasoningMode = "standard"
    mcp: session_mcp.SessionMCPStatus | None = None
    env_passthrough_keys: list[str] | None = None


class VerifySessionEnvRequest(BaseModel):
    env_passthrough: session_env.SessionEnv = Field(repr=False)


class VerifySessionEnvResult(BaseModel):
    ok: Literal[True]
    updated: list[str] = Field(description="Names of added, modified, or removed variables, sorted by name.")


def _validate_env_keys(values: dict[str, str], *, error_code: str = "env_key_not_allowed") -> None:
    denied = sorted(values.keys() - session_env.ALLOWED_KEYS)
    if denied:
        raise HTTPException(422, detail={
            "ok": False,
            "code": error_code,
            "error": "Session environment variable is not allowlisted.",
            "issues": [{"field": name, "code": "env_key_not_allowed"} for name in denied],
        })
