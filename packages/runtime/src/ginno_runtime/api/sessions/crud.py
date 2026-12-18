"""sessions CRUD：建会话 / 列表 / 分页 / 搜索 / 单获取。

create_session 是会话的事实出生点（meta 落盘 + 内存注册 + graph 装配）；
list/page/search 共用 meta 索引 + unread/tags 装饰。路径注册顺序在本模块
内保持原文件相对顺序——/api/sessions/page、/api/sessions/search 必须先于
/api/sessions/{session_id} 注册，否则会被参数路由遮蔽。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from contextlib import AsyncExitStack
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ... import context_folders as cf
from ...exec_access import MOUNT_ID, MOUNT_KEY, mount_dirs
from ... import paths
from ... import providers as prov_mod
from ... import server_shared as shared
from ... import session_env
from ...agents.memory import ensure_agent_memory
from ...checkpointer import FileCheckpointer
from ...classifier.middlewares import build_middlewares
from ...code_mode import contract as code_mode_contract
from ...graph import build_all_tools, build_graph
from ...lang import t
from ...mcp import session as session_mcp
from ...model_tags import resolve_model_effort
from ...memory.hindsight import MemoryMode
from ...reasoning_mode import ReasoningMode, check_persistent
from ...service_tier import ServiceTier, local_chat, model_service_tiers
from ...server_shared import _SESSIONS, _log
from ...session_meta import (
    _find_meta,
    _resolve_session_meta,
    _session_meta_list,
    _session_meta_patch,
    _session_meta_upsert,
    _tags_fields,
    public_session_meta,
    replace_session_env,
    subagent_depth_of,
)
from ...session_unread import is_unread as _session_is_unread
from ...subagent_scheduler import SUBAGENT_MAX_DEPTH
from ..config import _agent_lookup
from ._base import (
    _build_model_with_fallback,
    _first_agent_id,
    _agent_icon,
    _default_title,
    router,
)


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


@router.post(
    "/api/sessions", response_model=CreateSessionResult, response_model_exclude_unset=True,
    responses={
        **session_mcp.ERROR_RESPONSES,
        422: {"model": session_mcp.MCPErrorBody, "description": "Invalid session configuration."},
    },
    openapi_extra={
        "x-ginno-session-mcp": 1,
        "x-ginno-session-mcp-trust-dir": 1,
        "x-ginno-session-mcp-request-headers": 1,
        "x-ginno-session-env-passthrough": 2,
        "x-ginno-multica-turn-env": 1,
    },
)
async def create_session(req: CreateSessionRequest) -> dict:
    return await _create_session(req)


async def _create_session(
    req: CreateSessionRequest, *, exec_mount: dict | None = None, exec_session_id: str | None = None,
    inherit_thinking_effort: bool = False,
) -> dict:
    if req.create_key and exec_session_id is None:
        async with _create_key_lock(req.create_key):
            return await _create_session_locked(
                req, exec_mount=exec_mount, inherit_thinking_effort=inherit_thinking_effort,
            )
    return await _create_session_locked(
        req, exec_mount=exec_mount, exec_session_id=exec_session_id, inherit_thinking_effort=inherit_thinking_effort,
    )


async def _create_session_locked(
    req: CreateSessionRequest, *, exec_mount: dict | None = None, exec_session_id: str | None = None,
    inherit_thinking_effort: bool = False,
) -> dict:
    _validate_env_keys(req.env_passthrough)
    if req.create_key is not None and not _CREATE_KEY_RE.match(req.create_key):
        raise HTTPException(422, detail={"ok": False, "code": "invalid_create_key",
                                         "error": "create_key must match [A-Za-z0-9_-]{1,128}"})
    refs = session_mcp.validate_servers(req.mcp_servers)
    trust_dir = (
        session_mcp.validate_trust_dir(req.mcp_trust_dir, refs)
        if req.mcp_trust_dir is not None else None
    )
    if refs and (req.remote_peer or req.channel or req.type in {"channel", "delegation"}):
        raise session_mcp.SessionMCPError(422, "local_executable_session_required")
    provider, model_name, agent_id = _resolve_provider_model(req)
    agent_id = _bind_create_agent(req, agent_id)
    # 创建幂等（P02-02）：同键且**同一创建意图** → 返回已建的那个会话（同一
    # sid），不重建、不触发 SessionStart；同键换了意图（角色、远端、标题、
    # 挂载、模型…任一不同）→ 409，绝不把另一份草稿接到旧会话上。意图按
    # 规范化摘要比对（_create_intent），摘要随会话落盘，重启后原载荷仍可重放。
    create_digest = _create_digest(req, agent_id) if (req.create_key and exec_session_id is None) else None
    if req.create_key and exec_session_id is None:
        replay = _find_by_create_key(req.create_key)
        if replay is not None:
            rmeta = replay[0]
            stored = rmeta.get("create_digest")
            same_intent = (
                stored == create_digest if stored
                # 摘要引入前落盘的会话：退回只比角色与远端的旧口径
                else (
                    (rmeta.get("agent_id") or None) == (agent_id or None)
                    and (rmeta.get("remote_peer") or None) == ((req.remote_peer or "").strip() or None)
                )
            )
            if not same_intent:
                raise HTTPException(409, detail={"ok": False, "code": "create_key_conflict",
                                                 "error": "create_key was already used for a different session request"})
            _log.info("session_create_reused session=%s create_key=%s", rmeta.get("id"), req.create_key)
            return _with_remote_peer_name({**public_session_meta(rmeta), "ok": True, "reused": True})
    # 思考档位(设计 §2):解析链显式 > agent 默认;落盘值恒 "auto"|档位,
    # build 时 "auto" 归 None(跟随 provider 配置)。
    cfg = prov_mod.load_providers().get(provider)
    if req.service_tier is not None and (
        not local_chat(req.model_dump(include={"type", "channel", "remote_peer"}))
        or req.parent_session_id or exec_mount is not None
        or (req.provider or req.model_provider or provider) != provider
        or req.service_tier not in model_service_tiers(cfg, model_name)
    ):
        raise HTTPException(422, detail={"ok": False, "code": "service_tier_not_supported"})
    if req.reasoning_mode == "persistent":
        check_persistent(cfg, model_name, req.thinking_effort, eligible=(
            local_chat(req.model_dump(include={"type", "channel", "remote_peer"}))
            and not req.parent_session_id and exec_mount is None
            and (req.provider or req.model_provider or provider) == provider
        ))
        req = req.model_copy(update={"thinking_effort": "auto"})
    tier = req.service_tier or "follow"
    try:
        effort_stored = _resolve_thinking_effort(req, model_name, cfg=cfg, strict=not inherit_thinking_effort)
    except ValueError as e:
        return {"error": str(e), "ok": False}
    effort = None if effort_stored == "auto" else effort_stored
    session_id = exec_session_id or uuid.uuid4().hex
    try:
        model = _build_model_with_fallback(
            provider, model_name, session_id, thinking_effort=effort
        )
    except ValueError as e:
        return {"error": str(e), "ok": False}

    # Session Tool Policy（2026-11-12 P0）：显式传入优先；subagent/worker
    # 继承父会话（子不宽于父）；普通会话缺省 all（现状零变化）。
    from ...skills.policy import parent_skill_cap
    from ...tool_policy import filter_mcp_tools, inherit

    parent_meta = None
    if req.parent_session_id:
        parent_meta, _ = _find_meta(req.parent_session_id) or ({}, None)
        if parent_meta and req.parent_session_id in shared._SESSIONS:
            # 活跃父会话以内存条目为准（撤销/挂载即时更新，与 meta 同步）。
            live_parent = shared._SESSIONS[req.parent_session_id]
            parent_meta = {**parent_meta, "context_folders": list(live_parent.get("context_folders") or [])}
            if "revoked_context_folders" in live_parent:
                parent_meta = {**parent_meta, "revoked_context_folders": list(live_parent["revoked_context_folders"])}
    _tp_src: dict = {"tool_policy": req.tool_policy} if getattr(req, "tool_policy", None) else {}
    memory_mode = req.memory_mode or (parent_meta or {}).get("memory_mode") or "native"
    if parent_meta is not None and not _tp_src:
        _tp_src = inherit(parent_meta)
    code_mode_enabled = code_mode_contract.native_session_enabled(
        req.type, remote_peer=req.remote_peer, channel=req.channel, restricted_exec=exec_mount is not None,
    )
    # Subagent depth (subagent-design.md §4.2): one above the parent's; the
    # depth caps the toolset STRUCTURALLY (a depth-2 child never gets
    # spawn_subagent) and is rejected outright beyond it.
    #
    # AgentTeam 例外（agent-team-design.md §3.2）：``type="team-member"`` 的会话
    # 也带 parent_session_id（指向主会话，复用级联删除 + 侧栏树），但它**不是**
    # subagent——成员是常驻实体，不吃 subagent 的 depth 上限、不被塞 subagent
    # 载荷、工具集不因 depth 收紧。所以这里显式跳过 subagent 处理。
    is_team_member = req.type == "team-member"
    sub_depth: int | None = None
    # 子任务技能上限（agent-product-review v1.3 §8.3 / P14-05）：派发时按父会话
    # 解析可选技能集合并固化到子会话 meta["skill_cap"]——父之后放宽不扩大子，
    # 子只能继续收紧。[] 是「上限为零个」，与「未设上限」（键缺席）严格区分；
    # 团队成员不是子任务，不设上限。
    skill_cap: list[str] | None = None
    if req.parent_session_id and not is_team_member:
        skill_cap = parent_skill_cap(parent_meta, parent_session_id=req.parent_session_id)
        sub_depth = subagent_depth_of(parent_meta or {}) + 1
        if sub_depth > SUBAGENT_MAX_DEPTH:
            return {
                "ok": False,
                "error": (
                    t(
                        f"subagent nesting depth limit reached ({SUBAGENT_MAX_DEPTH + 1} levels)",
                        f"subagent 嵌套深度已达上限（{SUBAGENT_MAX_DEPTH + 1} 层）",
                    )
                ),
            }
    # Every session gets its own files directory, created now and PRESERVED on
    # delete. It supersedes the client-supplied `workspace` (a shared, non-
    # session-scoped path) as the authoritative home for this session's files.
    session_dir = paths.session_files_dir(req.project_slug, session_id)
    workspace = str(session_dir)
    # Context folder mounts: filter to known library ids; a primary must be
    # one of the mounts (context-folders-design.md §4.1).
    folder_ids = [fid for fid in (req.context_folders or []) if cf.get_folder(fid)]
    primary_id = req.primary_folder if req.primary_folder in folder_ids else None
    if exec_mount is not None:
        folder_ids, primary_id = [], MOUNT_ID
        context_dirs, primary_path = mount_dirs(exec_mount)
    else:
        context_dirs, primary_path = cf.resolve_session_dirs(folder_ids, primary_id)
    # skill-paths design: validate BEFORE build_all_tools so use_skill binds
    # the same dirs the WS layer will re-serve from meta["skill_dirs"].
    skill_dirs = _validate_skill_paths(
        req.skill_paths, {"workspace": workspace, "context_dirs": context_dirs}
    )
    async with AsyncExitStack() as stack:
        scope = session_mcp.SessionMCP(refs, trust_dir=trust_dir)
        if refs:
            stack.push_async_callback(scope.close)
            await scope.ensure()
        session_dir.mkdir(parents=True, exist_ok=True)
        mcp_tools = filter_mcp_tools(session_mcp.session_tools(session_id) + scope.tools(), _tp_src)
        for d in context_dirs:
            if d["id"] in folder_ids and not d.get("missing"):
                cf.touch_folder(d["id"])
        all_tools = build_all_tools(
            mcp_tools,
            workspace=workspace,
            project_slug=req.project_slug,
            session_id=session_id,
            context_dirs=context_dirs,
            primary_path=primary_path,
            subagent_depth=sub_depth,
            restrict_tools=req.restrict_tools,
            skill_dirs=skill_dirs,
            memory_mode=memory_mode,
            agent_id=agent_id,
        )
        router, tool_selector = build_middlewares(session_id)
        graph = build_graph(
            model=model,
            project_slug=req.project_slug,
            workspace=workspace,
            mcp_tools=mcp_tools,
            hook_dispatcher=shared._hooks,
            all_tools=all_tools,
            # 模型热切（design §3.2）：graph 每次调用解析当前模型，PATCH 原地
            # 换模型对运行中的 turn 也生效。
            model_getter=shared.make_session_model_getter(session_id, model),
            router=router,
            tool_selector=tool_selector,
            code_mode_enabled=code_mode_enabled,
        )
        ag = _agent_lookup(agent_id)
        if ag:
            ensure_agent_memory(ag.id, ag.name)
        title = req.title or _default_title(agent_id)
        title_auto = not bool(req.title)  # auto title follows the active agent
        icon = req.icon or _agent_icon(agent_id)
        meta = {
            "id": session_id,
            "title": title,
            "title_auto": title_auto,
            "icon": icon,
            "agent_id": agent_id,
            "provider": provider,
            "model": model_name,
            "thinking_effort": effort_stored,
            "reasoning_mode": req.reasoning_mode,
            "service_tier": tier,
            "code_mode_enabled": code_mode_enabled,
            "workspace": workspace,
            "context_folders": folder_ids,
            "primary_folder": primary_id,
            "workflow_id": req.workflow_id,
            # 远端会话（remote-session-design.md R1）：挂 peer slug → 每轮在远端跑
            "remote_peer": (req.remote_peer or "").strip() or None,
            "created": time.time(),
            "updated": time.time(),
        }
        # type 主动标注（2026-10-29 用户决策）：main 也是一等 worker 类型，创建
        # 即写 "main"——不再靠「缺 type = main」反推（新会话类型漏写 type 会被
        # 静默当成 main 放进 worker 派活白名单）。特殊类型（subagent/team-member/
        # channel…）仍由各自分支显式覆盖。
        meta["type"] = req.type or "main"
        meta["memory_mode"] = memory_mode
        if req.create_key and exec_session_id is None:
            meta["create_key"] = req.create_key
            meta["create_digest"] = create_digest
        if _tp_src:
            meta["tool_policy"] = _tp_src["tool_policy"]
        # skill-paths design: session-scoped skill dirs → meta["skill_dirs"]
        # (the WS turn layer reads this key to build AgentState.skill_dirs and
        # the WorldState skills index). Validation happened above build_all_tools
        # so the use_skill tool binds the same dirs.
        if skill_dirs:
            meta["skill_dirs"] = skill_dirs
        if skill_cap is not None:
            meta["skill_cap"] = skill_cap
        if req.channel:
            meta["channel"] = req.channel
        if is_team_member:
            # 团队成员：带 parent 链（指向主会话）以复用级联删除与侧栏树，但
            # **不**写 subagent 载荷、不吃 depth（§3.2）。parent 链是磁盘索引上的
            # 事实来源——_session_meta_descendants 只认 parent_session_id、不看类型。
            meta["parent_session_id"] = req.parent_session_id
        if sub_depth is not None:
            # Subagent meta (contract 1): the parent link + the subagent payload
            # are part of the session meta the list API and the frontend read.
            meta["type"] = "subagent"
            meta["parent_session_id"] = req.parent_session_id
            meta["depth"] = sub_depth
            # 目录授权来源（P07-02 × P14-07）：与父会话当前授权重合的目录记为
            # 「继承」，父级撤销时级联收紧；其余是子会话自己的授权，不受父级影响。
            meta["inherited_context_folders"] = [
                fid for fid in folder_ids
                if fid in {str(f) for f in (parent_meta or {}).get("context_folders") or []}
            ]
            # 父会话明确撤销过的目录不会随新建的子代理「复活」（P07 × P14）：撤销根
            # 随继承带下来；本次明确授予的目录除外。
            from ...tools.session_scope import REVOKED_KEY, revoked_roots_after

            meta[REVOKED_KEY] = revoked_roots_after(
                [], [], folder_ids, (parent_meta or {}).get(REVOKED_KEY) or [])
            meta["subagent"] = req.subagent or {
                "goal": "",
                "constraints": "",
                "acceptance": "",
                "origin": "agent",
                "status": "running",
                "result_summary": "",
            }
        if exec_mount is not None:
            meta[MOUNT_KEY] = exec_mount
        if refs:
            meta[session_mcp.META_KEY] = session_mcp.dump_refs(refs, include_headers=True)
        if trust_dir is not None:
            meta[session_mcp.TRUST_DIR_META_KEY] = trust_dir
        if req.env_passthrough:
            meta[session_env.META_KEY] = req.env_passthrough.copy()
        _session_meta_upsert(req.project_slug, meta)
        _log.info(
            "session_create session=%s agent=%s provider=%s model=%s title_len=%d folders=%d",
            session_id,
            agent_id,
            provider,
            model_name,
            len(title or ""),
            len(folder_ids),
        )
        s_entry = {
            "memory_mode": memory_mode,
            "session_id": session_id,
            "project_slug": req.project_slug,
            "workspace": workspace,
            "agent_id": agent_id,
            "title": title,
            "title_auto": title_auto,
            "icon": icon,
            "model_provider": provider,
            "model_name": model_name,
            # 思考档位(设计 §2):条目里存落盘值("auto"|档位),PATCH 换档时
            # 重建 model 对象并同步此键。
            "thinking_effort": effort_stored,
            "reasoning_mode": req.reasoning_mode,
            "service_tier": tier,
            "code_mode_enabled": code_mode_enabled,
            "code_mode_initial": code_mode_enabled,
            "graph": graph,
            # WorldState inputs (plan C1): the model for compaction summaries and
            # tool-name rosters for the agent/mcp sections' snapshots.
            "model": model,
            "all_tool_names": [t.name for t in all_tools],
            "mcp_tool_names": [t.name for t in mcp_tools],
            # Context folder mounts (context-folders-design.md). 内存条目同时带
            # folder ids：GET /api/sessions/{id}/context 与派发前对账
            # (teams/topics._reconcile_member_session) 对活跃会话读的是内存条目
            # 的 context_folders——缺这个键会把已挂载的会话报成「无挂载」
            # （2026-12-19 打包环境实录：创建响应有挂载、GET 立刻返回空）。
            "context_folders": folder_ids,
            "context_dirs": context_dirs,
            # Session-scoped skill dirs (skill-paths design) — mirrors meta so the
            # WS turn layer can build AgentState.skill_dirs / skills index.
            "skill_dirs": skill_dirs,
            "primary_folder": primary_id,
            "primary_path": primary_path or "",
            "workflow_id": req.workflow_id,
            # 远端会话（remote-session-design.md R1）：_run_stream 顶部读此字段
            # 决定本轮是否在远端 peer 执行。内存条目与落盘 meta 必须一致。
            "remote_peer": (req.remote_peer or "").strip() or None,
            "type": req.type or "main",
            # Channel marker rides the in-memory entry too — the WS readonly gate
            # (is_channel_session) must see it without a disk round-trip, including
            # legacy sessions that carry only `channel` (no type marker).
            "channel": req.channel,
            # Type-registry tightening survives graph rebuilds via this entry
            # (turn.py's WorldState roster re-reads it too).
            "restrict_tools": [p for p in (req.restrict_tools or []) if isinstance(p, str) and p.strip()],
            # 会话工具策略进内存条目：技能入口按 session_id 解析会话层禁用，
            # 不等首次重建才生效（子会话继承的父禁用同理）。
            "tool_policy": meta.get("tool_policy"),
        }
        if skill_cap is not None:
            # 子任务技能上限（P14-05）：与 meta 同源；键缺席 = 未设上限，
            # [] = 上限为零个——两者严格区分，不能用真值判断。
            s_entry["skill_cap"] = skill_cap
        if is_team_member:
            # 内存条目也带 parent 链（团队树遍历/删除用），但**不**进 subagent 反向
            # 索引 _SESSION_CHILDREN——那是 subagent 调度器（stop 级联、完成门）专用，
            # 成员是常驻实体不参与 subagent 调度（§5.5 边界）。
            s_entry["parent_session_id"] = req.parent_session_id
        if sub_depth is not None:
            s_entry["parent_session_id"] = req.parent_session_id
            s_entry["depth"] = sub_depth
            s_entry["inherited_context_folders"] = list(meta["inherited_context_folders"])
            s_entry["revoked_context_folders"] = list(meta["revoked_context_folders"])
            # reverse index for the scheduler's tree walks (server_shared)
            shared.subagent_link_child(req.parent_session_id or "", session_id)
        if exec_mount is not None:
            s_entry[MOUNT_KEY] = exec_mount
        if refs:
            s_entry[session_mcp.META_KEY] = session_mcp.dump_refs(refs)
            s_entry["session_mcp_revision"] = scope.revision
            session_mcp.install_scope(session_id, scope)
        if trust_dir is not None:
            s_entry[session_mcp.TRUST_DIR_META_KEY] = trust_dir
        if req.env_passthrough:
            s_entry[session_env.NAMES_KEY] = sorted(req.env_passthrough)
        shared.session_registry_put(session_id, s_entry)
        stack.pop_all()
    meta = public_session_meta(meta)
    # Mods/classic SessionStart (claude-code-mods-design.md §5.3): classic
    # hooks first, the mods broker after; both observe-only, never fatal.
    try:
        from ...mods.events import dispatch_session_start

        await dispatch_session_start(session_id, meta)
    except Exception:
        _log.exception("mods_session_start_failed session=%s", session_id)
    # Vibe Island notch:SessionStart(卡片出现)。子会话在模块内被过滤;
    # 开关关闭时 no-op,绝不抛。
    try:
        from ...vibe_island import session_started

        session_started(session_id)
    except Exception:
        _log.exception("vibe_island_session_start_failed session=%s", session_id)
    # return the meta shape (with `id`) so the frontend SessionMeta matches
    result = _with_remote_peer_name({**meta, "ok": True})
    if refs:
        result["mcp"] = scope.status().model_dump(exclude_none=True)
    return result


@router.post("/api/sessions/{session_id}/env/verify", responses={
    404: {"model": session_mcp.MCPErrorBody},
    422: {"model": session_mcp.MCPErrorBody, "description": "Invalid session environment."},
})
async def verify_session_env(session_id: str, req: VerifySessionEnvRequest) -> VerifySessionEnvResult:
    """Validate and replace the current environment before resuming a session."""
    _validate_env_keys(req.env_passthrough, error_code="invalid_configuration")
    updated = replace_session_env(session_id, req.env_passthrough)
    if updated is None:
        raise HTTPException(404, detail={"ok": False, "code": "session_not_found", "error": "Unknown session.", "issues": []})
    return VerifySessionEnvResult(ok=True, updated=updated)


@router.get("/api/sessions/{session_id}/mcp", response_model_exclude_unset=True, responses={
    404: {"model": session_mcp.MCPErrorBody},
    422: session_mcp.ERROR_RESPONSES[422],
})
async def get_session_mcp(session_id: str, mcp_trust_dir: str | None = None) -> session_mcp.SessionMCPStatus:
    """Read scoped discovery results without starting a connection."""
    found = _find_meta(session_id)
    if not found:
        raise session_mcp.SessionMCPError(404, "session_not_found")
    meta, _ = found
    trust_dir = meta.get(session_mcp.TRUST_DIR_META_KEY)
    if mcp_trust_dir is not None:
        session_mcp.check_trust_dir(mcp_trust_dir, trust_dir)
    scope = session_mcp.scope_of(session_id)
    return (scope or session_mcp.SessionMCP(session_mcp.refs_from(meta), trust_dir=trust_dir)).status()


@router.put("/api/sessions/{session_id}/mcp", response_model_exclude_unset=True, responses={
    **session_mcp.ERROR_RESPONSES,
    404: {"model": session_mcp.MCPErrorBody},
    409: {"model": session_mcp.MCPErrorBody, "description": "The session has an active or parked turn."},
})
async def replace_session_mcp(session_id: str, req: session_mcp.SessionMCPUpdate) -> session_mcp.SessionMCPStatus:
    """Replace a local idle session's MCP set atomically; an empty set clears it."""
    refs = session_mcp.validate_servers(req.mcp_servers)
    found = _find_meta(session_id)
    if not found:
        raise session_mcp.SessionMCPError(404, "session_not_found")
    meta, slug = found
    trust_dir = meta.get(session_mcp.TRUST_DIR_META_KEY)
    if "mcp_trust_dir" in req.model_fields_set:
        session_mcp.check_trust_dir(req.mcp_trust_dir, trust_dir)
    if refs and (meta.get("remote_peer") or meta.get("channel") or meta.get("type") in {"channel", "delegation"}):
        raise session_mcp.SessionMCPError(422, "local_executable_session_required")
    lock = shared._turn_lock(session_id)
    task = shared._TURN_TASKS.get(session_id)
    if (lock.locked() or shared.turn_gate_busy(session_id) or session_id in shared._COMPACTING
            or session_id in shared._MANAGED_TURNS or (task and not task.done())):
        raise session_mcp.SessionMCPError(409, "session_busy")
    async with lock, AsyncExitStack() as stack:
        config = {"configurable": {"thread_id": session_id}}
        if FileCheckpointer(slug).get_pending_interrupt(config):
            raise session_mcp.SessionMCPError(409, "session_busy")
        scope = session_mcp.SessionMCP(refs, trust_dir=trust_dir)
        stack.push_async_callback(scope.close)
        await scope.ensure()
        saved = session_mcp.dump_refs(refs, include_headers=True)
        if _session_meta_patch(slug, session_id, {session_mcp.META_KEY: saved}, touch=False) is None:
            raise session_mcp.SessionMCPError(404, "session_not_found")
        live = _SESSIONS.get(session_id)
        if live is not None:
            live[session_mcp.META_KEY] = session_mcp.dump_refs(refs)
            live["session_mcp_revision"] = None  # force rebind on next turn, including removal
        previous = session_mcp.install_scope(session_id, scope)
        stack.pop_all()
        if previous:
            await previous.close()
        return scope.status()


