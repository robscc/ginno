"""Owner-scoped actions available to the feedback model."""

import asyncio

from ..goals import store as goals
from ..plans import store as plans
from ..tasks import get_registry
from ..tasks import store as tasks
from .feedback_contract import CalendarLookup, FileLookup, GoalChange, MandateChange, PlanChange, TaskChange
from .turn_files import read_authorized_file


def task_view(record):
    return {"id": record["id"], "title": record.get("title") or record["id"],
            "status": record["status"], "exit_code": record.get("exit_code"),
            "summary": str(record.get("result_summary") or "")[:2400], "artifact": record.get("artifact_id")}


def owner_work(state):
    slug, sid = state["project_slug"], state["session_id"]
    goal = goals.get_goal(slug, sid)
    plan_rows = [{"id": plan["plan_id"], "title": plan["title"], "status": plan["status"],
                  "items": [{key: item.get(key) for key in ("item_id", "goal", "status", "held", "depends_on",
                                                           "child_session_id", "settled_at")}
                            for item in plan["items"][:24]]}
                 for plan in plans.list_plans(slug, sid)[-8:]]
    task_rows = [task_view(row) for row in tasks.read_index().values()
                 if row.get("origin_session") == sid and row.get("status") == tasks.STATUS_RUNNING]
    return {"goal": {key: goal[key] for key in ("goal_id", "objective", "status") } if goal else None,
            "plans": plan_rows, "tasks": task_rows[:24]}


def target(action, state, work):
    """Resolve the proposal against the same objects the model was allowed to see."""
    if isinstance(action, PlanChange):
        return next(({"plan_status": plan["status"], **row} for plan in work["plans"] if plan["id"] == action.plan_id
                     for row in plan["items"] if row["item_id"] == action.item_id), None)
    if isinstance(action, GoalChange):
        goal = work["goal"]
        if not goal or goal["status"] in (goals.STATUS_COMPLETE, goals.STATUS_USAGE_LIMITED):
            return None
        if action.kind == "pause_goal" and goal["status"] != goals.STATUS_ACTIVE:
            return None
        if action.kind == "resume_goal" and goal["status"] != goals.STATUS_PAUSED:
            return None
        return goal
    if isinstance(action, TaskChange):
        return next((row for row in work["tasks"] if row["id"] == action.task_id), None)
    if isinstance(action, FileLookup):
        return {"title": action.path} if action.path in state["resources"] else None
    if isinstance(action, CalendarLookup):
        return {"title": f"{action.start.isoformat()} → {action.end.isoformat()}"} if action.start < action.end else None
    return {"title": state["goal"], "paused": state["paused"], "terminal": state["terminal"],
            "active_send": state["active_send"]}


def describe(bound):
    text = bound.get("objective") or bound.get("goal") or bound.get("title") or bound.get("id", "")
    status = "held" if bound.get("held") else bound.get("status")
    return f"{text} · {status}" if status else text


def allowed_without_question(action, state, capabilities):
    policy = state["feedback_policy"]
    if isinstance(action, CalendarLookup):
        return policy["calendar_read"] and bool(capabilities.get("calendar_read"))
    if isinstance(action, FileLookup):
        return True  # The selected canonical file was resolved above.
    if isinstance(action, PlanChange):
        return policy["adjust_plan"] and action.kind in ("pause_item", "prioritize_item", "resume_item")
    if isinstance(action, GoalChange):
        return policy["adjust_plan"] and action.kind == "pause_goal"
    return action.kind == "pause_mandate" and state["mode"] == "full_auto"


