"""Public resume entry for parked interrupt turns.

提炼自 ``api/stream/ws.py`` 的 ``_spawn_resume`` 闭包与 ``user_answer`` /
``permission_response`` 分支（dingtalk-connector-design.md §4 F4）：桌面 WebSocket
与外部渠道（钉钉 ChannelAdapter 等）共用同一套停车/恢复协议。

协议要点（与原 ws.py 行为逐字段等价）：
- 停车寄存器在 ``server_shared``：``_PENDING_RESUME``（set）+ ``_PENDING_KIND``（dict）；
- 受理前 **peek 不 pop**：payload 与停车种类不匹配时拒绝，保持停车可答；
- resume 是独立 task：序列化在 ``_turn_lock(session_id)`` 后面（暂停 turn 的
  stream drain 未落 checkpoint 前不得恢复，否则重跑被中断的工具）；
- ``base_config``：桌面 WS 路径传入其捕获的 turn config（行为不变）；外部渠道
  传 ``None``，由本模块按 session 重建（resume 本质是新 turn 段，turn_id 重新生成）。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from contextvars import Context

from ... import server_shared as shared
from ... import session_env
from ...checkpointer import DELEGATED_CHAT_OWNER_TURN
from ...server_shared import (
    _PENDING_KIND,
    _PENDING_RESUME,
    _TURN_STOP,
    _TURN_TASKS,
    _log,
    _push_session_event,
    _turn_lock,
    spawn_bg,
)

# Interrupt kinds whose resume payload is routed through this module.
_QUESTION_KINDS = {"user_question": "user_answer"}
_DECISION_KINDS = ("permission_request", "version_propose")
_CODE_MODE_PENDING = "code_mode_permission"
_APPROVAL_FIELDS = ("runId", "parentToolCallId", "innerCallId", "approvalId")
_approval_receipts: OrderedDict[tuple, str] = OrderedDict()
_stopping_code_mode: set[str] = set()
_approval_expiry: dict[str, asyncio.TimerHandle] = {}


def bind_decision(sid: str, *, replay_to=None) -> str:
    """One ID per ordinary approval/proposal, shared by live peers and reconnects.

    It identifies a UI decision, not an execution turn. A cold restart issues a
    fresh ID so a buffered pre-restart click cannot settle the restored prompt.
    """
    session = shared._SESSIONS.get(sid)
    current = session.get("_decision_id") if session is not None and replay_to is not None else None
    decision_id = current or uuid.uuid4().hex
    if session is not None:
        session["_decision_id"] = decision_id
    peers = (replay_to,) if replay_to is not None else shared._SESSION_WS.get(sid, ())
    for peer in peers:
        # A legacy socket stays bound to its oldest unanswered prompt.
        # A response on another socket must never advance this binding.
        state = getattr(peer, "state", None)
        if state is not None and not hasattr(state, "legacy_decision_id"):
            state.legacy_decision_id = decision_id
    return decision_id


def has_approval_target(value: dict) -> bool:
    return any(key in value for key in _APPROVAL_FIELDS)


def _approval_target(value: dict) -> tuple | None:
    target = tuple(value.get(key) for key in _APPROVAL_FIELDS)
    return target if all(isinstance(part, str) and part for part in target) else None


def permission_request_payload(value: dict) -> dict | None:
    payload = {"tool": value.get("tool"), "args": value.get("args")}
    if isinstance(scope := value.get("browser_scope"), str):
        from ...hooks.prepare import browser_labels

        payload["browserResources"] = list(browser_labels(scope))
    if has_approval_target(value):
        if _approval_target(value) is None:
            return None
        from ...workflows.secret_redact import redact

        payload["args"] = redact(payload["args"])
        payload.update({key: value[key] for key in _APPROVAL_FIELDS})
    return payload


def _pending_interrupt_values(graph, config: dict) -> list:
    checkpointer = getattr(graph, "checkpointer", None)
    read = getattr(checkpointer, "get_pending_interrupt", None)
    if read is None:
        return []
    return [getattr(item, "value", item) for item in read(config) or []]


def _current_approval(graph, config: dict) -> dict | None:
    values = _pending_interrupt_values(graph, config)
    if len(values) == 1 and isinstance(value := values[0], dict):
        if value.get("kind") == "permission_request" and _approval_target(value):
            return value
    return None


def _disarm_approval_expiry(sid: str) -> None:
    if handle := _approval_expiry.pop(sid, None):
        handle.cancel()


def _arm_approval_expiry(slug: str, sid: str, target: dict, deadline: float) -> None:
    # Keep only identifiers while parked. Resolve the current session/graph on wake.
    def on_deadline():
        _approval_expiry.pop(sid, None)
        if session := shared._SESSIONS.get(sid):
            config = {"configurable": {"thread_id": sid, "project_slug": session.get("project_slug") or "default"}}
            spawn_bg(recover_code_mode_approval(session, config, target))
        else:
            from ...code_mode.store import resolve_approval

            spawn_bg(asyncio.to_thread(resolve_approval, slug, sid, target))

    _disarm_approval_expiry(sid)
    _approval_expiry[sid] = asyncio.get_running_loop().call_later(
        max(0, deadline - time.time()), on_deadline, context=Context(),
    )


async def _settle_approval_locked(session: dict, config: dict, response: dict) -> str:
    """Under the turn lock, schedule one continuation for the committed checkpoint."""
    from ...code_mode.store import resolve_approval

    sid = config["configurable"]["thread_id"]
    slug = session.get("project_slug") or "default"
    target = _approval_target(response)
    if target is None:
        return "stale"
    key = (slug, sid, *target)
    if key in _approval_receipts:
        return _approval_receipts[key]
    graph = session.get("graph")
    current = _current_approval(graph, config)

    def stopping():
        stop = _TURN_STOP.get(sid)
        return (sid in _stopping_code_mode or (stop is not None and stop.is_set())
                or shared._SESSIONS.get(sid) is not session or session.get("graph") is not graph)

    if current is None or _approval_target(current) != target or stopping():
        return "stale"
    identifiers = {field: current[field] for field in _APPROVAL_FIELDS}
    state, deadline = await asyncio.to_thread(resolve_approval, slug, sid, {
        **identifiers, "decision": response.get("decision"),
    })
    if stopping() or state == "stale":
        return "stale"
    if state == "waiting":
        assert deadline is not None
        _arm_approval_expiry(slug, sid, identifiers, deadline)
        return state
    _disarm_approval_expiry(sid)
    _approval_receipts[key] = state
    if len(_approval_receipts) > 512:
        _approval_receipts.popitem(last=False)
    _PENDING_RESUME.discard(sid)
    _PENDING_KIND.pop(sid, None)
    # Terminal rows only need to deliver the saved outcome into the graph.
    value = {**identifiers, "decision": state} if state in ("allow", "deny") else identifiers
    _spawn_resume_task(sid, value, config)
    return state


async def resume_code_mode_approval(session: dict, config: dict, response: dict) -> bool:
    decision = response.get("decision")
    target = _approval_target(response)
    if decision not in ("allow", "deny") or target is None:
        return False
    sid = config["configurable"]["thread_id"]
    key = (session.get("project_slug") or "default", sid, *target)
    if key in _approval_receipts:
        return _approval_receipts[key] == decision
    if _approval_target(_current_approval(session.get("graph"), config) or {}) != target:
        return False
    async with _turn_lock(sid):
        return await _settle_approval_locked(session, config, response) == decision


async def recover_code_mode_approval(session: dict, config: dict, pending: dict) -> bool:
    """Suppress resolved cards on reconnect and re-arm the deadline of a live gate."""
    sid = config["configurable"]["thread_id"]
    target = _approval_target(pending)
    if target is None or (session.get("project_slug") or "default", sid, *target) in _approval_receipts:
        # A previously scheduled resume may hold the lock throughout a long host call.
        return True
    async with _turn_lock(sid):
        return await _settle_approval_locked(session, config, pending) != "waiting"


_stopping_questions: set[str] = set()


def spawn_stop_parked_turn(session: dict, session_id: str, turn_id: str) -> None:
    """Revoke a targeted gate while the existing stop-heal retires its checkpoint."""
    from . import _stop_parked_turn

    from ... import cua_wait

    cua_wait.waiting.pop(session_id, None)
    session_env.end_turn_env(session_env.active_turn_env(session_id))

    config = {"configurable": {"thread_id": session_id}}
    try:
        current = _current_approval(session.get("graph"), config)
    except Exception:
        _log.exception("stop_interrupt_read_failed session=%s", session_id)
        current = None
    if current is None:
        _stopping_questions.add(session_id)

        async def stop_ordinary() -> None:
            try:
                await _stop_parked_turn(session, session_id, turn_id)
            finally:
                _stopping_questions.discard(session_id)

        spawn_bg(stop_ordinary())
        return

    _stopping_code_mode.add(session_id)

    async def stop_targeted() -> None:
        try:
            await _stop_parked_turn(session, session_id, turn_id)
        finally:
            _stopping_code_mode.discard(session_id)

    spawn_bg(stop_targeted())


def _parked_user_question(session: dict, session_id: str) -> dict | None:
    """checkpointer 事实源:该 session 是否停在 ask_user 中断上。

    与 ws_open 的重发路径同源(get_pending_interrupt)。不用内存守卫
    (_PENDING_RESUME):守卫是进程内状态,重连/重启竞态下与 checkpointer
    脱节(2026-10-22 f5af1e9 实录:守卫为空但中断明确 parked,回答被静默
    丢弃,session 卡死)。无活任务的 parked turn 才算数——刚被回答、resume
    任务已在跑的窗口由调用方的任务检查排除。抽自 ws/steer.py(零复制:
    ws 分支与 relay_answer 工具同源调用,见 resume_question)。
    """
    try:
        graph = session.get("graph") if isinstance(session, dict) else None
        if graph is None or graph.checkpointer is None:
            return None
        pending = graph.checkpointer.get_pending_interrupt(
            {"configurable": {"thread_id": session_id}}
        )
    except Exception:
        return None
    for intr in pending or []:
        value = getattr(intr, "value", None) or intr
        if isinstance(value, dict) and value.get("kind") == "user_question":
            return value
    return None


async def resume_question(
    session_id: str,
    answer: str = "",
    option_index: int | None = None,
    skip: bool = False,
    *,
    multi: bool = False,
    answers: list[dict] | None = None,
    base_config: dict | None = None,
    arm_from_checkpoint: bool = False,
    session: dict | None = None,
    answered_by: str = "user",
    relayed_by: str | None = None,
    expected_qid: str = "",
    relay_closed: str = "",
    question_id: str | None = None,
) -> bool:
    """user_question 的统一 resume 段（relay-question 设计 ⑤，零复制抽取）。

    三路同源调用：

    - 桌面 WS ``user_answer``（ws/steer.handle_user_answer）；
    - steer 即答（ws/steer.handle_steer 的 parked-question 分支——该路
      径守卫可能丢，传 ``arm_from_checkpoint=True`` + ``session``）；
    - worker 中断透传 ``relay_answer``（worker_bus.relay）。

    成功受理（check-and-pop 通过）后统一调 ``worker_bus.relay.
    note_session_resumed`` 即销 pending_relay 登记条目、写墓碑——保证
    任何一路 resume 之后，晚到的另一路 relay 必然命中墓碑（幂等零影响）。
    """
    from ...worker_bus import relay

    sess = session if session is not None else shared._SESSIONS.get(session_id)
    parked = _parked_user_question(sess, session_id) if sess is not None else None
    if session_id in _stopping_questions:
        return False
    needs_arm = arm_from_checkpoint and session_id not in _PENDING_RESUME
    if expected_qid and (not parked or parked.get("qid") != expected_qid):
        return False
    if question_id is not None and (not parked or question_id != parked.get("id")):
        return False
    if relayed_by and relayed_by not in (relay.find_pending(expected_qid) or {}).get("subscribers", []):
        return False
    if parked and answered_by != "worker_sync" and not parked.get("desktop_confirmation"):
        from ...worker_bus.question_sync import closed_rows

        closed = closed_rows(session_id, parked)
        if closed is None:
            return False  # The source already settled the entire replica.
        if closed:
            if not multi and not skip:
                return False
            answers = [{"skip": True} if i in closed else row for i, row in enumerate(answers or [])]
    if parked and parked.get("desktop_confirmation"):
        local = ((base_config or {}).get("configurable") or {}).get(DELEGATED_CHAT_OWNER_TURN) is True
        if not local or not question_id or question_id != parked.get("id") or multi:
            return False
        if not skip and (type(option_index) is not int or option_index not in (0, 1)):
            return False
    if needs_arm and parked is not None:
        if (task := _TURN_TASKS.get(session_id)) and not task.done():
            return False
        if expected_qid:
            # An accepted resume can still be draining the old checkpoint.
            if session_id in shared._RUNNING_TURNS:
                return False
        _PENDING_RESUME.add(session_id)
        _PENDING_KIND[session_id] = "user_question"
    value: dict = {"kind": "user_answer"}
    if multi:
        value["multi"] = True
        value["answers"] = [
            a for a in (answers or []) if isinstance(a, dict)
        ] or [{"answer": "", "option_index": None, "skip": True}]
    else:
        value.update(
            {
                "answer": str(answer or ""),
                "option_index": option_index,
                "skip": bool(skip),
            }
        )
    if answered_by == "worker_sync" and expected_qid:
        value["worker_sync"] = True
        if relay_closed:
            value["relay_closed"] = relay_closed
    ok = resume_pending_interrupt(session_id, value, base_config=base_config)
    if ok:
        # Close the original relay registration before returning the receipt.
        try:
            if answered_by != "worker_sync" and parked:
                relay.note_session_resumed(
                    session_id, answered_by, value, qid=str(parked.get("qid") or ""),
                )
        except Exception:
            _log.exception("relay_note_resumed_failed session=%s", session_id)
    return ok


def _payload_matches(pending_kind: str | None, resume_value: dict) -> bool:
    """peek-only validation: never pop on a mismatch (stale msg stays answerable)."""
    if has_approval_target(resume_value) or "cua_receipt" in resume_value:
        return False
    if pending_kind == "user_question":
        return resume_value.get("kind") == "user_answer"
    if pending_kind in _DECISION_KINDS:
        return "decision" in resume_value
    return False


def _rebuild_config(session: dict) -> dict:
    """External-channel resume has no captured turn config; rebuild one.

    Mirrors the headless protocol in api/sessions.py ``_run_goal_turn`` /
    cli.py (thread_id + project_slug + agent_id + fresh turn_id).
    """
    from ..sessions import _first_agent_id

    return {
        "configurable": {
            "thread_id": session["session_id"],
            "project_slug": session.get("project_slug") or "default",
            "agent_id": session.get("agent_id") or _first_agent_id(),
            "turn_id": uuid.uuid4().hex,
            "usage_source": "channel_resume",
        }
    }


def resume_pending_interrupt(
    session_id: str, resume_value: dict, *, base_config: dict | None = None
) -> bool:
    """Resume a parked interrupt turn from ANY channel. Returns True if accepted.

    Callers:
    - desktop WS receive loop (``api/stream/ws.py``) passes its captured config;
    - external channel adapters (``ginno_runtime.channels``) pass ``None``.
    """
    if session_id not in _PENDING_RESUME:
        # 静默拒绝曾让 parked 会话的卡死无法排障(2026-10-22 f5af1e9 实录),
        # 拒绝必须留痕。id() 用于定位「同名不同对象」的身份分裂。
        _log.warning(
            "resume_rejected session=%s reason=no_pending_resume set_id=%d size=%d",
            session_id,
            id(_PENDING_RESUME),
            len(_PENDING_RESUME),
        )
        return False
    pending_kind = _PENDING_KIND.get(session_id)
    if not _payload_matches(pending_kind, resume_value):
        _log.warning(
            "resume_rejected session=%s reason=kind_mismatch pending_kind=%r value_kind=%r",
            session_id,
            pending_kind,
            (resume_value or {}).get("kind"),
        )
        return False
    # Accept: clear the park BEFORE spawning so a second answer is rejected.
    _PENDING_RESUME.discard(session_id)
    _PENDING_KIND.pop(session_id, None)
    if pending_kind in _DECISION_KINDS and (session := shared._SESSIONS.get(session_id)) is not None:
        session.pop("_decision_id", None)
    _spawn_resume_task(session_id, resume_value, base_config)
    return True


def _spawn_resume_task(session_id: str, resume_value: dict, base_config: dict | None) -> None:
    """Spawn the resume as its own task — logic lifted verbatim from ws.py's
    ``_spawn_resume`` closure (lock serialization, stop-event capture, goal
    driver restart, subagent settle hook)."""
    from ..sessions import _first_agent_id, _start_goal_driver
    from .turn import _run_resume

    session = shared._SESSIONS.get(session_id)
    if session is None:
        _log.error("resume_no_session session=%s", session_id)
        return
    config = base_config if base_config is not None else _rebuild_config(session)
    resume_agent = session.get("agent_id") or _first_agent_id()
    resume_config = {
        **config,
        "configurable": {**config["configurable"], "agent_id": resume_agent},
    }
    # Every accepted interrupt continues its original visible turn. The
    # execution ID remains separate, as for retries and code-mode approvals.
    # After a runtime restart the handshake may only know an empty turn ID.
    if ui_turn_id := shared._RUNNING_TURNS.get(session_id):
        resume_config["configurable"]["_ui_turn_id"] = ui_turn_id
    _TURN_STOP.setdefault(session_id, asyncio.Event())
    _resume_stop_evt = _TURN_STOP.get(session_id)
    private_env = session_env.active_turn_env(session_id)

    async def _resume_job(_cfg=resume_config, _val=resume_value) -> None:
        stopping = False
        try:
            # Serialize behind _turn_lock: the paused turn's task may still be
            # draining its stream generator; resuming before the suspension
            # checkpoint lands would re-run the interrupted tool from scratch.
            async with _turn_lock(session_id):
                if "cua_receipt" in _val:
                    from ... import cua_wait

                    wait = cua_wait.waiting.get(session_id)
                    if (not wait or wait.receipt != _val["cua_receipt"] or not wait.attached()
                            or shared._SESSIONS.get(session_id) is not session or _resume_stop_evt.is_set()
                            or _pending_interrupt_values(session["graph"], _cfg) != [{"kind": cua_wait.KIND, "token": wait.token}]):
                        stopping = True
                        tid = shared._RUNNING_TURNS.pop(session_id, "")
                        spawn_stop_parked_turn(session, session_id, tid)
                        return
                if target := _cfg["configurable"].get("_relay_target"):
                    # Scheduling released the lock. Never continue a replacement
                    # question (or an approval) if the graph changed in between.
                    live = _parked_user_question(session, session_id)
                    if (shared._SESSIONS.get(session_id) is not session or not live
                            or live.get("desktop_confirmation") or (live.get("qid"), live.get("id")) != target):
                        stopping = True
                        return
                if has_approval_target(_val):
                    current = _current_approval(session.get("graph"), _cfg)
                    if current is None or _approval_target(current) != _approval_target(_val):
                        return
                    if session_id in _stopping_code_mode:
                        stopping = True
                        return
                    if _resume_stop_evt and _resume_stop_evt.is_set():
                        stopping = True
                        turn_id = shared._RUNNING_TURNS.pop(session_id, "")
                        spawn_stop_parked_turn(session, session_id, turn_id)
                        return
                elif "decision" in _val and _current_approval(session.get("graph"), _cfg) is not None:
                    # Ordinary prompts can be published while the previous
                    # checkpoint is still visible. Inspect only after drain.
                    _PENDING_RESUME.add(session_id)
                    _PENDING_KIND[session_id] = _CODE_MODE_PENDING
                    return
                # Resume has no fresh turn.start. Notify all windows once the
                # interrupt has been accepted, even if the next reply takes minutes.
                spawn_bg(shared.push_activity_hint(session_id, "session.resumed"))
                with session_env.use_turn_env(private_env):
                    await _run_resume(None, session["graph"], _cfg, _val)
            _start_goal_driver(session_id)  # success path only
        except Exception as e:
            _log.exception("resume_error session=%s", session_id)
            from .engine import turn_error_fields

            await _push_session_event(session_id, "error", turn_error_fields(e))
        finally:
            if _TURN_TASKS.get(session_id) is asyncio.current_task():
                if session_id not in _PENDING_RESUME:
                    session_env.end_turn_env(private_env)
                _TURN_TASKS.pop(session_id, None)
                if _TURN_STOP.get(session_id) is _resume_stop_evt:
                    _TURN_STOP.pop(session_id, None)
            # The parked stop-heal owns settlement when Stop won the lock.
            if not stopping and session_id not in _PENDING_RESUME:
                try:
                    from ...subagent_scheduler import on_turn_settled

                    spawn_bg(
                        on_turn_settled(
                            session_id,
                            _resume_stop_evt,
                            str((_cfg.get("configurable") or {}).get("turn_id") or ""),
                        )
                    )
                except Exception:
                    _log.exception("subagent_settle_hook_failed session=%s", session_id)
                # AgentTeam：用户代答后跑完的**真正结果**必须回主会话
                # （backlog P0-7 后半）。此前 resume 路径无任何 team 钩子，
                # 成员撞卡后代答跑出的产出永不回帖。turn_id 去重防双回帖。
                try:
                    from ...teams.lifecycle import spawn_settled as _team_settled

                    _team_settled(
                        session_id,
                        str((_cfg.get("configurable") or {}).get("turn_id") or ""),
                    )
                except Exception:
                    _log.exception("team_settle_hook_failed session=%s", session_id)

    task = asyncio.create_task(_resume_job())
    _TURN_TASKS[session_id] = task
    task.add_done_callback(
        lambda t: _TURN_TASKS.pop(session_id, None)
        if _TURN_TASKS.get(session_id) is t
        else None
    )