@router.get("/api/sessions")
async def list_sessions(project_slug: str | None = None) -> list[dict]:
    slug = project_slug or "default"
    on_disk = _session_meta_list(slug)
    if on_disk:
        # unread 装饰：服务端收件箱语义（session_unread），侧栏紫点的单一事实源
        ctx = _ListDecor()
        return [
            _with_remote_peer_name(
                {**public_session_meta(m), "unread": _session_is_unread(m), **_tags_fields(m)}, ctx
            )
            for m in on_disk
        ]
    return [
        {
            **{k: v for k, v in s.items() if k != "graph"},
            "unread": _session_is_unread(s),
            **_tags_fields(s),
        }
        for s in _SESSIONS.values()
        if s.get("project_slug") == slug
    ]


@router.get("/api/sessions/page")
async def page_sessions(
    limit: int = 50,
    offset: int = 0,
    project_slug: str | None = None,
    include_archived: bool = False,
) -> dict:
    """Paged session list (V2 P3-1).

    The full list stays available for the sidebar (it needs every row for
    grouping + archive counts); this endpoint is for callers that only want a
    window — and it reports the total, which the array endpoint cannot.
    """
    slug = project_slug or "default"
    rows = [
        {**public_session_meta(m), "unread": _session_is_unread(m), **_tags_fields(m)}
        for m in _session_meta_list(slug)
    ]
    if not include_archived:
        rows = [r for r in rows if not r.get("archived")]
    rows.sort(key=lambda r: r.get("updated") or 0, reverse=True)
    total = len(rows)
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    return {
        "ok": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "sessions": rows[offset : offset + limit],
    }


