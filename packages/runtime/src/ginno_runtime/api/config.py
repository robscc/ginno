"""Settings/config endpoints: general settings, model providers, agents,
MCP server config, and skills management.

Split by domain (2026-12): the skills endpoints stay in this module; MCP,
general settings, model-configs/providers and agents live in the sibling
``api/config_*.py`` modules. They all register on the single shared router
from :mod:`api.config_router` (imported in original registration order below)
and every public/private name is re-exported here, so existing imports
(``from ginno_runtime.api.config import ...``) and the OpenAPI contract stay
unchanged.
"""

from __future__ import annotations

import logging
from pathlib import Path
from threading import Lock

from starlette.concurrency import run_in_threadpool

from .. import paths
from ..server_shared import _push_global_event
from ..skills.loader import SkillLoader

from .config_router import router

log = logging.getLogger(__name__)

# ---- skills ----

# HTTP readers and writers share the lock now that file operations run in workers.
_SKILL_FILES_LOCK = Lock()


@router.get("/api/skills")
def list_skills(
    project_slug: str | None = None,
    agent_id: str | None = None,
    session_id: str | None = None,
) -> list[dict]:
    """技能清单。不带 agent/session = 公共库全量（设置 → 技能 管理页）；
    带了则走与索引 / use_skill / 斜杠相同的技能决策（P05 统一入口）——被角色
    策略、子任务上限或会话禁用关闭的技能不再列出，斜杠菜单 / 搜索据此同步。"""
    with _SKILL_FILES_LOCK:
        if agent_id or session_id:
            from ..skills.policy import SkillScope

            # 已有会话：角色 / 项目只认服务端绑定，客户端 agent_id / project_slug
            # 被忽略（P03 会话不可切换）；未知 sid → 空清单，不回退全量。
            scope, _ignored = SkillScope.for_http(
                agent_id=agent_id, session_id=session_id, project_slug=project_slug,
            )
            skills = SkillLoader(scope=scope).load()
        else:
            # 设置页管理清单要看到被完整性闸门停用的技能（待确认 / 内容已变更），
            # 才能展示原因并提供重新确认；带 agent/session 的调用是聊天侧
            # 目录（斜杠菜单等），仍然只给运行时真正可用的那一份。
            skills = SkillLoader(project_slug=project_slug).load(include_blocked=True)
    return [_skill_summary(s) for s in skills]


def _skill_summary(s) -> dict:
    info = s.integrity or {}
    status = info.get("status") or ("builtin" if s.builtin else "unrecorded")
    source = info.get("source") or {}
    return {
        "name": s.name,
        "description": s.description,
        "trigger": s.trigger,
        "tools": s.allowed_tools,
        "builtin": s.builtin,
        "scope": s.scope,
        "source_id": s.source_id,
        "source_kind": source.get("kind") or ("builtin" if s.builtin else ""),
        "requires_confirmation": status == "pending",
        "integrity": {
            "status": status,
            "digest": info.get("digest") or "",
            "recorded_digest": info.get("recorded_digest") or "",
            "source": info.get("source"),
            "scan": info.get("scan"),
            "install_scripts": info.get("install_scripts") or [],
            "approved_scripts": info.get("approved_scripts") or [],
            "installed_at": info.get("installed_at"),
            "confirmed_at": info.get("confirmed_at"),
        },
    }


@router.get("/api/skills/session_view")
def session_skills_view(
    session_id: str,
    project_slug: str | None = None,
    agent_id: str | None = None,
) -> dict:
    """聊天「上下文管理」面板的数据源（P05）：同一技能决策，分三组返回。

    - ``skills``：当前可见（开关显示为开）；
    - ``recoverable``：仅被**本会话**禁用 / 精简模式挡住、面板可以重新打开的项；
    - ``locked``：被角色策略 / 子任务上限 / 平台开关挡住的项——即使本会话的
      ``skills_disabled`` 里还有同名条目，面板也不展示开关：展示了也放不开父上限。

    会话已创建：角色与项目取会话自身的可信绑定，``agent_id`` / ``project_slug``
    与之冲突时被忽略并记入 ``ignored_params``；``session_id`` 查不到 →
    ``session_unresolved="unknown"``，三组全空。没有 ``session_id``（新建草稿）时
    按显式 ``agent_id`` 预览。"""
    with _SKILL_FILES_LOCK:
        from ..skills.policy import SkillScope

        # 已有会话：角色 / 项目只认服务端绑定（P03 会话不可切换）；客户端传了
        # 冲突的 agent_id / project_slug 记进 ignored_params 回报，不采信。
        scope, ignored = SkillScope.for_http(
            agent_id=agent_id, session_id=session_id, project_slug=project_slug,
        )
        policy = SkillLoader(scope=scope).policy()

    def _row(name: str) -> dict:
        entry = policy.merged.get(name)
        sk = entry.skill if entry else None
        return {"name": name, "description": sk.description if sk else "",
                "trigger": sk.trigger if sk else "", "tools": sk.allowed_tools if sk else [],
                "builtin": bool(sk.builtin) if sk else False}

    recoverable = policy.session_recoverable()
    locked = {n: r for n, r in policy.hidden.items() if n not in recoverable}
    if policy.session_unresolved:
        locked = {}  # 会话都定位不到：不回报任何候选名单，面板按空处理
    return {
        "ok": True,
        "scope": {"agent_id": scope.agent_id, "session_id": session_id, "project_slug": scope.project_slug},
        "skills": [_row(n) for n in policy.visible_names()],
        "recoverable": [{"skill": _row(n), "reason": r} for n, r in sorted(recoverable.items())],
        "locked": [{"name": n, "reason": r} for n, r in sorted(locked.items())],
        "agent_unresolved": policy.agent_unresolved,
        "session_unresolved": policy.session_unresolved,
        "ignored_params": ignored,
    }


