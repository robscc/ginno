"""Team topic + @delivery endpoints (split out of ``api/teams.py``).

Pure structural move: every route, response shape and status code is verbatim
from the former tail of ``api/teams.py``. ``api.teams`` includes this router
after its own routes (the original file order) and re-exports the endpoint
functions, so the historical module namespace and the OpenAPI contract are
unchanged.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..lang import t
from ..server_shared import _log
from ..teams import deliver as team_deliver
from ..teams import status as team_status
from ..teams import store as team_store
from .teams_views import (
    DeliverRequest,
    TopicCreateRequest,
    _broadcast,
    _topic_with_deliveries,
)

router = APIRouter()


def _topic_or_none(team_id: str, topic_id: str) -> dict | None:
    from ..teams import topics as _team_topics

    team = team_store.get_team(team_id)
    if team is None:
        return None
    return next((tp for tp in _team_topics.topics_view(team) if tp.get("topic_id") == topic_id), None)


def _topic_payload(team_id: str, topic_id: str) -> dict | None:
    """话题 + 预算 + 逐人回执摘要（前端话题条 / 回执面板共用）。"""
    from ..teams import topics as _team_topics

    tp = _topic_or_none(team_id, topic_id)
    if tp is None:
        return None
    team = team_store.get_team(team_id)
    if team is None:
        return None
    return _topic_with_deliveries(team, tp)


@router.get("/api/teams/{team_id}/topics")
async def list_topics_endpoint(team_id: str) -> dict:
    from ..teams import topics as _team_topics

    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "topics": [_topic_payload(team_id, tp["topic_id"]) for tp in _team_topics.topics_view(team)]}


@router.post("/api/teams/{team_id}/topics")
async def create_topic_endpoint(team_id: str, req: TopicCreateRequest) -> dict:
    """新话题：独立公共流（空上下文，只带团队共享信息）。成员会话按需创建。"""
    from .sessions import CreateSessionRequest, create_session  # lazy: cycle
    from ..teams import topics as _team_topics

    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}
    title = (req.title or "").strip()
    if not title:
        return JSONResponse(status_code=422, content={
            "ok": False, "code": "INVALID_TITLE", "field": "title", "retryable": False,
            "error": t("Topic title cannot be empty", "话题标题不能为空")})
    main_sid = (req.main_session_id or "").strip()
    if not main_sid:
        resp = await create_session(CreateSessionRequest(
            project_slug=str(team.get("project_slug") or "default"),
            title=f"👥 {team.get('name') or ''} / {title}"[:80],
            type="team",
            workspace="",
        ))
        if not resp.get("ok"):
            return {"ok": False, "error": str(resp.get("error") or t("Failed to create the topic stream", "话题公共流创建失败"))}
        main_sid = str(resp["id"])
    tp = _team_topics.create_topic(team_id, title, main_sid)
    if tp is None:
        try:
            from .sessions import delete_session

            await delete_session(main_sid, force=True)
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse(status_code=422, content={
            "ok": False, "code": "TOPIC_LIMIT", "retryable": False,
            "error": t("A team can have at most 20 topics", "一个团队最多 20 个话题")})
    _log.info("team_topic_created team=%s topic=%s main=%s", team_id, tp["topic_id"], main_sid)
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, tp["topic_id"])}


@router.patch("/api/teams/{team_id}/topics/{topic_id}")
async def patch_topic_endpoint(team_id: str, topic_id: str, data: dict) -> dict:
    """改标题 / 挂载目录。``mounts=[{folder, instance_ids}]``：目录必须是团队已授权
    的上下文目录，且必须明确写给本团队在编实例——对该成员在**本话题**已登记的
    会话（含已建的）立即生效，撤销同样即时收紧；不跨话题、不跨成员。"""
    from ..teams import topics as _team_topics

    if _topic_or_none(team_id, topic_id) is None:
        return {"ok": False, "error": "not found", "code": "UNKNOWN_TOPIC"}
    if "mounts" in (data or {}):
        r = _team_topics.set_topic_mounts(team_id, topic_id, list(data.get("mounts") or []))
        if not r.get("ok"):
            if r.get("reason") == "session_sync_failed":
                # 挂载已落盘但部分成员会话未收紧：500 + 可重试，不当作校验失败。
                return JSONResponse(status_code=500, content={
                    "ok": False, "code": "SESSION_SYNC_FAILED", "reason": r.get("reason"),
                    "retryable": True, "error": r.get("error"),
                    "synced_sessions": r.get("synced_sessions") or [],
                    "failed_sessions": r.get("failed_sessions") or {}})
            return JSONResponse(status_code=422, content={
                "ok": False, "code": "INVALID_MOUNT", "reason": r.get("reason"),
                "retryable": False, "error": r.get("error")})
        synced = list(r.get("synced_sessions") or [])
        if not (data.get("title") or "").strip():
            await _broadcast(team_id)
            return {"ok": True, "topic": _topic_payload(team_id, topic_id),
                    "synced_sessions": synced}
    else:
        synced = []
    tp = _team_topics.patch_topic(team_id, topic_id, data)
    if tp is None:
        return JSONResponse(status_code=422, content={
            "ok": False, "code": "INVALID_TITLE", "field": "title", "retryable": False,
            "error": t("Topic title cannot be empty", "话题标题不能为空")})
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, topic_id),
            "synced_sessions": synced}


@router.delete("/api/teams/{team_id}/topics/{topic_id}")
async def delete_topic_endpoint(team_id: str, topic_id: str) -> dict:
    """删话题：公共流 + 其成员话题会话级联删；成员默认会话与编制不动。"""
    from .sessions import delete_session  # lazy: cycle

    if topic_id == team_store.DEFAULT_TOPIC_ID:
        return JSONResponse(status_code=409, content={
            "ok": False, "code": "DEFAULT_TOPIC", "retryable": False,
            "error": t("The default topic cannot be deleted", "默认话题不可删除")})

    def _fn(data: dict) -> dict | None:
        tps = data.get("topics") or []
        tp = next((x for x in tps if x.get("topic_id") == topic_id), None)
        if tp is None:
            return None
        data["topics"] = [x for x in tps if x.get("topic_id") != topic_id]
        gone = {sid for ms in (tp.get("member_sessions") or {}).values() for sid in (ms.get("sids") or [])}
        for m in data.get("members") or []:
            m["session_ids"] = [x for x in (m.get("session_ids") or []) if x not in gone]
        return {"main": str(tp.get("main_session_id") or "")}

    _data, out = team_store.mutate_team(team_id, _fn)
    if out is None:
        return {"ok": False, "error": "not found", "code": "UNKNOWN_TOPIC"}
    try:
        await delete_session(out["main"], cascade=True, force=True)
    except Exception:  # noqa: BLE001
        _log.exception("team_topic_delete_failed team=%s topic=%s", team_id, topic_id)
    _log.info("team_topic_deleted team=%s topic=%s", team_id, topic_id)
    await _broadcast(team_id)
    return {"ok": True}


@router.post("/api/teams/{team_id}/topics/{topic_id}/stop")
async def stop_topic_endpoint(team_id: str, topic_id: str) -> dict:
    """停止讨论：待派发撤销、在途请求取消、迟到结果只落记录。幂等。"""
    from ..teams import topics as _team_topics

    r = _team_topics.stop_topic(team_id, topic_id)
    if not r.get("ok"):
        return JSONResponse(status_code=404, content={
            "ok": False, "code": "UNKNOWN_TOPIC", "retryable": False, "error": r.get("error")})
    # 待派发撤销：并发闸队列里属于本话题本代的条目直接出队（不再自动激活任何人）。
    cancelled = team_deliver.cancel_queued(team_id, topic_id) if r.get("changed") else 0
    _log.info("team_topic_stop team=%s topic=%s queue_cancelled=%s", team_id, topic_id, cancelled)
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, topic_id), "queue_cancelled": cancelled}


@router.post("/api/teams/{team_id}/topics/{topic_id}/resume")
async def resume_topic_endpoint(team_id: str, topic_id: str) -> dict:
    """续开：新一代 + 重置预算；不重放旧动作。"""
    from ..teams import topics as _team_topics

    r = _team_topics.resume_topic(team_id, topic_id)
    if not r.get("ok"):
        return JSONResponse(status_code=404, content={
            "ok": False, "code": "UNKNOWN_TOPIC", "retryable": False, "error": r.get("error")})
    _log.info("team_topic_resume team=%s topic=%s", team_id, topic_id)
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, topic_id)}


@router.get("/api/teams/{team_id}/topics/{topic_id}/deliveries")
async def list_topic_deliveries_endpoint(team_id: str, topic_id: str) -> dict:
    tp = _topic_payload(team_id, topic_id)
    if tp is None:
        return {"ok": False, "error": "not found", "code": "UNKNOWN_TOPIC"}
    return {"ok": True, "deliveries": tp["deliveries"], "topic": {k: v for k, v in tp.items() if k != "deliveries"}}


@router.post("/api/teams/{team_id}/deliveries/{delivery_id}/retry")
async def retry_delivery_endpoint(team_id: str, delivery_id: str, data: dict | None = None,
                                  client: str = "main") -> dict:
    """用户显式重试一条 failed 投递（P09-03）：新动作键 + ``retry_of`` 关联旧记录。
    body 可带 ``request_id``（客户端每次点击一个 uuid）：同一点击的重放被幂等
    台账合并。非 failed → 拒绝。"""
    from ..teams import topics as _team_topics

    result = await _team_topics.retry_delivery(
        team_id, delivery_id, client=client, request_id=str((data or {}).get("request_id") or ""))
    team_status.refresh_team(team_id, client)
    await _broadcast(team_id, client)
    return result


@router.post("/api/teams/{team_id}/deliver")
async def deliver_endpoint(team_id: str, req: DeliverRequest, client: str = "main") -> dict:
    """投递一条消息给成员。返回三态回执（§5.3.3）。

    ``receipt``：``delivered``（有证据）/ ``stalled``（发了但没进 working，
    **不要自动重发**）/ ``failed``（确定没发，含 blocked 原子拒绝 / 话题已停止 /
    预算用尽）。v1.3：带 ``action_key`` 时同键同载荷返回原回执（``replay``），
    同键不同载荷 409 ``IDEMPOTENCY_CONFLICT``。
    """
    from ..teams import topics as _team_topics

    instance_id = (req.instance_id or "").strip()
    if not instance_id:
        agent_id = (req.agent_id or "").strip()
        if not agent_id:
            return {"ok": False, "receipt": "failed", "reason": "no_target",
                    "error": t("instance_id or agent_id is required", "需要 instance_id 或 agent_id")}
        target = team_store.member_of_agent(team_id, agent_id)
        if target is None:
            return {"ok": False, "receipt": "failed", "reason": "not_a_member",
                    "error": t(f"\"{agent_id}\" is not a member of this team",
                               f"「{agent_id}」不是本团队成员")}
        instance_id = str(target.get("instance_id"))

    topic_id = (req.topic_id or "").strip() or team_store.DEFAULT_TOPIC_ID
    if _topic_or_none(team_id, topic_id) is None:
        return JSONResponse(status_code=404, content={
            "ok": False, "receipt": "failed", "code": "UNKNOWN_TOPIC", "retryable": False,
            "error": t("Unknown topic", "话题不存在")})
    action_key = (req.action_key or "").strip() or f"api:{uuid.uuid4().hex[:12]}"
    result = await _team_topics.deliver_tracked(
        team_id, topic_id, instance_id, req.text, action_key=action_key, client=client,
    )
    if result.get("reason") == "idempotency_conflict":
        return JSONResponse(status_code=409, content={
            **result, "ok": False, "code": "IDEMPOTENCY_CONFLICT", "retryable": False})
    # 预算触顶 / 停止都会改话题状态 → 无论回执如何都回流一次（面板显示原因与续开）。
    team_status.refresh_team(team_id, client)
    await _broadcast(team_id, client)
    return result