@router.get("/api/sessions/search")
async def search_sessions(
    q: str = "",
    limit: int = 20,
    offset: int = 0,
    project_slug: str | None = None,
) -> dict:
    """Server-side session search (P1-3).

    The client used to filter all 179+ rows in memory; with pagination the
    sidebar can stay responsive as history grows. Matches title (case
    insensitive) and exact/partial id. Archived sessions are searchable —
    the whole point of archiving is that they remain findable.
    """
    slug = project_slug or "default"
    rows = [
        {**public_session_meta(m), "unread": _session_is_unread(m), **_tags_fields(m)}
        for m in _session_meta_list(slug)
    ]
    needle = (q or "").strip().lower()
    if needle:
        rows = [
            r
            for r in rows
            if needle in str(r.get("title") or "").lower()
            or needle in str(r.get("id") or "").lower()
        ]
    rows.sort(key=lambda r: r.get("updated") or 0, reverse=True)
    total = len(rows)
    limit = max(1, min(int(limit or 20), 100))
    offset = max(0, int(offset or 0))
    return {
        "ok": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "sessions": rows[offset : offset + limit],
    }


def _remote_peer_name(slug: str | None) -> str | None:
    """远端会话执行方的**显示名**（PeerStore 就地解析；找不到回 slug）。

    为什么在后端解析：前端模型 chip/远端徽标此前各自 useA2aPeers 异步拉取
    再按 slug 找 name，拉取落定前的窗口只能回退 slug——i18n 模板
    ``model-remote-title``/``remote-badge-title`` 的 ``{name}`` 占位符因此
    闪现 slug（test_remote_session_model_chip_disabled flaky 的根因）。
    session 载荷在真源就地带上解析结果，前端优先用它，竞态窗口归零；
    「解析不到显示 slug」的回退语义收归后端单点。
    """
    if not slug:
        return None
    try:
        from ...a2a.peers import PeerStore

        rec = PeerStore().find(slug)
        return (rec.name or slug) if rec else slug
    except Exception:  # noqa: BLE001 — 读失败回 slug，不让会话载荷崩
        return slug


