"""Agent skills API（agent-product-review v1.3 §5 / P05 独立技能）。

设置页「智能体 → 技能」面板的唯一后端：读视图、保存策略、专属技能增删改、
发布预览与确认发布。全部写操作由用户在设置页触发——模型没有任何对应工具，
技能授权不能被模型自行改写。

    GET    /api/agents/{id}/skills?project_slug=…      → {agent, policy, items, stale_refs, exclusive}
    PUT    /api/agents/{id}/skills                      body {policy}      → {ok, view}
    POST   /api/agents/{id}/skills/exclusive            body {name, body}  → {ok, skill}
    DELETE /api/agents/{id}/skills/exclusive/{name}                        → {ok}
    POST   /api/agents/{id}/skills/exclusive/{name}/publish/preview        → {ok, preview}
    POST   /api/agents/{id}/skills/exclusive/{name}/publish
                                                               body {confirm, overwrite} → {ok} | {ok:false,error:conflict}

视图里的每一项都带来源（scope/source_id）、版本、摘要、有效状态与灰色原因，
和运行时入口（索引、use_skill、斜杠、sticky）读的是**同一份**
:func:`resolve_effective_policy` 决策——设置页看到的可用集合就是会话里能加载的集合。
失败一律 200 + ``{ok:false, error}``（与 agents 端点同一约定），未知 agent 404。
"""

from __future__ import annotations

from fnmatch import fnmatch
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from starlette.concurrency import run_in_threadpool

from .. import agents as agents_reg
from ..agents.registry import AgentConfig
from ..server_shared import _push_global_event
from ..skills import exclusive
from ..skills.exclusive import ExclusiveSkillError
from ..skills.loader import SkillLoader
from ..skills.policy import (
    EffectiveSkillPolicy,
    SkillScope,
    normalize_skill_policy,
    resolve_effective_policy,
    validate_skill_policy,
)

router = APIRouter()


def agent_tool_gaps(skill, agent: AgentConfig | None) -> list[str]:
    """技能声明的 ``tools:`` 在角色工具白名单里一个都落不到的模式。

    ``["*"]`` = 不限 → 无缺口；未声明 ``tools:`` → 无缺口。只提示，绝不改授权。"""
    if agent is None or not skill.allowed_tools:
        return []
    allow = list(agent.tools_allow or ["*"])
    if "*" in allow:
        return []
    gaps: list[str] = []
    for pat in skill.allowed_tools:
        if not pat:
            continue
        if not any(fnmatch(a, pat) or fnmatch(pat, a) for a in allow if isinstance(a, str)):
            gaps.append(pat)
    return gaps


def _declared_project_sources(agent: AgentConfig, project_slug: str | None) -> tuple[str, ...]:
    """设置页没有项目上下文（``project_slug`` 为空）时，仍按绑定**自报**的项目来源
    核对 ``project`` 作用域的引用：来源目录在 → 绑定有效；目录没了 → 才是真实
    失效。给了 ``project_slug`` 则只认该上下文（别的项目的来源算缺失，与运行时
    一致）。这样设置页不会因为「没带项目上下文」把好的项目技能误报成失效。"""
    if project_slug:
        return ()
    refs = normalize_skill_policy(getattr(agent, "skill_policy", None)).get("refs") or []
    return tuple(sorted({str(r.get("source_id") or "") for r in refs if r.get("scope") == "project"}))


def _item(entry, policy: EffectiveSkillPolicy, agent: AgentConfig | None) -> dict[str, Any]:
    skill = entry.skill
    visible = policy.visible().get(skill.name)
    selected = entry.key in policy.catalog and any(
        (r["scope"], r["source_id"], r["name"]) == entry.key for r in policy.agent_policy.get("refs", [])
    )
    if visible is not None and visible.key == entry.key:
        status = "exempt" if skill.name in policy.exempt else "visible"
        reason = None
    elif skill.name in policy.hidden and policy.merged.get(skill.name) is entry:
        status = "hidden"
        reason = policy.hidden[skill.name]
    elif visible is not None:
        status = "shadowed"
        reason = "shadowed"
    else:
        status = "hidden"
        reason = policy.hidden.get(skill.name) or "not_selected"
    return {
        "name": skill.name,
        "description": skill.description,
        "trigger": skill.trigger,
        "tools": list(skill.allowed_tools),
        "sticky": bool(skill.sticky),
        "scope": entry.scope,
        "source_id": entry.source_id,
        "version": skill.version,
        "digest": skill.digest(),
        "builtin": bool(skill.builtin),
        "status": status,
        "reason": reason,
        "selected": selected,
        "user_invocable": skill.user_invocable(),
        "model_invocable": skill.model_invocable(),
        "gaps": agent_tool_gaps(skill, agent) if status in ("visible", "exempt") else [],
    }


