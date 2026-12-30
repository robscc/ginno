"""The WebSocket endpoint + its receive loop (batch 4-2 split of
``session_ws``).

The loop module OWNS ``ws.receive_text()`` — the single message pump.
Branch handlers receive the parsed ``msg`` plus the :class:`WsConn` bundle
and can no longer touch the socket's receive side, so no branch can stall
or steal frames from another. Lightweight stateless branches (probes,
pings, mod UI forwarding) stay inline; stateful families live in
:mod:`.invoke` / :mod:`.steer` / :mod:`.control`.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .... import jsonx as json
from ....server_shared import _RUNNING_TURNS, _ev, _log, live_turn_meta
from ..reasoning_summary import active_summaries, active_summary
from .control import (
    handle_plan_cancel,
    handle_plan_confirm,
    handle_retry_from_checkpoint,
    handle_stop,
)
from .closing import close_connection
from .handshake import WsConn, open_connection
from .btw import handle_btw, handle_btw_cancel
from .invoke import handle_invoke
from .steer import (
    handle_permission_response,
    handle_steer,
    handle_steer_recall,
    handle_user_answer,
)

router = APIRouter()

#: 单条入站 WS 文本帧上限（字节）。uvicorn 默认 ws_max_size=16MB，超限直接
#: 1009 断连（侦察 2026-11-22 实测：17MB 帧 → MESSAGE_TOO_BIG，前端只见
#: 断连重连、无任何提示）。在协议层先以 1MB 拒超大文本并回 error 事件
#: （连接保持打开），把「静默接受 / 协议断连」都变成明确报错。
#: ⚠️ 与 apps/web/src/lib/limits.ts 的 MAX_SEND_TEXT_BYTES 同值，改要同步。
MAX_INBOUND_TEXT_BYTES = 1_048_576


@router.websocket("/api/ws/sessions/{session_id}")
async def session_ws(ws: WebSocket, session_id: str) -> None:
    conn = await open_connection(ws, session_id)
    if conn is None:
        return
    try:
        await run_receive_loop(conn)
    except WebSocketDisconnect:
        return
    finally:
        close_connection(ws, session_id, conn)


async def run_receive_loop(conn: WsConn) -> None:
    ws = conn.ws
    session_id = conn.session_id
    while True:
        raw = await ws.receive_text()
        if len(raw.encode("utf-8", "surrogatepass")) > MAX_INBOUND_TEXT_BYTES:
            await ws.send_text(
                _ev(
                    "error",
                    {
                        "message": (
                            "text frame exceeds "
                            f"{MAX_INBOUND_TEXT_BYTES // 1024 // 1024}MB limit"
                        ),
                        "i18n_key": "stream.error_text_too_long",
                        "params": {
                            "limit": MAX_INBOUND_TEXT_BYTES // 1024 // 1024
                        },
                    },
                )
            )
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            msg = None
        if not isinstance(msg, dict):
            await ws.send_text(
                _ev(
                    "error",
                    {"message": "invalid JSON", "i18n_key": "stream.error_invalid_json"},
                )
            )
            continue

        kind = msg.get("type")
        # A failed broadcast can prune this socket before transport close finishes.
        # Transport pings carry no session data. A subscriber can still drain
        # already published receipts while the runtime rebuilds its session.
        if kind != "ping" and not conn.is_current():
            from ....server_shared import _SESSIONS, _close_dropped_socket
            from ....session_meta import _find_meta
            from .handshake import unknown_session_frame

            # Preserve the deleted-session response for an unaccepted invoke.
            if kind == "invoke" and session_id not in _SESSIONS and _find_meta(session_id) is None:
                await ws.send_text(unknown_session_frame(session_id, turn_id=msg.get("turn_id")))
            else:
                await _close_dropped_socket(ws)
            return
        if kind == "invoke":
            await handle_invoke(conn, msg)
        elif kind == "btw":
            # 运行中侧问（side-question-design.md）：只读旁路回合，不是 turn。
            await handle_btw(conn, msg)
        elif kind == "btw.cancel":
            await handle_btw_cancel(conn, msg)
        elif kind == "steer.recall":
            await handle_steer_recall(conn, msg)
        elif kind == "steer":
            await handle_steer(conn, msg)
        elif kind == "permission_response":
            await handle_permission_response(conn, msg)
        elif kind == "user_answer":
            await handle_user_answer(conn, msg)
        elif kind == "subagent.plan.confirm":
            await handle_plan_confirm(conn, msg)
        elif kind == "subagent.plan.cancel":
            await handle_plan_cancel(conn, msg)
        elif kind == "stop":
            await handle_stop(conn, msg)
        elif kind == "turn_state":
            # Post-reconnect probe (frontend ChatStream): is a turn still
            # streaming (or parked at an interrupt) for this session? If
            # not, the client reconciles against /history instead of
            # waiting on a stream that will never resume. The active phase
            # also covers background /compact, which has no running turn.
            from ....server_shared import _COMPACTING

            activity = []
            if msg.get("include_context_activity") is True:
                from .... import context_activity

                activity = await asyncio.to_thread(
                    context_activity.history, conn.session.get("project_slug") or "default", session_id, [],
                )
            compaction = _COMPACTING.get(session_id)
            from .... import cua_wait

            wait = cua_wait.waiting.get(session_id) if cua_wait.parked(session_id) else None
            turn_id = _RUNNING_TURNS.get(session_id, wait.turn if wait else "")
            summaries = (
                active_summaries(session_id, turn_id)
                if msg.get("include_reasoning_summaries", True) else []
            )
            try:
                _running = session_id in _RUNNING_TURNS or wait is not None
                # 中途接入的客户端（强制刷新 / 晚打开子代理会话）没有收到本轮
                # 开头的事件：把进行中 turn 的权威计量随探针下发，前端以此预置
                # turn-meta，再在基数上继续累加（2026-12-19 子代理「1m42s·3次」）。
                _meta = live_turn_meta(session_id) if _running else None
                await ws.send_text(
                    _ev(
                        "turn.state",
                        {
                            "running": _running,
                            "turn_id": turn_id,
                            **({"turn_meta": _meta} if _meta else {}),
                            "compacting": compaction is not None,
                            **({
                                "compaction_stage": compaction["stage"],
                                "compaction_started_at": compaction.get("started_at"),
                                **({
                                    "compaction_estimated_summary_s": compaction["estimated_summary_s"],
                                    "compaction_summary_started_at": compaction["summary_started_at"],
                                } if "estimated_summary_s" in compaction else {}),
                            } if compaction else {}),
                            **({"reasoning_summaries": summaries} if summaries else {}),
                            **({"activity": activity} if activity else {}),
                        },
                    )
                )
            except Exception:
                return  # socket died between recv and send
        elif kind == "reasoning_summary_state":
            request_id = msg.get("requestId")
            if isinstance(request_id, str):
                turn_id = _RUNNING_TURNS.get(session_id, "")
                summary = active_summary(session_id, turn_id, request_id)
                if summary:
                    try:
                        await ws.send_text(_ev("reasoning.summary", {
                            "frame_session": session_id, "summary": summary, "recovery": True,
                        }, turn_id))
                    except Exception:
                        return
        elif kind == "mod.ui.press":
            # Mod band button (design §7.2): forward to the mods channel;
            # the broker validates the generation against its current
            # drawing and routes to the owning mod's runner. Disconnected
            # → silent no-op (a press on a dead band is not an error).
            _action_id = msg.get("actionId")
            if isinstance(_action_id, str) and _action_id:
                from ....mods.channel import get_channel

                try:
                    await get_channel().notify(
                        "ui.press",
                        {
                            "generation": int(msg.get("generation") or 0),
                            "actionId": _action_id,
                        },
                        session=session_id,
                    )
                except Exception as e:  # noqa: BLE001 — mods are additive
                    _log.debug("mod.ui.press dropped session=%s: %s", session_id, e)
        elif kind == "mod.ui.answer":
            # $.ui.ask 的回答(claude-code-mods-design.md §7.3):前端在
            # ModAskCard 上作答后回传,这里转发给 broker resolve 对应的
            # ask Promise(id 用 mod.ask args 里的字符串 id,原样回传)。
            # 晚到的 answer 是常态而非异常:broker 断连/60s 超时后 pending
            # 已被扫掉,回 not-found(ok=false)——静默吞掉,不当错误抛。
            _ask_id = msg.get("id")
            if isinstance(_ask_id, str) and _ask_id:
                from ....mods.channel import get_channel
                from ....mods.ops import OpError

                try:
                    await get_channel().call(
                        "broker",
                        "answer",
                        {"id": _ask_id, "value": msg.get("value")},
                        timeout=5.0,
                    )
                except OpError as e:
                    _log.debug("mod.ui.answer rejected session=%s: %s", session_id, e)
                except Exception as e:  # noqa: BLE001 — mods are additive
                    _log.debug("mod.ui.answer dropped session=%s: %s", session_id, e)
        elif kind == "ping":
            try:
                payload = {}
                if msg.get("check_history") is True and session_id not in _RUNNING_TURNS:
                    from ...sessions.history import checkpoint_version

                    try:
                        version = await asyncio.to_thread(checkpoint_version, conn.session["project_slug"], session_id)
                        if version and session_id not in _RUNNING_TURNS:
                            payload["checkpoint"] = version
                    except OSError:
                        _log.debug("heartbeat_stat_failed session=%s", session_id, exc_info=True)
                await ws.send_text(_ev("pong", payload))
            except Exception:
                return  # socket died between recv and send
        elif kind == "client_diag":
            # Client-reported anomaly channel (permanent): the packaged
            # webview has no readable console, so the client reports its
            # own detection (frame-ownership mismatch, stream landing in a
            # foreign turn's bubble) and it lands in sidecar.log where it
            # can actually be read. Rare by construction — see the guard in
            # useChatStreamEngine.
            # Older clients include a message excerpt in detail. Never log the payload.
            diag_kind = msg.get("diag_kind")
            if diag_kind not in ("bubble_turn_mismatch", "frame_owner_mismatch"):
                diag_kind = "other"
            _log.warning("client_diag session=%s kind=%s", session_id, diag_kind)
        elif kind == "retry_from_checkpoint":
            await handle_retry_from_checkpoint(conn, msg)
        else:
            try:
                await ws.send_text(
                    _ev(
                        "error",
                        {
                            "message": f"unknown type: {kind}",
                            "i18n_key": "stream.error_unknown_type",
                            "params": {"type": str(kind)},
                        },
                    )
                )
            except Exception:
                return