class _ListDecor:
    """One batch of session payloads shares these lookups.

    A session list decorates every row; without a shared context each row paid a
    full ``_find_meta`` scan (a deep copy of every index row of every project) plus
    a role-JSON read — quadratic in the number of sessions. The context resolves
    each source ONCE per batch; verdicts are identical to the per-session path
    (``readonly_reason`` / ``readonly_reason`` of agents.identity share the row
    logic with the table built here).
    """

    def __init__(self) -> None:
        self._readonly: dict[str, tuple[str, str]] | None = None
        self._agents: dict[str, bool] = {}
        self._peers: dict[str, str | None] = {}

    def readonly(self, session_id: str) -> tuple[str, str] | None:
        if self._readonly is None:
            try:
                from ...session_sync.authority import readonly_table

                self._readonly = readonly_table()
            except Exception:  # noqa: BLE001 — the payload must never fail on this
                self._readonly = {}
        return self._readonly.get(str(session_id))

    def agent_exists(self, agent_id: str) -> bool:
        hit = self._agents.get(agent_id)
        if hit is None:
            try:
                from ...agents import registry

                hit = registry.get_agent(agent_id) is not None
            except Exception:  # noqa: BLE001
                hit = False
            self._agents[agent_id] = hit
        return hit

    def peer_name(self, slug: str) -> str | None:
        if slug not in self._peers:
            self._peers[slug] = _remote_peer_name(slug)
        return self._peers[slug]


