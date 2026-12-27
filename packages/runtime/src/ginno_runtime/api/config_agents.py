"""Agent / subagent-type endpoints (split out of api/config.py).

Routes register on the shared router from :mod:`api.config_router`; every name
is re-exported from :mod:`api.config`.
"""

from __future__ import annotations

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from .. import agents as agents_reg
from ..agents.registry import AgentArchivedError, AgentModelBindingError, AgentRevisionConflict
from ..server_shared import _push_global_event

from .config_router import router

# ---- agents ----


def _agent_err(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "code": code, "error": message, **extra})


def _agent_row(a) -> dict:
    """配置 + 目录派生字段（is_default：P04-02 默认与排序解耦）。"""
    from .agents_admin import _serialize

    return _serialize(a)


@router.get("/api/agents")
async def list_agents_endpoint(include_archived: bool = False) -> list[dict]:
    """可用智能体；``?include_archived=1`` 含归档（目录「显示已归档」）。
    每行附 ``is_default`` / ``archived``。"""
    return [_agent_row(a) for a in agents_reg.list_agents(include_archived=include_archived)]


@router.get("/api/agents/{agent_id}")
async def get_agent_endpoint(agent_id: str) -> dict:
    """Read one agent. Unknown id → 404 JSON (the GET used to fall through to
    the SPA catch-all and answer 200 HTML). 归档角色仍可读（只读详情）。"""
    try:
        agent = agents_reg.get_agent(agent_id)
    except ValueError:
        agent = None
    if agent is None:
        raise HTTPException(
            status_code=404, detail={"ok": False, "code": "AGENT_NOT_FOUND", "error": "unknown agent"}
        )
    return _agent_row(agent)


@router.get("/api/subagent_types")
async def list_subagent_types_endpoint() -> list[dict]:
    """Agents 页 Sub-agent models 区块的数据源（model-assignment-design.md
    §2.3）：[{name, description, model, tools_allow, body, revision}]——model 为类型
    frontmatter 的默认覆盖原文（provider/model 或裸名），供 UI 显示继承链
    落点；tools_allow/body 供 Sub-agent types 编辑区回填。"""
    from ..subagent_types import load_subagent_types

    return [
        {
            "name": t.name,
            "description": t.description,
            "model": t.model,
            "tools_allow": t.tools_allow,
            "body": t.body,
            "revision": t.revision,
        }
        for t in sorted(load_subagent_types(force=True).values(), key=lambda t: t.name)
    ]


@router.put("/api/subagent_types/{name}")
async def update_subagent_type_endpoint(name: str, data: dict) -> dict:
    """Settings → Agents → Sub-agent types 的保存端点：原地改写类型 md 文件
    （description / tools_allow / model / persona body；name 是文件标识不可
    改）。tools_allow=[] 删除该键 = 不收紧（子代继承全量并集工具集，含
    MCP）。expected_revision 冲突返回 409，其他失败保留原有响应。"""
    from ..subagent_types import SubagentTypeRevisionConflict, update_subagent_type

    if "tools_allow" in data and not isinstance(data.get("tools_allow"), list):
        return {"ok": False, "error": "tools_allow must be a list of patterns"}
    fields = {
        k: data.get(k)
        for k in ("description", "tools_allow", "model", "body")
        if k in data
    }
    try:
        t = update_subagent_type(name, expected_revision=data.get("expected_revision"), **fields)
    except SubagentTypeRevisionConflict as e:
        return _agent_err(409, "SUBAGENT_TYPE_REVISION_CONFLICT", str(e), current_revision=e.current)
    if t is None:
        return {"ok": False, "error": f"unknown subagent type: {name}"}
    return {
        "ok": True,
        "type": {
            "name": t.name,
            "description": t.description,
            "model": t.model,
            "tools_allow": t.tools_allow,
            "body": t.body,
            "revision": t.revision,
        },
    }


@router.post("/api/agents")
async def create_agent_endpoint(data: dict) -> dict:
    """新建（P04-01）：id 省略时服务端生成稳定 ID；ID 冲突 409（兼容老客户端
    的 {ok:false} 仍保留在 body）。模板 / 复制走同一校验，复制见
    POST /api/agents/{id}/clone。"""
    try:
        agent = agents_reg.create_agent(data).to_dict()
    except AgentModelBindingError as e:
        # decision Q3: hard constraint violations are a real 400
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        code = "AGENT_EXISTS" if "already exists" in str(e) else "AGENT_INVALID"
        return _agent_err(409 if code == "AGENT_EXISTS" else 422, code, str(e))
    await _push_global_event("agents.changed", {})
    return {"ok": True, "agent": _agent_row(agents_reg.get_agent(agent["id"]))}


@router.put("/api/agents/{agent_id}")
async def update_agent_endpoint(agent_id: str, data: dict) -> dict:
    """保存（P04-01 / P04-06）。body 可带 ``expected_revision``：与磁盘不符
    → 409 AGENT_REVISION_CONFLICT（附 current 配置，前端展示新旧差异）；
    归档角色 → 409 AGENT_ARCHIVED。未传的字段保持原值（老客户端全量 PUT
    兼容）。成功响应附 revision、saved_at 与受影响会话数。"""
    from ..agents.impact import _sessions

    expected = data.get("expected_revision")
    try:
        agent = agents_reg.update_agent(agent_id, data)
    except AgentRevisionConflict as e:
        return _agent_err(
            409, "AGENT_REVISION_CONFLICT", str(e),
            current_revision=e.current, current=_agent_row(agents_reg.get_agent(agent_id)),
        )
    except AgentArchivedError:
        return _agent_err(409, "AGENT_ARCHIVED", f"agent {agent_id} is archived")
    except AgentModelBindingError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    await _push_global_event("agents.changed", {})
    import time as _time

    return {
        "ok": True,
        "agent": _agent_row(agent),
        "revision": agent.revision,
        "expected_revision": expected,
        "saved_at": _time.time(),
        "affected_sessions": len(_sessions(agent_id)),
    }


@router.delete("/api/agents/{agent_id}")
async def delete_agent_endpoint(agent_id: str) -> dict:
    ok = agents_reg.delete_agent(agent_id)
    if ok:
        await _push_global_event("agents.changed", {})
    return {"ok": ok}


@router.post("/api/agents/reorder")
async def reorder_agents_endpoint(data: dict) -> dict:
    """持久化 agents.order（agent 排序设计 D3）。列表第一位 = 新会话默认
    agent（D1 耦合）。读-改-写 settings.json 而非复用 PUT /settings ——
    那是整文件覆盖，会和其它设置页的并发保存互踩。"""
    order = data.get("order")
    if not isinstance(order, list) or not all(isinstance(x, str) for x in order):
        return {"ok": False, "error": "order must be a list of agent ids"}
    # 排序与默认解耦（P04-02）：重排不改默认人；含归档 id 的全集校验用可用集合。
    # 必须恰好覆盖当前 agent 集合（无缺、无重、无幽灵）——防并发增删
    # 期间的漂移顺序写进 settings
    current = {a.id for a in agents_reg.list_agents()}
    if len(order) != len(set(order)) or set(order) != current:
        return {"ok": False, "error": "order must list every agent exactly once"}
    agents_reg.set_agent_order(order)
    await _push_global_event("agents.changed", {})
    return {"ok": True}
