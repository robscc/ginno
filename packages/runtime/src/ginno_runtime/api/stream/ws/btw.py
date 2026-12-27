"""``btw`` / ``btw.cancel`` 入站帧：侧问（docs/design/side-question-design.md）。

侧问不是 turn：不占 ``_TURN_TASKS`` / turn lock，不注册 ``_RUNNING_TURNS``，
不写 checkpoint。可用性由 :func:`side_question.gate` 单点裁决（入口常驻，
仅压缩中 / 远程 / 只读会话 / 已有侧问在跑时拒绝），拒绝一律回
``btw.end{status: "rejected"}``（带 i18n_key），前端在侧问卡 / 提示里落地。
"""

from __future__ import annotations

import asyncio
import uuid

from ....server_shared import _RUNNING_TURNS, _ev, _log, _push_session_event, spawn_bg
from .. import side_question
from .handshake import WsConn

#: 单条侧问文本上限（字符）——旁路问答不是长文入口。
MAX_BTW_CHARS = 4000


async def handle_btw(conn: WsConn, msg: dict) -> None:
    session_id = conn.session_id
    btw_id = str(msg.get("btw_id") or f"btw-{uuid.uuid4().hex[:12]}")
    question = str(msg.get("message") or "").strip()
    if not question:
        await conn.ws.send_text(_ev("btw.end", {
            "btw_id": btw_id, "status": "rejected", "i18n_key": "stream.btw_empty",
        }))
        return
    if len(question) > MAX_BTW_CHARS:
        await conn.ws.send_text(_ev("btw.end", {
            "btw_id": btw_id, "status": "rejected", "i18n_key": "stream.btw_too_long",
            "params": {"limit": MAX_BTW_CHARS},
        }))
        return
    reason = side_question.gate(conn.session, session_id)
    if reason is not None:
        # 拒绝只回给发起的 socket：另一个标签页/窗口不该弹出与己无关的提示。
        await conn.ws.send_text(_ev("btw.end", {
            "btw_id": btw_id, "status": "rejected", "i18n_key": reason, "question": question,
        }))
        return

    main_turn_id = _RUNNING_TURNS.get(session_id, "")
    run = side_question.BtwRun(
        btw_id=btw_id, session_id=session_id, question=question, main_turn_id=main_turn_id
    )
    # 注册在 spawn 之前：同一事件循环内的第二个 btw 帧必须立刻看到它。
    side_question._ACTIVE[session_id] = run
    session = conn.session
    _log.info("btw_start session=%s btw=%s main_turn=%s", session_id, btw_id, main_turn_id)

    async def _job() -> None:
        try:
            await side_question.run_side_question(
                session, session_id, btw_id, question, main_turn_id
            )
        finally:
            side_question._unregister(run)

    run.task = asyncio.get_running_loop().create_task(_job())
    spawn_bg(_keep(run.task))

    # 接受回执广播：所有该会话的 socket 都渲染同一张侧问卡。
    await _push_session_event(session_id, "btw.start", {
        "btw_id": btw_id, "question": question, "main_turn_id": main_turn_id,
    })


async def _keep(task: asyncio.Task) -> None:
    """持有侧问 task 的强引用并取回异常（未被取回的异常会被静默）。"""
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001 — run_side_question 已自兜，这里只兜底
        _log.error("btw_task_dead err=%r", exc)


async def handle_btw_cancel(conn: WsConn, msg: dict) -> None:
    session_id = conn.session_id
    run = side_question.active_btw(session_id)
    if run is None or (msg.get("btw_id") and msg.get("btw_id") != run.btw_id):
        await conn.ws.send_text(_ev("btw.end", {
            "btw_id": str(msg.get("btw_id") or ""), "status": "rejected",
            "i18n_key": "stream.btw_not_running", "question": "",
        }))
        return
    side_question.cancel(session_id)