def agent_skills_view(agent_id: str, *, project_slug: str | None = None) -> dict[str, Any]:
    agent = agents_reg.get_agent(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail={"ok": False, "error": "unknown agent"})
    scope = SkillScope(agent_id=agent.id, project_slug=project_slug or None)
    loader = SkillLoader(scope=scope, extra_project_sources=_declared_project_sources(agent, project_slug))
    # 只给可见项读正文（摘要）；被关闭的技能正文不打开，摘要为空。
    entries = loader.entries(include_body=True)
    policy = resolve_effective_policy(entries, scope, agent_policy=agent.skill_policy)
    own = exclusive.list_exclusive(agent.id)
    own_names = {s.name for s in own}
    return {
        "agent": {"id": agent.id, "name": agent.name, "tools_allow": list(agent.tools_allow or [])},
        "policy": normalize_skill_policy(agent.skill_policy),
        "items": [_item(e, policy, agent) for e in entries],
        # 绑定了但来源已缺失 / 版本失效：保留选择，提示重绑（不自动换源）。
        "stale_refs": [dict(r) for r in policy.stale_refs],
        "exclusive": [
            {"name": s.name, "description": s.description, "version": s.version, "digest": s.digest(),
             "path": str(s.path) if s.path else "",
             # 专属原件是用户自己写的文件：编辑器回填需要正文。
             "body": s.body}
            for s in own
        ],
        "exclusive_dir": str(exclusive.agent_skills_dir(agent.id)),
        "loaded": {
            "visible": sorted(policy.visible_names()),
            "optional": sorted(policy.optional),
            "exempt": sorted(policy.exempt),
            "hidden": dict(sorted(policy.hidden.items())),
        },
        "own_names": sorted(own_names),
    }


@router.get("/api/agents/{agent_id}/skills")
async def get_agent_skills(
    agent_id: str, project_slug: Annotated[str | None, Query()] = None
) -> dict[str, Any]:
    return await run_in_threadpool(agent_skills_view, agent_id, project_slug=project_slug)


@router.put("/api/agents/{agent_id}/skills")
async def put_agent_skills(agent_id: str, data: dict) -> dict:
    """保存技能策略（整字段替换 ``skill_policy``，agent 其余字段不动）。"""
    try:
        policy = validate_skill_policy(data.get("policy"))
        agents_reg.update_agent(agent_id, {"skill_policy": policy})
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    await _push_global_event("agents.changed", {})
    await _push_global_event("skills.changed", {})
    view = await run_in_threadpool(agent_skills_view, agent_id, project_slug=data.get("project_slug"))
    return {"ok": True, "policy": policy, "view": view}


@router.post("/api/agents/{agent_id}/skills/exclusive")
async def create_agent_skill(agent_id: str, data: dict) -> dict:
    if agents_reg.get_agent(agent_id) is None:
        raise HTTPException(status_code=404, detail={"ok": False, "error": "unknown agent"})

    def _write() -> dict:
        skill = exclusive.write_exclusive(agent_id, str(data.get("name") or ""), data.get("body") or "")
        return {"ok": True, "skill": {"name": skill.name, "description": skill.description,
                                      "version": skill.version, "digest": skill.digest(),
                                      "body": skill.body}}

    try:
        out = await run_in_threadpool(_write)
    except ExclusiveSkillError as e:
        return {"ok": False, "error": str(e)}
    await _push_global_event("skills.changed", {})
    return out


@router.delete("/api/agents/{agent_id}/skills/exclusive/{name}")
async def delete_agent_skill(agent_id: str, name: str) -> dict:
    try:
        ok = await run_in_threadpool(exclusive.delete_exclusive, agent_id, name)
    except ExclusiveSkillError as e:
        return {"ok": False, "error": str(e)}
    if ok:
        await _push_global_event("skills.changed", {})
    return {"ok": ok}


@router.post("/api/agents/{agent_id}/skills/exclusive/{name}/publish/preview")
async def preview_agent_skill_publish(agent_id: str, name: str) -> dict:
    try:
        preview = await run_in_threadpool(exclusive.preview_publish, agent_id, name)
    except ExclusiveSkillError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "preview": preview}


@router.post("/api/agents/{agent_id}/skills/exclusive/{name}/publish")
async def publish_agent_skill(agent_id: str, name: str, data: dict) -> dict:
    try:
        out = await run_in_threadpool(
            exclusive.publish, agent_id, name,
            confirm=data.get("confirm") is True, overwrite=data.get("overwrite") is True,
        )
    except ExclusiveSkillError as e:
        return {"ok": False, "error": str(e)}
    if out.get("ok"):
        await _push_global_event("skills.changed", {})
    return out
