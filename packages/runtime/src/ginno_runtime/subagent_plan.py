"""``/subagent 拆分`` — LLM task decomposition + the user confirmation plan.

P2 contract (docs/subagent-design.md §5.1/§5.2, appendix A.2/A.7/A.8):

* the split form of ``/subagent`` runs ONE decompose call with the session's
  own model (prompt = the A.2 "implementation" template + A.8 output control:
  assistant prefill ``[`` and "no preamble") and STRICTLY validates the JSON
  array — a non-array, an unparsable body, a missing ``goal``/``reason``, or
  more subtasks than the spawn concurrency cap all fail the WHOLE plan (no
  half-built plan is ever shown);
* the validated plan is stored per session (a new split overwrites the old
  unconfirmed one), broadcast as a ``subagent.plan`` WS event to the session's
  sockets, and waits for the user's card action;
* ``subagent.plan.confirm`` spawns every subtask through the EXISTING spawn
  path (``subagent_scheduler.create_subagent``, ``origin="user"``) and answers
  with one summary notice; ``subagent.plan.cancel`` just drops the plan.

Import discipline mirrors the scheduler: light top-level imports only; the
model factory and the scheduler's spawn path are imported lazily.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import AsyncExitStack

from ginno_runtime import jsonx as json

from .lang import t
from .server_shared import _log, _push_session_event
from .subagent_scheduler import max_concurrent

# P3 contract 5 (P2 遗留): these builtin-async commands run OFF the WS receive
# loop (spawn_bg) — the decompose LLM call takes tens of seconds and must not
# block the socket's ping/stop/steer. The invoking socket still gets an
# immediate message.end; the result notice + the subagent.plan broadcast land
# when the job finishes.
BACKGROUND_ASYNC_COMMANDS = frozenset({"subagent", "subagent-split", "compact"})

# Per-session pending plan: {session_id: {plan_id, session_id, task, subtasks,
# created}}. Keyed by SESSION (not plan_id) so a second ``/subagent 拆分``
# before confirmation simply overwrites the old plan (P2 contract 3);
# confirm/cancel address it with the shown plan_id.
_PENDING_PLANS: dict[str, dict] = {}

# Decompose prompt — appendix A.2 (implementation template) as the skeleton,
# with A.7's per-subtask 委派理由 (``reason``) added and A.8's output control
# as the closing line. The assistant prefill "[" lives in ``decompose_task``.
_DECOMPOSE_SYSTEM_EN = """You are a task decomposer. Given an engineering task, output a plan of parallel subtasks.

Process:
1. Key analysis (do it exactly once): break the task's key aspects and risks down with a multi-level list
2. Subtask division: every subtask must be —
   - independently completable and individually acceptable (clear completion criteria)
   - conflict-free with the others on files/resources (safe to run concurrently); conflicting ones must be chained into a dependency note instead
   - right-sized: expect 5-30 minutes of work per subtask; merge smaller ones, split bigger ones
3. For each subtask write: agent_type (required, selected from the type registry), goal (a self-contained full description — the subagent cannot see this conversation, the goal must be executable on its own),
   constraints (boundaries it must not touch), acceptance (acceptance criteria), reason (delegation rationale:
   why it suits independent delegation, e.g. "pure read-only research, completable in an independent context";
   if the rationale is "it needs details from this conversation", the task should not be delegated — leave it out)

Every subtask must include a non-empty agent_type from the registry.
Output a JSON array with no preamble or explanation."""

_DECOMPOSE_SYSTEM = """你是任务拆解器。输入一个工程任务，输出并行子任务方案。

流程：
1. 关键分析（只做一次）：用多级列表拆解任务的关键方面与风险
2. 子任务划分：每个子任务必须是——
   - 可独立完成、可单独验收（有明确的完成判据）
   - 相互之间文件/资源不冲突（并发执行安全），冲突的必须串成依赖说明
   - 粒度适中：单个子任务预期 5-30 分钟工作量；更小的合并、更大的再拆