def _with_remote_peer_name(m: dict, ctx: _ListDecor | None = None) -> dict:
    """session 载荷出口统一补 remote_peer_name（非远端会话零成本短路）。

    同时补 ``sync_readonly``：跨设备同步来的只读副本。界面据此把输入区置灰并
    说明原因；真正的拦截在服务端（回合与改写历史的命令都会拒）。

    ``ctx``：列表类调用方传入共享的 :class:`_ListDecor`，判定来源与单条路径相同。
    """
    ctx = ctx or _ListDecor()
    # Judged from the INDEX (the same lookup the turn guard does), not from
    # this dict: for a session loaded in memory the dict is the creation-time
    # entry and never sees fields patched into the index afterwards — so the
    # page would be told "editable" about a copy the server refuses to write.
    _sid = m.get("id")
    if _sid and not m.get("sync_readonly"):
        verdict = ctx.readonly(_sid)  # ("sync_readonly" | "sync_handoff", holder)
        if verdict:
            m = {**m, "sync_readonly": True, "sync_readonly_holder": verdict[1] or None}
    # 个人会话身份只读原因（agent 方案 v1.3 P03）：没有身份的旧会话 / 绑定角色
    # 已删除。与回合守卫同一判定（agents.identity），界面据此置灰输入区并说明
    # 原因；真正的拦截在服务端。
    from ...agents.identity import readonly_reason as _agent_readonly_reason

    ro = _agent_readonly_reason(m, agent_exists=ctx.agent_exists)
    if ro:
        m = {**m, "agent_readonly": ro}
    slug = m.get("remote_peer")
    if not slug:
        return m
    return {**m, "remote_peer_name": ctx.peer_name(slug)}


@router.get("/api/sessions/{session_id}")
async def get_session(session_id: str) -> dict:
    m = _resolve_session_meta(session_id)
    if m is None:
        # A literal JSON `null` with 200 made `res.json()` consumers blow up on
        # field access; an unknown session is a 404 (contract: API errors are
        # JSON with a real status code).
        raise HTTPException(
            status_code=404, detail={"ok": False, "error": "unknown session"}
        )
    return _with_remote_peer_name(
        {k: v for k, v in public_session_meta(m).items() if k != "graph"}
    ) | {"unread": _session_is_unread(m)} | _tags_fields(m)
