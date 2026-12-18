"""智能体目录管理端点（agent-product-review v1.3 P04 / P14）。

与 ``api/config.py`` 里的 agents CRUD 互补；本模块只放新增的动作端点：
复制、归档、恢复、设默认、依赖盘点、子智能体模型解析预览、全局子类型影响
范围。路由必须先于 ``config.router`` 注册——``GET /api/agents/default`` 否则
会被 ``/api/agents/{agent_id}`t` 吞掉。

错误约定（技术稿 §3）：结构化 ``{code, message, ...}``，403 越权 / 404 不存在 /
409 忙或版本冲突 / 422 无效。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import agents as agents_reg
from .. import server_shared as shared
from ..agents import impact as impact_mod
from ..agents.registry import AgentModelBindingError

router = APIRouter()


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"ok": False, "code": code, "error": message, **extra})


def _not_found(agent_id: str) -> HTTPException:
    return _err(404, "AGENT_NOT_FOUND", f"unknown agent: {agent_id}")


def _get_or_404(agent_id: str):
    try:
        cfg = agents_reg.get_agent(agent_id)
    except ValueError as e:
        raise _err(422, "AGENT_ID_INVALID", str(e)) from e
    if cfg is None:
        raise _not_found(agent_id)
    return cfg


def _serialize(cfg) -> dict[str, Any]:
    """配置 + 目录派生字段（is_default / archived）。"""
    d = cfg.to_dict()
    d["is_default"] = agents_reg.default_agent_id() == cfg.id
    d["archived"] = bool(cfg.archived_at)
    return d


@router.get("/api/agents/default")
async def get_default_agent_endpoint() -> dict:
    """P04-02：默认人与排序解耦。configured 指向失效 / 归档角色时 source=first
    且 configured 保留原值——前端据此提示「重选」而不是静默换人。"""
    return agents_reg.default_agent_source()


@router.post("/api/agents/{agent_id}/default")
async def set_default_agent_endpoint(agent_id: str) -> dict:
    cfg = _get_or_404(agent_id)
    if cfg.archived_at:
        raise _err(409, "AGENT_ARCHIVED", f"agent {agent_id} is archived")
    agents_reg.set_default_agent(agent_id)
    await shared._push_global_event("agents.changed", {})
    return {"ok": True, "id": agent_id}


@router.get("/api/agents/{agent_id}/impact")
async def agent_impact_endpoint(agent_id: str) -> dict:
    _get_or_404(agent_id)
    return impact_mod.agent_impact(agent_id)


@router.post("/api/agents/{agent_id}/archive")
async def archive_agent_endpoint(agent_id: str, data: dict | None = None) -> dict:
    """P04-05：先处理运行 / 自动执行依赖；默认人须同时指定 new_default_id；
    最后一个可用角色拒绝。阻塞项随 409 一并返回供对话框分项展示。"""
    _get_or_404(agent_id)
    body = data or {}
    imp = impact_mod.agent_impact(agent_id)
    if imp["blocks"]:
        raise _err(
            409, "AGENT_ARCHIVE_BLOCKED", "resolve dependencies before archiving",
            blocks=imp["blocks"], impact=imp,
        )
    new_default = body.get("new_default_id") or None
    try:
        cfg = agents_reg.archive_agent(agent_id, new_default_id=new_default)
    except agents_reg.LastAgentError:
        raise _err(409, "AGENT_LAST_USABLE", "cannot archive the last usable agent")
    except agents_reg.DefaultAgentUnreplacedError:
        raise _err(
            409, "AGENT_DEFAULT_UNREPLACED",
            "this agent is the default; choose a replacement default first",
        )
    except ValueError as e:
        raise _err(422, "AGENT_ARCHIVE_INVALID", str(e))
    await shared._push_global_event("agents.changed", {})
    return {"ok": True, "agent": _serialize(cfg), "default_id": agents_reg.default_agent_id()}


@router.post("/api/agents/{agent_id}/restore")
async def restore_agent_endpoint(agent_id: str) -> dict:
    _get_or_404(agent_id)
    try:
        cfg = agents_reg.restore_agent(agent_id)
    except ValueError as e:
        raise _err(422, "AGENT_RESTORE_INVALID", str(e))
    await shared._push_global_event("agents.changed", {})
    return {"ok": True, "agent": _serialize(cfg)}


@router.post("/api/agents/{agent_id}/clone")
async def clone_agent_endpoint(agent_id: str, data: dict | None = None) -> dict:
    """P04-03 / P14-08：显式白名单复制。默认不带工具与连接器权限（只读基线 /
    连接器全拒）、不带子智能体绑定；记忆、本能、会话、团队关系永不带入。"""
    src = _get_or_404(agent_id)
    if src.archived_at:
        raise _err(409, "AGENT_ARCHIVED", f"agent {agent_id} is archived")
    body = data or {}
    try:
        cfg = agents_reg.clone_agent(
            agent_id,
            new_id=body.get("new_id") or None,
            name=(body.get("name") or "").strip() or None,
            copy_tools=bool(body.get("copy_tools")),
            copy_connectors=bool(body.get("copy_connectors")),
            copy_subagent_models=bool(body.get("copy_subagent_models")),
        )
    except AgentModelBindingError as e:
        raise _err(400, "AGENT_MODEL_INVALID", str(e))
    except ValueError as e:
        raise _err(409 if "already exists" in str(e) else 422, "AGENT_CLONE_INVALID", str(e))
    await shared._push_global_event("agents.changed", {})
    return {"ok": True, "agent": _serialize(cfg)}


# ---- P14 子智能体模型 ----


@router.get("/api/agents/{agent_id}/subagent-models")
async def agent_subagent_models_endpoint(
    agent_id: str, parent_provider: str = "", parent_model: str = "",
) -> dict:
    """当前角色的子类型模型表 + 解析预览（与派发共用同一解析器）。

    每行：type / description / tools_allow / type_model（类型 frontmatter 原文）/
    override（本角色绑定或 null）/ effective {provider, model, source} /
    invalid_reason（绑定失效时的脱敏原因）。parent_* 缺省时按「跟随父会话」
    展示且 effective.model 留空（P14-02「缺少会话时只提示跟随父会话」）。
    类型目录加载失败由 503 表达——前端不得把失败当空表（P14-04）。
    """
    from ..subagent_types import load_subagent_types
    from ..subagent_scheduler.spawn import resolve_subagent_model

    cfg = _get_or_404(agent_id)
    try:
        types = sorted(load_subagent_types().values(), key=lambda t: t.name)
    except Exception as e:  # noqa: BLE001 — 目录解析失败 ≠ 空表
        raise _err(503, "SUBAGENT_TYPES_UNAVAILABLE", str(e))
    parent = (parent_provider, parent_model) if parent_provider and parent_model else None
    rows = []
    for st in types:
        r = resolve_subagent_model(agent_id, st, parent)
        binding = (cfg.subagent_models or {}).get(st.name)
        rows.append(
            {
                "type": st.name,
                "description": st.description,
                "tools_allow": list(st.tools_allow or []),
                "type_model": st.model,
                "override": dict(binding) if binding else None,
                "effective": {"provider": r.provider, "model": r.model, "source": r.source},
                "invalid_reason": r.reason,
                "has_parent": parent is not None,
            }
        )
    return {
        "agent_id": agent_id,
        "parent": {"provider": parent_provider, "model": parent_model},
        "overridden": sum(1 for r in rows if r["override"]),
        "rows": rows,
    }


@router.get("/api/subagent_types/{name}/impact")
async def subagent_type_impact_endpoint(name: str) -> dict:
    """P14-06：全局类型编辑的影响范围——继承者（无本人覆盖，吃类型默认）与
    显式覆盖者（模型不受影响，工具收紧仍生效）。"""
    from ..subagent_types import get_subagent_type

    st = get_subagent_type(name)
    if st is None:
        raise _err(404, "SUBAGENT_TYPE_NOT_FOUND", f"unknown subagent type: {name}")
    inheriting, overriding = [], []
    for a in agents_reg.list_agents():
        row = {"id": a.id, "name": a.name, "archived": bool(a.archived_at)}
        (overriding if (a.subagent_models or {}).get(st.name) else inheriting).append(row)
    return {
        "type": st.name,
        "inheriting": inheriting,
        "overriding": overriding,
        "tools_allow": list(st.tools_allow or []),
    }