3. 为每个子任务写：agent_type（必须从类型注册表选择）、goal（自足的完整描述——子代理看不到本对话，goal 必须能独立执行）、
   constraints（不可碰的边界）、acceptance（验收标准）、reason（委派理由：
   为什么适合独立委派，例如「纯只读调研，独立上下文即可完成」；
   若理由是「需要本对话的细节」，说明该任务不该委派，不要列入）

每个子任务都必须包含注册表中的非空 agent_type。
输出 JSON 数组，不要任何前言或解释。"""


def _extract_json_array(raw: str) -> list | None:
    """Model output -> a JSON array, or None. Tolerates markdown code fences
    and a stray leading "[" (the prefill echo); STRICT about the structure
    itself — anything that is not one JSON array returns None."""
    t = (raw or "").strip()
    if not t:
        return None
    if t.startswith("```"):  # one wrapping code fence, despite instructions
        t = t.strip("`").strip()
        if t.lower().startswith("json"):
            t = t[4:].lstrip()
    if not t.startswith("["):
        t = "[" + t  # the assistant prefill "[" — the model continues after it
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def validate_subtasks(raw) -> tuple[list[dict] | None, str]:
    """Strict validation of the decompose output (P2 contract 3): every item
    needs a non-empty string ``goal`` AND a non-empty string ``reason``
    (appendix A.7 — the 委派理由 is the main thing the user reviews on the
    confirmation card). ``constraints``/``acceptance`` are optional strings.
    Any failure rejects the WHOLE plan.

    The error string is USER-FACING (it surfaces verbatim in the split-failed
    notice), so it goes through t() — request-scoped locale (i18n 分流规则)."""
    if not isinstance(raw, list):
        return None, t(
            "Model output is not a JSON array", "模型输出不是 JSON 数组"
        )
    if not raw:
        return None, t("The model produced no subtasks", "模型没有产出任何子任务")
    cap = max_concurrent()
    if len(raw) > cap:
        return None, t(
            f"Got {len(raw)} subtasks, exceeding the concurrency cap ({cap}); "
            "make the task more focused and retry",
            f"得到 {len(raw)} 个子任务，超过并发上限（{cap}）；"
            "请让任务更聚焦后重试",
        )
    from .subagent_types import describe_types, ensure_seeded, get_subagent_type

    ensure_seeded()
    out: list[dict] = []
    available = describe_types()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            return None, t(f"Subtask {i + 1} is not an object", f"子任务 {i + 1} 不是对象")
        agent_type = item.get("agent_type")
        goal = item.get("goal")
        reason = item.get("reason")
        if not isinstance(agent_type, str) or not agent_type.strip():
            return None, t(
                f"Subtask {i + 1} is missing agent_type",
                f"子任务 {i + 1} 缺少 agent_type",
            )
        resolved_type = get_subagent_type(agent_type)
        if resolved_type is None:
            names = t(
                ", ".join(x["name"] for x in available) or "(registry is empty)",
                "、".join(x["name"] for x in available) or "（注册表为空）",
            )
            return None, t(
                f"Subtask {i + 1} has unknown agent_type {agent_type!r}; available: {names}",
                f"子任务 {i + 1} 的 agent_type {agent_type!r} 未知；可用类型：{names}",
            )
        if not isinstance(goal, str) or not goal.strip():
            return None, t(f"Subtask {i + 1} is missing goal", f"子任务 {i + 1} 缺少 goal")
        if not isinstance(reason, str) or not reason.strip():
            return None, t(
                f"Subtask {i + 1} is missing reason (delegation rationale)",
                f"子任务 {i + 1} 缺少 reason（委派理由）",
            )
        out.append(
            {
                "agent_type": resolved_type.name,
                "goal": goal.strip(),
                "constraints": str(item.get("constraints") or "").strip(),
                "acceptance": str(item.get("acceptance") or "").strip(),
                "reason": reason.strip(),
            }
        )
    return out, ""


async def decompose_task(session: dict, task: str) -> list[dict]:
    """One decompose LLM call with the session's own model. Raises ValueError
    (user-facing message) on any invalid output."""
    import os

    if os.environ.get("GINNO_FAKE_LLM"):
        # The scripted demo model cannot produce a real plan; fail loudly
        # instead of showing a fake one.
        raise ValueError(
            t(
                "Unavailable in GINNO_FAKE_LLM demo mode; configure a real model and retry",
                "GINNO_FAKE_LLM 演示模式下不可用；请配置真实模型后重试",
            )
        )
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    from .graph import text_of_content
    from .models import build_model

    model = build_model(
        session.get("model_provider"), session.get("model_name"), session_id=session.get("id")
    )
    resp = await model.ainvoke(
        [
            SystemMessage(content=t(_DECOMPOSE_SYSTEM_EN, _DECOMPOSE_SYSTEM)),
            HumanMessage(content=(task or "").strip()),
            AIMessage(content="["),  # A.8: prefill the opening bracket
        ]
    )
    raw = text_of_content(getattr(resp, "content", ""))
    # Usage telemetry (docs/dream-mode-design.md §8.1 #3).
    from . import usage as usage_mod

    usage_mod.record_message(
        resp,
        source="subagent_plan",
        provider=str(session.get("model_provider") or ""),
        model=str(session.get("model_name") or ""),
        session_id=session.get("session_id"),
    )
    data = _extract_json_array(raw)
    if data is None:
        _log.info("subagent_decompose_invalid session=%s raw_len=%d", session.get("session_id"), len(raw))
        raise ValueError(
            t(
                "Model output could not be parsed as a subtask JSON array; please retry",
                "模型输出无法解析为子任务 JSON 数组；请重试",
            )
        )
    subtasks, err = validate_subtasks(data)
    if subtasks is None:
        raise ValueError(err)
    return subtasks


async def issue_plan(session: dict, task: str, subtasks: list[dict]) -> str:
    """Store + broadcast one plan; returns the notice text for the command."""
    session_id = session["session_id"]
    plan = {
        "plan_id": uuid.uuid4().hex[:12],
        "session_id": session_id,
        "task": (task or "").strip(),
        "subtasks": subtasks,
        "created": time.time(),
    }
    # Overwrite any previous unconfirmed plan for this session (P2 contract 3).
    _PENDING_PLANS[session_id] = plan
    from .subagent_types import describe_types

    await _push_session_event(
        session_id,
        "subagent.plan",
        {
            "plan_id": plan["plan_id"],
            "session_id": session_id,
            "task": plan["task"],
            "subtasks": subtasks,
            "agent_types": describe_types(),
        },
    )
    _log.info(
        "subagent_plan_issued session=%s plan=%s subtasks=%d",
        session_id, plan["plan_id"], len(subtasks),
    )
    # Ephemeral notice copy → inline bilingual t() at source (request-scoped
    # locale; notices are never replayed from history, i18n 分流规则).
    lines = [
        t(
            f"Split plan generated ({len(subtasks)} subtasks) — see the confirmation card:",
            f"已生成拆分方案（{len(subtasks)} 个子任务）——见确认卡片：",
        )
    ]
    lines += [
        t(
            f"{i}. {st['goal']} — rationale: {st['reason']}",
            f"{i}. {st['goal']} —— 委代理由：{st['reason']}",
        )
        for i, st in enumerate(subtasks, 1)
    ]
    lines.append(
        t(
            "They start one by one after confirmation; running /subagent split again before confirming overwrites this plan.",
            "确认后将逐个启动；确认前再次运行 /subagent 拆分 会覆盖本方案。",
        )
    )
    return "\n".join(lines)


async def decompose_and_issue(session: dict, task: str) -> str:
    """decompose → validate → issue; the ``/subagent 拆分`` handler body."""
    subtasks = await decompose_task(session, task)
    return await issue_plan(session, task, subtasks)


def get_pending_plan(session_id: str, plan_id: str | None = None) -> dict | None:
    """The session's pending plan, optionally checked against ``plan_id``."""
    plan = _PENDING_PLANS.get(session_id)
    if plan is None:
        return None
    if plan_id is not None and plan["plan_id"] != plan_id:
        return None
    return plan


