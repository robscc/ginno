"""Team-side memory review and private-memory grants (agent-product-review 技术方案 §6 / 产品方案 P06·P08).

    GET  /api/teams/{tid}/memory-candidates                       待确认候选（按实例）
    POST /api/teams/{tid}/memory-candidates/review                {ids, action, target?, confirm?}
    GET  /api/teams/{tid}/private-memory                          各成员实例 / 主会话的私有条目授权
    PUT  /api/teams/{tid}/members/{iid}/private-memory            {entries:[entry_id], confirm:true}
    PUT  /api/teams/{tid}/private-memory                          主会话（同上）

纪律：
* 候选只经 ``review`` 离开文件；接受必须 ``confirm:true``，默认进实例 notes，
  进 ``TEAM.md``（全员可见）必须显式 ``target:"team"``。没有任何自动发布路径。
* 私有条目授权是「指定成员实例 + 所选条目」：只接受该成员所属智能体**现存**
  的条目 id；传空列表即撤销。角色级 ``memory_policy.team_private`` 只是总开关，
  两者同时成立时该会话才读得到这些条目，别的群、别的实例不受影响。
* 团队不存在统一 404。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..memory import team_candidates
from ..memory.scope import grant_ids, grant_map
from ..memory.store import agent_store
from ..teams import store as team_store

router = APIRouter()


def _team(team_id: str) -> dict:
    team = team_store.get_team(team_id)
    if team is None:
        raise HTTPException(status_code=404, detail={"code": "team_not_found", "message": "team not found"})
    return team


def _bad(code: str, message: str, status: int = 400, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _grant_view(team_id: str, label: str, owner_agent_id: str, record: dict | None) -> dict:
    grants = grant_map(record)
    live = {e.id: e.revision for e in agent_store(owner_agent_id).entries()} if owner_agent_id else {}
    # entries = 此刻真正生效的授权（条目现存 **且** 版本与授权时一致）；其余进 stale_entries：
    # 已删除，或条目更新过、旧授权按版本失效（需重新授权）。核验列表反映实际授权情况。
    effective = [i for i in grants if i in live and live[i] == grants[i]]
    return {"scope": label, "agent_id": owner_agent_id, "entries": effective,
            "stale_entries": [i for i in grants if i not in effective],
            "grant_revisions": {i: grants[i] for i in grants if i in live}}


@router.get("/api/teams/{team_id}/memory-candidates")
def get_memory_candidates(team_id: str) -> dict:
    _team(team_id)
    rows = team_candidates.list_candidates(team_id)
    return {"ok": True, "team_id": team_id, "total": len(rows), "candidates": rows}


@router.post("/api/teams/{team_id}/memory-candidates/review")
def review_memory_candidates(team_id: str, data: dict) -> dict:
    _team(team_id)
    body = data if isinstance(data, dict) else {}
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or not ids:
        raise _bad("ids_required", "ids must be a non-empty list of candidate ids", 422)
    if body.get("action") == "accept" and not body.get("confirm"):
        raise _bad("confirm_required", "accepting candidates requires confirm:true")
    result = team_candidates.review_candidates(
        team_id, ids, action=str(body.get("action") or ""), target=str(body.get("target") or "notes"),
        confirm=bool(body.get("confirm")),
    )
    if not result.get("ok"):
        code = str(result.get("error"))
        raise _bad(code, code, 422 if code in ("invalid_action", "invalid_target", "ids_required") else 409,
                   ids=result.get("ids", []))
    return result


def _set_grant(record: dict | None, entries: list, owner_agent_id: str) -> dict:
    if record is None:
        raise _bad("member_not_found", "member instance not found", 404)
    live = {e.id: e.revision for e in agent_store(owner_agent_id).entries()}
    unknown = sorted(set(entries) - set(live))
    if unknown:
        raise _bad("unknown_entries", "entries must be live memory ids of this member's agent", 422, ids=unknown)
    # 授权绑定**内容版本**：记下授权时条目的 revision。条目之后被个人纠正（id 不变、
    # 内容换掉）旧授权即失效——读取时逐条校验 revision，须重新授权才放行新内容。
    return {"private_memory": {"entries": [{"id": i, "revision": live[i]} for i in dict.fromkeys(entries)]}}


@router.put("/api/teams/{team_id}/members/{instance_id}/private-memory")
def set_member_private_memory(team_id: str, instance_id: str, data: dict) -> dict:
    team = _team(team_id)
    body = data if isinstance(data, dict) else {}
    if not body.get("confirm"):
        raise _bad("confirm_required", "granting private memory requires confirm:true")
    entries = body.get("entries")
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        raise _bad("invalid_entries", "entries must be a list of entry ids", 422)
    member = next((m for m in team.get("members") or [] if m.get("instance_id") == instance_id), None)
    if member is None:
        raise _bad("member_not_found", "member instance not found", 404)
    patch = _set_grant(member, entries, str(member.get("agent_id") or ""))
    updated = team_store.patch_member(team_id, instance_id, patch)
    if updated is None:
        raise _bad("grant_save_failed", "could not persist the grant", 500)
    return {"ok": True, "team_id": team_id, "instance_id": instance_id, "granted": list(grant_ids(updated))}


@router.put("/api/teams/{team_id}/private-memory")
def set_main_private_memory(team_id: str, data: dict) -> dict:
    """主会话（用户在团队里直接对话的那条）的授权。传空 ``entries`` 即撤销。"""
    team = _team(team_id)
    body = data if isinstance(data, dict) else {}
    if not body.get("confirm"):
        raise _bad("confirm_required", "granting private memory requires confirm:true")
    entries = body.get("entries")
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        raise _bad("invalid_entries", "entries must be a list of entry ids", 422)
    try:
        from ..session_meta import _resolve_session_meta

        main_agent = str((_resolve_session_meta(str(team.get("main_session_id") or "")) or {}).get("agent_id") or "")
    except Exception:  # noqa: BLE001 — 解析不出主会话归属 → 不允许授权
        main_agent = ""
    if not main_agent:
        raise _bad("main_session_unresolved", "main session has no bound agent to grant from", 409)
    patch = _set_grant(team, entries, main_agent)
    updated = team_store.update_team(team_id, patch)
    if updated is None:
        raise _bad("grant_save_failed", "could not persist the grant", 500)
    return {"ok": True, "team_id": team_id, "granted": grant_ids(updated)}


@router.get("/api/teams/{team_id}/private-memory")
def get_private_memory_grants(team_id: str) -> dict:
    team = _team(team_id)
    views = [
        _grant_view(team_id, f"member:{m.get('instance_id')}", str(m.get("agent_id") or ""), m)
        for m in team.get("members") or []
    ]
    main_agent = ""
    try:
        from ..session_meta import _resolve_session_meta

        main_agent = str((_resolve_session_meta(str(team.get("main_session_id") or "")) or {}).get("agent_id") or "")
    except Exception:  # noqa: BLE001
        main_agent = ""
    views.insert(0, _grant_view(team_id, "main", main_agent, team))
    return {"ok": True, "team_id": team_id, "grants": views,
            "hint": "A grant only takes effect together with the agent's memory_policy.team_private switch."}
