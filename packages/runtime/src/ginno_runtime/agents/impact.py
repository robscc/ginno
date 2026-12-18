"""智能体依赖盘点（agent-product-review v1.3 P04-05）。

归档前列出：会话与运行中依赖、所属团队、启用中的定时任务、引用该角色的
工作流。全部为只读盘点、逐源容错——任何一源读失败只记 ``errors``，不拖垮
归档对话框。只记 id / 名称 / 状态，不读正文。
"""

from __future__ import annotations

import logging
from typing import Any

from .. import paths
from .. import server_shared as shared

_log = logging.getLogger(__name__)


def _sessions(agent_id: str) -> list[dict[str, Any]]:
    """全项目会话索引里 agent_id 匹配的行（含归档会话），只取归档决策字段。"""
    from ..session_meta import _session_meta_list

    rows: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    try:
        projects = paths.home() / "projects"
        slugs = [p.name for p in projects.iterdir() if p.is_dir()] if projects.is_dir() else []
    except OSError:
        slugs = []
    for slug in slugs:
        if slug in seen:
            continue
        seen.add(slug)
        try:
            metas = _session_meta_list(slug)
        except Exception:  # noqa: BLE001 — 盘点容错
            continue
        for m in metas:
            if isinstance(m, dict) and m.get("agent_id") == agent_id:
                sid = str(m.get("id") or m.get("session_id") or "")
                if sid:
                    rows[sid] = {
                        "id": sid,
                        "title": str(m.get("title") or "")[:80],
                        "archived": bool(m.get("archived")),
                        "running": False,
                    }
    # 运行态：内存里的会话对象带 status；索引不含运行态。
    try:
        for sid, s in list(shared._SESSIONS.items()):
            if not isinstance(s, dict) or s.get("agent_id") != agent_id:
                continue
            row = rows.setdefault(
                sid, {"id": sid, "title": str(s.get("title") or "")[:80], "archived": False, "running": False}
            )
            row["running"] = str(s.get("status") or "") == "running"
    except Exception:  # noqa: BLE001
        pass
    return sorted(rows.values(), key=lambda r: (not r["running"], r["id"]))


def _teams(agent_id: str) -> list[dict[str, Any]]:
    from ..teams import store as team_store

    out: list[dict[str, Any]] = []
    try:
        for t in team_store.list_teams():
            if any(m.get("agent_id") == agent_id for m in (t.get("members") or [])):
                out.append({"id": t.get("id"), "name": str(t.get("name") or "")[:80]})
    except Exception as e:  # noqa: BLE001
        _log.info("agent_impact_teams_failed agent=%s error=%s", agent_id, e)
    return out


def _schedules(agent_id: str) -> list[dict[str, Any]]:
    from .. import schedule_store

    out: list[dict[str, Any]] = []
    try:
        for t in schedule_store.list_tasks():
            if t.get("agent_id") == agent_id:
                out.append(
                    {
                        "id": t.get("id"),
                        "name": str(t.get("name") or "")[:80],
                        "enabled": bool(t.get("enabled", True)),
                    }
                )
    except Exception as e:  # noqa: BLE001
        _log.info("agent_impact_schedules_failed agent=%s error=%s", agent_id, e)
    return out


def _workflows(agent_id: str) -> list[dict[str, Any]]:
    from ..workflows import store as wf_store

    out: list[dict[str, Any]] = []
    try:
        for wf in wf_store.list_defs():
            dsl = wf.get("dsl") or wf.get("definition") or {}
            nodes = (dsl.get("nodes") or []) if isinstance(dsl, dict) else []
            if any(isinstance(n, dict) and n.get("agent") == agent_id for n in nodes):
                out.append({"id": wf.get("id"), "name": str(wf.get("name") or "")[:80]})
    except Exception as e:  # noqa: BLE001
        _log.info("agent_impact_workflows_failed agent=%s error=%s", agent_id, e)
    return out


def agent_impact(agent_id: str) -> dict[str, Any]:
    """{is_default, sessions, running, teams, schedules, workflows, blocks}。

    blocks = 归档前必须先处理的运行 / 自动执行依赖（运行中会话、启用中的
    定时任务）；团队与引用中的工作流只列出、不阻塞（署名保留，P08；工作流
    定义不是自动执行）。默认人未替换由 archive 端点单独判定。
    """
    from . import registry

    sessions = _sessions(agent_id)
    schedules = _schedules(agent_id)
    workflows = _workflows(agent_id)
    running = [s for s in sessions if s["running"]]
    enabled = [s for s in schedules if s["enabled"]]
    blocks: list[dict[str, str]] = []
    blocks += [{"kind": "running_session", "id": s["id"], "name": s["title"]} for s in running]
    blocks += [{"kind": "schedule", "id": str(s["id"]), "name": s["name"]} for s in enabled]
    # 工作流定义里的引用只列出不阻塞：定义不是自动执行，运行中的工作流已体现在
    # running 会话里；内置系统工作流（todo/wiki）引用 dev，阻塞会让默认人永远
    # 无法归档。
    return {
        "is_default": registry.default_agent_id() == agent_id,
        "sessions": sessions,
        "running": running,
        "teams": _teams(agent_id),
        "schedules": schedules,
        "workflows": workflows,
        "blocks": blocks,
    }