def cancel_plan(session_id: str, plan_id: str) -> bool:
    """Drop the pending plan (``subagent.plan.cancel``). Idempotent."""
    plan = _PENDING_PLANS.get(session_id)
    if plan is None or plan["plan_id"] != plan_id:
        return False
    del _PENDING_PLANS[session_id]
    _log.info("subagent_plan_cancelled session=%s plan=%s", session_id, plan_id)
    return True


async def cancel_plan_and_broadcast(session_id: str, plan_id: str) -> bool:
    """cancel + broadcast ``subagent.plan.cancelled { plan_id }`` (P3 contract
    5): every tab holding the pending card flips it to 已取消. The broadcast
    fires even when the store no-ops (already confirmed / overwritten /
    unknown id) — the event is UI-state reconciliation, and a tab that never
    saw the confirm race still gets out of the pending state."""
    try:
        cancelled = cancel_plan(session_id, plan_id)
    except Exception:
        _log.exception("subagent_plan_cancel_failed session=%s", session_id)
        cancelled = False
    try:
        await _push_session_event(
            session_id,
            "subagent.plan.cancelled",
            {"plan_id": plan_id, "session_id": session_id},
        )
    except Exception:
        pass
    return cancelled


async def run_background_command(
    session: dict, name: str, args: str, turn_id: str = "", *,
    compaction_reservation: dict[str, str | float] | None = None,
) -> None:
    """The WS background job for the subagent command family (P3 contract 5,
    P2 遗留): run the builtin async handler OFF the receive loop and broadcast
    its reply as a ``notice``. The invoking socket gets its message.end
    before the handler starts, so ping/stop keep flowing while the
    decompose LLM call runs; the split form's ``subagent.plan`` broadcast
    happens inside issue_plan on the same completion path (契约不变)."""
    from .commands.registry import BUILTINS

    sid = session.get("session_id") or ""
    outcome = None
    receipt_activity = []
    async with AsyncExitStack() as activity:
        if name == "compact":
            from . import session_state
            from .compaction import compaction_activity

            await activity.enter_async_context(compaction_activity(
                sid, turn_id, reservation=compaction_reservation,
            ))
            activity.push_async_callback(session_state.set_state, sid, "idle")
            await session_state.set_state(sid, "compacting", detail="LLM 摘要中")
            await _push_session_event(sid, "notice", {
                "message": "压缩已启动，完成后通知结果",
                "i18n_key": "stream.compact_started",
            }, turn_id)
            await _push_session_event(sid, "message.end", {"command": "compact"}, turn_id)
        try:
            if name == "compact":
                from .commands.session_cmds import run_manual_compaction

                outcome, reply = await run_manual_compaction(session.get("project_slug"), session)
            else:
                reply = await BUILTINS[name].async_handler(session.get("project_slug"), session, args)
        except Exception as e:
            _log.exception(
                "subagent_async_job_failed name=%s session=%s",
                name, session.get("session_id"),
            )
            if name == "compact":
                outcome = "failed"
            reply = t(
                f"/{name} failed: {type(e).__name__}: {e}",
                f"/{name} 失败：{type(e).__name__}: {e}",
            )
        if outcome:
            from . import context_activity
            from .workflows.secret_redact import redact_text

            reply = redact_text(reply)
            if len(reply) > 2000:
                reply = reply[:1999] + "…"
            # Persist before clearing the active state so a reconnect can read
            # the same receipt even if it misses the broadcast.
            receipt_activity = await asyncio.to_thread(
                context_activity.record, session.get("project_slug") or "default", sid, [{
                    "id": f"compaction:{turn_id or uuid.uuid4().hex}",
                    "kind": "compaction", "outcome": outcome, "detail": reply,
                }],
            )
    payload = {"message": reply}
    if outcome:
        payload.update(compaction_outcome=outcome, activity=receipt_activity)
    try:
        await _push_session_event(sid, "notice", payload, turn_id)
    except Exception:
        pass