@router.get("/api/skills/{name}/body")
def get_skill_body(name: str, project_slug: str | None = None) -> dict:
    with _SKILL_FILES_LOCK:
        s = SkillLoader(project_slug=project_slug).get(name)
    return {"ok": bool(s), "body": s.body if s else ""}


@router.post("/api/skills")
async def create_skill_endpoint(data: dict) -> dict:
    name = (data.get("name") or "").strip()
    body = data.get("body") or ""
    if not name:
        return {"ok": False, "error": "name required"}
    def write_skill() -> None:
        from ..skills import integrity

        with _SKILL_FILES_LOCK:
            d = paths.global_skills_dir() / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(body, encoding="utf-8")
            # 用户在 Ginno 里手写 = 显式确认：把当前目录字节锚定为已确认基线，
            # 并重新扫描（内容里若藏高风险模式仍会在管理页标出）。
            integrity.confirm_skill(d, scope="global", source_id="local", name=name)

    await run_in_threadpool(write_skill)
    await _push_global_event("skills.changed", {})
    return {"ok": True}


@router.delete("/api/skills/{name}")
async def delete_skill_endpoint(name: str) -> dict:
    import shutil

    def delete_skill() -> dict:
        from ..skills import integrity

        with _SKILL_FILES_LOCK:
            d = paths.global_skills_dir() / name
            if d.exists():
                shutil.rmtree(d)
                integrity.forget("global", "local", name)
                return {"ok": True}
            s = SkillLoader().get(name)
            if s and s.builtin:
                return {"ok": False, "error": "builtin skill cannot be deleted"}
            return {"ok": False}

    result = await run_in_threadpool(delete_skill)
    if result["ok"]:
        await _push_global_event("skills.changed", {})
    return result


@router.post("/api/skills/import-dir")
async def import_skills_dir(data: dict) -> dict:
    """Import skills from a local directory (e.g. another agent's skills folder).

    Each sub-directory containing a ``SKILL.md`` (or lowercase ``skill.md``) is
    imported as one skill; the whole sub-directory (scripts, reference docs,
    mcp-config, etc.) is copied so script-backed skills keep working. If *path*
    itself is a single skill directory, only that one is imported. Existing
    skills are skipped unless ``overwrite`` is true.

    Omit target for global import. For a private import pass target="agent"
    and agent_id. Installation preserves the agent's existing permissions.
    Shares its implementation with the agent-side ``install_skills`` tool
    (:mod:`ginno_runtime.skills.installer`).
    """
    from ..skills.installer import import_agent_skills, import_skills_from_dir

    def import_skills() -> dict:
        target = data.get("target", "global")
        if target == "agent":
            return import_agent_skills(data.get("path"), data.get("agent_id"), data.get("overwrite", False))
        if target != "global" or "agent_id" in data:
            return {"ok": False, "error": "expected target=global or target=agent with agent_id"}
        with _SKILL_FILES_LOCK:
            return import_skills_from_dir(
                (data or {}).get("path", ""),
                overwrite=bool((data or {}).get("overwrite", False)),
            )

    result = await run_in_threadpool(import_skills)
    if result.get("ok") and result.get("imported"):
        await _push_global_event("skills.changed", {})
    return result


