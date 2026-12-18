"""智能体目录管理端点（agent-product-review v1.3 P04 / P14）。

与 ``api/config.py`` 里的 agents CRUD 互补；本模块只放新增的动作端点：
复制、归档、恢复、设默认、依赖盘点、子智能体模型解析预览、全局子类型影响
范围。路由必须先于 ``config.router`` 注册——``GET /api/agents/default`` 否则
会被 ``/api/agents/{agent_id}`t` 吞掉。

错误约定（技术稿 §3）：结构化 ``{code, message, ...}``，403 越权 / 404 不存在 /
409 忙或版本冲突 / 422 无效。
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, HTTPException

from .. import agents as agents_reg
from .. import server_shared as shared
from ..agents import impact as impact_mod
from ..agents.registry import AgentModelBindingError
from ..agents import registry as _registry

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
    except _registry.SelfReplacementError:
        raise _err(422, "AGENT_DEFAULT_SELF_REPLACEMENT",
                   "the replacement default must be a different usable agent")
    except _registry.AgentArchivedError as e:
        raise _err(422, "AGENT_ARCHIVE_INVALID", str(e))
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


# ---- P04-04 描述生成草稿 ----

# 生成器可以「建议」工具，但授权只来自用户在表单里的勾选：草稿的 tools_allow
# 恒为只读基线，建议项（含写权限）逐项标出、默认不授予。
_DRAFT_SYSTEM = (
    "You draft a single AI assistant role (agent) from a one-paragraph job "
    "description. Output ONLY a JSON object (no prose, no code fences) with:\n"
    '{"name": str, "description": str, "system_prompt": str, "icon": str, '
    '"color": str, "tools": [str]}\n'
    "Rules: name is 2-24 characters in the user's language; description is one "
    "sentence; system_prompt is 2-6 sentences of operating instructions (no tool "
    "names); icon is a lowercase lucide icon name; color is one of "
    "blue|violet|green|indigo|orange|red (theme keys); tools lists tool name patterns this "
    "role would plausibly need, INCLUDING write tools when the job requires them."
)
_DRAFT_COLORS = {"blue", "violet", "green", "indigo", "orange", "red"}  # 与 web AGENT_HEX 同集
_DRAFT_MAX = 4000
# 「会改变外部状态」的工具族——建议里出现时在表单标为写权限，且默认不勾。
_WRITE_TOOL_PREFIXES = (
    "write_file", "edit_file", "bash", "shell", "delete_", "remove_", "send_",
    "publish", "post_", "create_", "update_", "git_", "browser_", "cua_",
)


def draft_write_tool(name: str) -> bool:
    n = (name or "").strip().lower()
    return any(n.startswith(w) for w in _WRITE_TOOL_PREFIXES)


def _clean_draft(spec: dict, fallback_description: str) -> dict:
    from ..agents.registry import _CLONE_READONLY_TOOLS

    def _s(k: str, lim: int) -> str:
        v = spec.get(k)
        return str(v).strip()[:lim] if isinstance(v, (str, int)) else ""

    icon = re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", _s("icon", 32).lower())
    color = _s("color", 16).lower()
    raw_tools = spec.get("tools") if isinstance(spec.get("tools"), list) else []
    seen: set[str] = set()
    suggestions = []
    for t in raw_tools:
        pat = str(t or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9_*][a-z0-9_*-]{0,39}", pat) or pat in seen:
            continue
        seen.add(pat)
        suggestions.append({"tool": pat, "write": draft_write_tool(pat)})
    return {
        "name": _s("name", 40),
        "description": _s("description", 200) or fallback_description[:200],
        "system_prompt": _s("system_prompt", 4000),
        "icon": icon.group(0) if icon else "terminal",
        "color": color if color in _DRAFT_COLORS else "blue",
        # 授权基线：只读；建议项不并入
        "tools_allow": list(_CLONE_READONLY_TOOLS),
        "suggested_tools": suggestions,
    }


@router.post("/api/agents/draft")
async def draft_agent_endpoint(data: dict | None = None) -> dict:
    """P04-04：一段职责描述 → 可编辑草稿（名称 / 职责 / 提示词 / 图标颜色 +
    工具建议）。纯生成：不写盘、不建角色、不调用任何工具——与团队一句话
    生成共用同一模型解析（team_generate._default_model / _strip_fences）。"""
    from . import team_generate as _tg

    body = data or {}
    desc = str(body.get("description") or "").strip()
    if not desc:
        raise _err(422, "AGENT_DRAFT_INVALID", "description is required")
    if len(desc) > _DRAFT_MAX:
        raise _err(422, "AGENT_DRAFT_INVALID", f"description too long (>{_DRAFT_MAX})")
    try:
        model = _tg._default_model()
    except HTTPException as e:
        raise _err(e.status_code, "AGENT_DRAFT_MODEL_UNAVAILABLE", str((e.detail or {}).get("error", "no model")))
    from langchain_core.messages import HumanMessage, SystemMessage

    resp = await model.ainvoke(
        [SystemMessage(content=_DRAFT_SYSTEM), HumanMessage(content=f"Job description: {desc}")]
    )
    from .. import usage as usage_mod

    usage_mod.record_message(
        resp, source="agents",
        model=str(getattr(model, "model_name", "") or getattr(model, "model", "")),
    )
    content = getattr(resp, "content", "")
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    try:
        spec = json.loads(_tg._strip_fences(text))
        if not isinstance(spec, dict):
            raise TypeError
    except (ValueError, TypeError):
        raise _err(422, "AGENT_DRAFT_INVALID", "model did not return a valid agent draft") from None
    draft = _clean_draft(spec, desc)
    if not draft["name"] and not draft["system_prompt"]:
        raise _err(422, "AGENT_DRAFT_INVALID", "model returned an empty agent draft")
    return {"ok": True, "draft": draft, "created": False}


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