async def confirm_plan(
    session_id: str, plan_id: str, subtasks_override=None
) -> str:
    """Confirm the split plan (P2 contract 2): the EDITED subtasks from the
    card win when provided. Since plan-orchestration P4 (2026-10-13) the
    confirmed batch becomes a PERSISTENT Plan under the watcher —
    spawning/concurrency/writeback are the watcher's job (design §5 row 1:
    确认后进入 watcher 调度，不再一次性全 spawn). Returns notice text."""
    plan = get_pending_plan(session_id, plan_id)
    if plan is None:
        # The refusal MUST be pushed, not just returned: the WS handler drops
        # the return value, and the confirming tab has already flipped its card
        # to 「已确认」 optimistically — without the notice, a confirm that
        # raced a cancel/overwrite (second tab, re-split) loses the whole batch
        # silently.
        text = t(
            "Confirm did not take effect: no pending plan found (it may have been confirmed/cancelled in another window, or overwritten by a new plan)",
            "确认未生效：没有待确认的方案（可能已在其他窗口确认/取消，或被新方案覆盖）",
        )
        await _push_session_event(session_id, "notice", {"message": text})
        return text
    subtasks = plan["subtasks"]
    if subtasks_override:
        subtasks, err = validate_subtasks(subtasks_override)
        if subtasks is None:
            text = t(f"Edited subtasks are invalid: {err}", f"编辑后的子任务无效：{err}")
            await _push_session_event(session_id, "notice", {"message": text})
            return text
    del _PENDING_PLANS[session_id]

    # _PENDING_PLANS → 持久化 Plan（author="user"）：并发帽/状态回写/完成
    # 判定全部交给 watcher；reason（拆分理由）是确认卡独有的审阅物，
    # 清单条目无对应字段，丢弃。
    from .plans import store as plan_store
    from .plans import watcher as plan_watcher
    from .session_meta import _find_meta

    meta, _ = _find_meta(session_id) or ({}, None)
    slug = (meta or {}).get("project_slug") or "default"
    try:
        persistent = plan_store.create_plan(
            session_id,
            slug=slug,
            title=plan.get("task") or t("User split plan", "用户拆分方案"),
            items=[
                {
                    "agent_type": st["agent_type"],
                    "goal": st["goal"],
                    "constraints": st.get("constraints") or "",
                    "acceptance": st.get("acceptance") or "",
                }
                for st in subtasks
            ],
            needs_confirm=False,  # 用户刚刚在卡上确认过——不再二次确认
            author="user",
        )
    except ValueError as e:
        text = t(f"Plan creation failed: {e}", f"清单创建失败：{e}")
        await _push_session_event(session_id, "notice", {"message": text})
        return text
    plan_watcher.notify_change(session_id)
    text = "\n".join(
        [
            t(
                f"Plan confirmed: task list {persistent['plan_id']} created with {len(subtasks)} item(s); the system schedules them by concurrency and reports progress on the plan board.",
                f"方案已确认：已建立任务清单 {persistent['plan_id']}（{len(subtasks)} 条），系统将按并发调度并在清单卡上汇报进度。",
            ),
            *[f"- {st['goal'][:60]}" for st in subtasks],
        ]
    )
    await _push_session_event(session_id, "notice", {"message": text})
    _log.info(
        "subagent_plan_confirmed session=%s plan=%s items=%d (→ watcher plan %s)",
        session_id, plan_id, len(subtasks), persistent["plan_id"],
    )
    return text