async def execute(service, state, action, operation_id, bound):
    """Return a user-facing receipt and bounded structured data for the next assessment."""
    from .coordinator import DelegatedChatConflict

    slug, sid, mid = state["project_slug"], state["session_id"], state["id"]
    if target(action, state, owner_work(state)) != bound:
        raise DelegatedChatConflict("target changed")
    if isinstance(action, CalendarLookup):
        if not service.shim.capabilities(state["instance_id"]).get("calendar_read"):
            raise ValueError("calendar unavailable")
        result = await service.shim.request(state["instance_id"], "calendar.self_busy", {
            "binding_ref": state["binding_ref"], "start": action.start.isoformat(), "end": action.end.isoformat(),
        })
        availability = result.get("availability")
        if availability not in ("free", "busy"):
            raise ValueError("calendar result incomplete")
        return ("所查时段空闲" if availability == "free" else "所查时段已占用"), {
            "start": action.start.isoformat(), "end": action.end.isoformat(), "availability": availability,
        }
    if isinstance(action, FileLookup):
        path, content = await asyncio.to_thread(read_authorized_file, service._context(state), action.path)
        return "已读取本次授权的文件", {"path": path, "text": content[:5000], "truncated": len(content) > 5000}
    if isinstance(action, PlanChange):
        return await _plan_action(slug, sid, action, bound)
    if isinstance(action, GoalChange):
        return await _goal_action(slug, sid, action, bound)
    if isinstance(action, TaskChange):
        record = get_registry().stop(action.task_id)
        return "已请求停止后台任务，等待终态回执", task_view(record)
    if isinstance(action, MandateChange):
        if action.kind in ("end_mandate", "resume_mandate", "guide") and state["active_send"]:
            raise DelegatedChatConflict("delivery is still in progress")
        change = {"pause_mandate": "take_over", "resume_mandate": "resume", "end_mandate": "end", "guide": "feedback_guide"}
        snapshot = await service.action(mid, project_slug=slug, session_id=sid, request_id=operation_id,
                                        expected_revision=state["revision"], action=change[action.kind], text=action.text)
        return {"pause_mandate": "已暂停代聊", "resume_mandate": "已请求恢复并同步代聊",
                "end_mandate": "已结束代聊", "guide": "已将本次指示交给代聊"}[action.kind], {"phase": snapshot["phase"]}
    raise ValueError("unsupported feedback action")


async def _plan_action(slug, sid, action, bound):
    from ..server_shared import _push_session_event
    from .coordinator import DelegatedChatConflict

    plan = plans.get_plan(slug, sid, action.plan_id)
    if not plan:
        raise DelegatedChatConflict("plan changed")
    if action.kind == "pause_item" and bound["status"] == plans.ITEM_RUNNING:
        # An in-flight child is stopped through the existing child lifecycle.
        from ..session_meta import _find_meta
        from ..subagent_scheduler import stop_subagent_tree

        child = bound["child_session_id"]
        child_meta = _find_meta(child) if child else None
        if not child_meta or child_meta[0].get("parent_session_id") != sid or not child_meta[0].get("subagent"):
            raise DelegatedChatConflict("running plan item cannot be paused here")
        await stop_subagent_tree(child, include_self=True)
        return "已向运行中的计划项请求中断，等待终态回执", {"item_id": action.item_id, "interrupt_requested": True}
    item = plans.adjust_pending_item(slug, sid, action.plan_id, action.item_id, version=plan["version"],
                                     change=action.kind, text=action.text)
    if item is None:
        raise DelegatedChatConflict("plan item changed")
    await _push_session_event(sid, "plan.updated", {"plan": plans.get_plan(slug, sid, action.plan_id)})
    receipt = {"pause_item": "已暂停调度此计划项", "resume_item": "已恢复此计划项的调度",
               "prioritize_item": "已提前此计划项，原依赖继续生效", "change_item": "已更新此计划项的目标"}
    return receipt[action.kind], {"item_id": action.item_id, "goal": item["goal"], "held": bool(item.get("held"))}


async def _goal_action(slug, sid, action, bound):
    from ..api.sessions.goal import _emit_goal_event, set_session_goal
    from .coordinator import DelegatedChatConflict

    if action.kind == "change_goal":
        goal = goals.update_objective(slug, sid, action.text, expected_goal_id=bound["goal_id"])
        if not goal:
            raise DelegatedChatConflict("goal changed")
        await _emit_goal_event(slug, sid, goal)
        return "已更新本会话目标", {"objective": goal["objective"], "status": goal["status"]}
    status = goals.STATUS_PAUSED if action.kind == "pause_goal" else goals.STATUS_ACTIVE
    result = await set_session_goal(sid, {"status": status})
    if not result.get("ok"):
        raise DelegatedChatConflict("goal changed")
    return ("已暂停会话目标的后续执行" if status == goals.STATUS_PAUSED else "已恢复会话目标"), {"status": status}