@router.post("/api/skills/{name}/confirm")
async def confirm_skill_endpoint(name: str, data: dict) -> dict:
    """确认 / 重新确认一个技能的安装（安装闸门）。

    - ``pending``（检测到安装脚本或高风险内容，安装后默认停用）：传
      ``approved_scripts``（获准执行的安装脚本路径列表，可空）确认后启用；
    - ``changed``（安装后目录内容被改动，已停用）：以当前字节重新锚定并启用；
    - ``unrecorded``（本功能之前安装 / 手工放入）：登记当前字节为基线。

    只接受 Ginno 自有技能树（global / project）；脚本路径必须来自当前目录
    的实时检测，不能确认不存在的东西。"""
    from ..skills import integrity

    if not name or "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        return {"ok": False, "error": "invalid skill name"}
    data = data or {}
    approved = data.get("approved_scripts") or []
    if not isinstance(approved, list):
        return {"ok": False, "error": "approved_scripts must be a list"}
    req_scope = data.get("scope") or "auto"
    project_slug = data.get("project_slug") or None
    if project_slug is not None and (
        not isinstance(project_slug, str)
        or not project_slug
        or "/" in project_slug
        or "\\" in project_slug
        or ".." in project_slug
    ):
        return {"ok": False, "error": "invalid project_slug"}

    def _confirm() -> dict:
        if req_scope == "agent":
            from ..agents import registry
            from ..skills.policy import agent_skills_dir

            aid = data.get("agent_id")
            root = agent_skills_dir(aid) if isinstance(aid, str) else None
            with registry._UPDATE_LOCK:
                if not root or root.is_symlink() or root.parent.is_symlink():
                    return {"ok": False, "error": "invalid agent"}
                agent = registry.get_agent(aid)
                directory = root / name
                if not agent or agent.archived_at or directory.is_symlink() or not directory.is_dir():
                    return {"ok": False, "error": "agent skill unavailable"}
                if not (directory / "SKILL.md").is_file() or (directory / "SKILL.md").is_symlink():
                    return {"ok": False, "error": "invalid skill document"}
                if integrity.directory_digest(directory) != data.get("expected_digest"):
                    return {"ok": False, "error": "Skill changed. Reload and review it again."}
                info = integrity.confirm_skill(directory, scope="agent", source_id=aid,
                                               name=name, approved_scripts=approved)
                return {"ok": True, "skill": _confirmed_fields(info)}
        if "agent_id" in data:
            return {"ok": False, "error": "agent scope required"}
        with _SKILL_FILES_LOCK:
            candidates: list[tuple[Path, str, str]] = []
            if req_scope in ("auto", "project") and project_slug:
                candidates.append((paths.project_skills_dir(project_slug) / name, "project", project_slug))
            if req_scope in ("auto", "global"):
                candidates.append((paths.global_skills_dir() / name, "global", "local"))
            for directory, tier_scope, tier_source in candidates:
                if directory.is_dir():
                    info = integrity.confirm_skill(
                        directory,
                        scope=tier_scope,
                        source_id=tier_source,
                        name=name,
                        approved_scripts=approved,
                    )
                    return {"ok": True, "skill": _confirmed_fields(info)}
            return {"ok": False, "error": f"skill not found: {name}"}

    result = await run_in_threadpool(_confirm)
    if result["ok"]:
        await _push_global_event("skills.changed", {})
    return result


def _confirmed_fields(info: dict) -> dict:
    return {
        "name": info.get("name", ""),
        "scope": info.get("scope", ""),
        "status": info.get("status", ""),
        "digest": info.get("digest", ""),
        "source": info.get("source"),
        "scan": info.get("scan"),
        "install_scripts": info.get("install_scripts") or [],
        "approved_scripts": info.get("approved_scripts") or [],
        "installed_at": info.get("installed_at"),
        "confirmed_at": info.get("confirmed_at"),
    }



# ---- split-out route modules (import order = route registration order) ----
from . import config_mcp  # noqa: E402,F401  (/api/mcp*)
from . import config_settings  # noqa: E402,F401  (/api/settings*)
from . import config_models  # noqa: E402,F401  (/api/model_configs*, /api/providers*)
from . import config_agents  # noqa: E402,F401  (/api/agents*, /api/subagent_types*)

# ---- re-exports (historical import surface of this module) ----
from .config_mcp import (  # noqa: E402,F401
    _MCP_CONFIG_LOCK,
    _oauth_target,
    _read_mcp_config,
    get_mcp_config_endpoint,
    list_mcp,
    mcp_oauth_callback,
    mcp_oauth_reset,
    mcp_oauth_start,
    put_mcp_endpoint,
    reconnect_mcp_endpoint,
    reload_mcp_endpoint,
    test_mcp_endpoint,
)
from .config_settings import (  # noqa: E402,F401
    GeneralSettingsPatch,
    PutShellHandoffCommands,
    ShellHandoffCommands,
    _GENERAL_PREFERENCE_PATHS,
    _handoff_commands,
    _handoff_write_failed,
    _validate_handoff_commands,
    get_settings,
    get_shell_handoff_commands,
    list_tool_label_names,
    patch_general_settings,
    put_settings,
    put_shell_handoff_commands,
    save_shell_handoff_commands,
)
from .config_models import (  # noqa: E402,F401
    PutModelConfigsRequest,
    PutProvidersRequest,
    _agent_lookup,
    _apply_model_config_changes,
    _config_references,
    _config_to_legacy,
    _guard_config_removal,
    _read_settings_file,
    _refresh_session_metas,
    delete_model_config,
    get_model_configs,
    get_providers,
    list_model_config_models,
    provider_search_probe,
    put_model_configs,
    put_providers,
    verify_model_config_endpoint,
    verify_provider,
)
from .config_agents import (  # noqa: E402,F401
    _agent_err,
    _agent_row,
    create_agent_endpoint,
    delete_agent_endpoint,
    get_agent_endpoint,
    list_agents_endpoint,
    list_subagent_types_endpoint,
    reorder_agents_endpoint,
    update_agent_endpoint,
    update_subagent_type_endpoint,
)
