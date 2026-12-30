"""Connection opening: delegation gate, session resolution, accept,
file watcher, pending-interrupt re-emit — everything that must happen
before the receive loop can safely start.

Split out of ``session_ws`` (batch 4-2, structural only — no behavior
change). Produces the :class:`WsConn` bundle (session, config, watcher,
send lock) consumed by the loop/handler modules, so connection-scoped
state has exactly one owner. Returns ``None`` when the connection was
fully handled (delegation replay pump / unknown session): the caller
simply returns — no teardown is owed, exactly like the pre-split early
returns that lived before the endpoint's ``try:``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from fastapi import WebSocket

from .... import files as files_mod
from .... import vibe_island as _vibe_island
from ....checkpointer import DELEGATED_CHAT_OWNER_TURN
from ....delegated_chat.runtime import desktop_origin
from ....server_shared import (
    _PENDING_KIND,
    _PENDING_RESUME,
    _RUNNING_TURNS,
    _SESSION_WS,
    _SESSIONS,
    _TURN_TASKS,
    _close_dropped_socket,
    _try_send,
    _ev,
    _log,
    _turn_lock,
)
from ...sessions import _ensure_session, _start_goal_driver
from ..resume import (
    _CODE_MODE_PENDING,
    _stopping_questions,
    bind_decision,
    has_approval_target,
    permission_request_payload,
    recover_code_mode_approval,
    resume_pending_interrupt,
)


@dataclass
class WsConn:
    """Connection-scoped state shared by the loop/handler modules.

    Owns the file-watcher task (armed in :func:`open_connection`, torn
    down in :mod:`.closing`) — the former ``_ws_lock`` / ``_watch_stop`` /
    ``_watcher_task`` locals that used to span ~1200 lines of one function.
    """

    ws: WebSocket
    session_id: str
    session: dict
    config: dict
    send_lock: asyncio.Lock
    watch_stop: asyncio.Event
    watcher_task: "asyncio.Task[None]"

    def is_current(self) -> bool:
        return _SESSIONS.get(self.session_id) is self.session and any(
            peer is self.ws for peer in _SESSION_WS.get(self.session_id, ())
        )

    def config_for_resume(self) -> dict:
        return {**self.config, "configurable": {
            **self.config["configurable"],
            DELEGATED_CHAT_OWNER_TURN: desktop_origin(self.ws.headers.get("origin")),
        }}

    def spawn_resume(self, resume_value: dict) -> None:
        resume_pending_interrupt(self.session_id, resume_value, base_config=self.config_for_resume())


def unknown_session_frame(session_id: str, *, turn_id: str | None = None, missing: bool = True) -> str:
    return _ev(
        "error",
        {
            "message": f"unknown session: {session_id}",
            "i18n_key": "stream.error_unknown_session",
            "params": {"id": session_id},
            **({"code": "session_not_found", "frame_session": session_id} if missing else {}),
        },
        turn_id,
    )


async def open_connection(ws: WebSocket, session_id: str) -> WsConn | None:
    # Delegation 子会话是静态回放档案（external-agents-design.md §9）——
    # 无 graph、无 model，不接受 turn；否则 _ensure_session 会在深处的
    # model 解析上炸出一个莫名其妙的错。明确拒绝 + 提示回放只读。
    from ....session_meta import _find_meta

    _del_meta, _ = _find_meta(session_id) or ({}, None)
    if isinstance(_del_meta, dict) and _del_meta.get("type") == "delegation":
        # 回放会话：接受连接但保持打开——发错误后立刻 close 会触发前端
        # WS 自动重连风暴（每次重连又收到错误，2026-10-04 真机事故）。
        # 静默挂着；仅当客户端真的发来 invoke 时回一条错误，仍不关闭。
        await ws.accept()
        # 静默吞掉一切消息：回放会话 composer 已隐藏，真实调用不存在；而对
        # invoke 回 error 事件会让前端"关连接→重连→自动发消息→又收错误"
        # 循环刷屏（2026-10-05 真机，修复版仍在风暴）。连接保持打开即可。
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return

    session = _ensure_session(session_id)
    if not session:
        await ws.accept()
        # A stored session can fail to rebuild (e.g. the model is unavailable).
        # Only a truly missing session is eligible for a fresh conversation.
        await ws.send_text(unknown_session_frame(session_id, missing=not _del_meta))
        await ws.close()
        return

    await ws.accept()
    if _SESSIONS.get(session_id) is not session:
        await _close_dropped_socket(ws)
        return None
    _log.info("ws_open session=%s agent=%s", session_id, session.get("agent_id"))
    config = {"configurable": {
        "thread_id": session_id, "project_slug": session["project_slug"],
        "mcp_background_enabled": not (session.get("parent_session_id") or _del_meta.get("parent_session_id")),
        "shell_handoff_enabled": not (session.get("parent_session_id") or _del_meta.get("parent_session_id")),
    }}

    # File watcher (docs §7.5): stat the session's registered files every 5s.
    # A changed mtime → preview.invalidate (the UI refreshes if that file is
    # open) + a stale badge on the artifact (cleared on next preview fetch).
    # Sends share _ws_lock so watcher frames never interleave with turn frames.
    _ws_lock = asyncio.Lock()
    _watch_stop = asyncio.Event()

    async def _file_watcher() -> None:
        reg = files_mod.get_registry(session["project_slug"])
        while not _watch_stop.is_set():
            try:
                await asyncio.wait_for(_watch_stop.wait(), timeout=5)
                break  # stop set
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            artifacts_dirty = False
            try:
                for e in reg.list_session(session_id):
                    try:
                        m = Path(e["path"]).stat().st_mtime
                    except OSError:
                        continue
                    if m != e.get("mtime", 0):
                        e["mtime"] = m
                        if not e.get("stale"):
                            reg.mark_stale(e["id"], True)
                            artifacts_dirty = True
                        async with _ws_lock:
                            await ws.send_text(
                                _ev(
                                    "preview.invalidate",
                                    {"file_id": e["id"], "reason": "mtime"},
                                )
                            )
                if artifacts_dirty:
                    async with _ws_lock:
                        await ws.send_text(_ev("artifacts.changed", {}))
            except Exception:
                continue

    conn = WsConn(
        ws=ws,
        session_id=session_id,
        session=session,
        config=config,
        send_lock=_ws_lock,
        watch_stop=_watch_stop,
        watcher_task=asyncio.create_task(_file_watcher()),
    )
    _SESSION_WS.setdefault(session_id, []).append(ws)
    # The endpoint owns cleanup only once open_connection returns the bundle.
    handed_off = False
    try:
        if not await _replay_pending(conn) or not conn.is_current():
            await _close_dropped_socket(ws)
            return None
        _start_goal_driver(session_id)
        handed_off = True
        return conn
    finally:
        if not handed_off:
            from .closing import close_connection

            close_connection(ws, session_id, conn)


async def _replay_pending(conn: WsConn) -> bool:
    ws, session_id, session, config = conn.ws, conn.session_id, conn.session, conn.config
    graph = session["graph"]

    def can_replay() -> bool:
        # An accepted resume owns the old checkpoint until its graph drains.
        task = _TURN_TASKS.get(session_id)
        return (
            conn.is_current()
            and session.get("graph") is graph
            and session_id not in _stopping_questions
            and (session_id in _PENDING_RESUME or not task or task.done())
        )

    # Re-emit any permission interrupt left pending from a previous connection:
    # the graph pauses at permission_node awaiting a resume, so a reconnect or a
    # session switch mid-permission would otherwise orphan the turn (the prompt
    # is gone and there is no way to resume). The payload mirrors the
    # __interrupt__ handling in _run_stream below, so the client's existing
    # permission.request handler applies unchanged.
    try:
        # Read the parked interrupt straight off the checkpointer rather than
        # via graph.aget_state().tasks[].interrupts: that route needs pending
        # writes to be surfaced, and even then misses every interrupt raised
        # inside the tools node (ask_user, workflow_propose_edit) because
        # langgraph commits one extra write-less checkpoint on top of it. See
        # FileCheckpointer.get_pending_interrupt.
        if not can_replay():
            return True
        pending_kind = _PENDING_KIND.get(session_id)
        if pending_kind in ("permission_request", "version_propose"):
            # The live approval card can precede its checkpoint. The active
            # turn releases this lock after the graph finishes parking.
            async with _turn_lock(session_id):
                _pending = (
                    graph.checkpointer.get_pending_interrupt(config)
                    if _PENDING_KIND.get(session_id) == pending_kind and can_replay()
                    else None  # Another socket already answered while we waited.
                )
        else:
            _pending = graph.checkpointer.get_pending_interrupt(config)
        for intr in _pending or []:
            value = getattr(intr, "value", None) or intr
            if not isinstance(value, dict):
                continue
            kind = value.get("kind")
            payload: dict | None = None
            if kind == "cua_request":
                from .... import cua_wait
                from ....cua_access import local_ui
                from ..resume import spawn_stop_parked_turn

                if not local_ui(ws) or session_id in _stopping_questions:
                    continue
                if (job := _TURN_TASKS.get(session_id)) and not job.done():
                    continue
                wait = cua_wait.waiting.get(session_id)
                if not wait or wait.token != value["token"] or not wait.attached():
                    if cua_wait.parked(session_id):
                        cua_wait.cancel(session_id)
                    else:
                        spawn_stop_parked_turn(session, session_id, "")
                elif cua_wait.parked(session_id):
                    if not await _try_send(ws, _ev("permission.request", cua_wait.payload(wait))):
                        return False
                continue
            if kind == "permission_request":
                payload = permission_request_payload(value)
                if payload is not None and has_approval_target(value):
                    if await recover_code_mode_approval(session, config, value):
                        continue
                    kind = _CODE_MODE_PENDING
                event = "permission.request"
            elif kind == "version_propose":
                # A workflow-dev diff proposal pending at disconnect: re-show it
                # so the turn isn't orphaned (same resume channel as permission).
                payload = {
                    "workflow_id": value.get("workflow_id"),
                    "from_version": value.get("from_version"),
                    "diff": value.get("diff"),
                    "rationale": value.get("rationale"),
                }
                event = "version.propose"
            elif kind == "user_question":
                from ....worker_bus.question_sync import reconcile_on_read

                if session_id in _stopping_questions:
                    continue
                await reconcile_on_read(session_id)
                if not can_replay():
                    continue
                current = graph.checkpointer.get_pending_interrupt(config) or []
                if not any(getattr(i, "value", i) == value for i in current):
                    continue
                # An ask_user question parked at disconnect. The payload carries
                # the tool_call id, which is what lets the client MERGE this
                # re-emit into the block it already rebuilt from history instead
                # of showing the question twice.
                payload = {
                    "id": value.get("id"),
                    "qid": value.get("qid"),
                    "question": value.get("question", ""),
                    "header": value.get("header", ""),
                    "options": value.get("options") or [],
                    "allow_free_text": value.get("allow_free_text", True),
                    # 多问题（契约 v2）：中断值里的 questions 原样透传。
                    "multi": bool(value.get("multi")),
                    "questions": value.get("questions") or [],
                }
                event = "user.question"
            if payload is None or not can_replay():
                continue
            # Re-arm the resume guard: after a runtime restart the in-memory
            # flags are gone even though the interrupt persists in the file.
            if kind in ("permission_request", "version_propose"):
                payload["decisionId"] = bind_decision(session_id, replay_to=ws)
            _PENDING_RESUME.add(session_id)
            _PENDING_KIND[session_id] = kind
            _RUNNING_TURNS.setdefault(session_id, "")
            if not await _try_send(ws, _ev(event, payload)):
                return False
            # Another peer may have settled this card while the transport drained.
            if (_PENDING_KIND.get(session_id) != kind or not can_replay()
                    or ("decisionId" in payload and payload["decisionId"] != session.get("_decision_id"))):
                break
            # Vibe Island 重新武装:parked 的 ask_user/审批提醒随旧进程没了
            # (VI 不跨重启恢复 custom 卡片),重连补发同一 Notification 让
            # 刘海重新显示「Needs approval」。同一 approval 重复提醒只是
            # 幂等的状态重设,无副作用。
            _vibe_island.on_turn_event(session_id, event, payload)
    except Exception:
        # introspecting resume state must never stop the socket from opening
        pass
    return True
