"""代聊 P2 ⑬ · 结案联动日历/TODO。

一个委托结案（``_finish`` 走到 ``finished``）后，把谈成的后续事项落到仓库
**本地**数据模块——TODO（``~/.ginno/todos.json``）与日程（``~/.ginno/schedules.json``
的 once 任务，到点由调度器起一个提醒会话）。不接任何外部日历/待办云服务。

契约：
* 开关在 mandate 上：``close_linkage``（默认 ``False``，老数据/未开启 → 行为与主线一致）。
* 事项来源（不自建 NLP 抽取）：
  1. 结案动作显式携带的 ``follow_ups=[{title, due?}]``（只取第一条，一次结案 = 1 条 TODO）；
  2. 没有显式事项时退化为「委托目标」：标题 = goal，摘要 = 结案 summary，无截止时间。
* 幂等：键为 mandate_id（requests 账本 ``close_linkage/<mandate_id>``）；重复结案/重复
  事件/重启重放都不会再创建。TODO 额外带 ``links.mandate_id`` 便于反查。
* 日程只在能解析出时间点时创建（``YYYY-MM-DDTHH:MM`` 原样；仅日期按本地 09:00），
  已过去的时间点不建。
* 永不向结案路径抛异常：联动失败只记日志，不影响结案本身。
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any

from .. import schedule_store, scheduler
from ..todos import store as todo_store

_log = logging.getLogger(__name__)

NAMESPACE = "close_linkage"
MAX_TITLE = 200
MAX_SUMMARY = 300
DEFAULT_REMINDER_TIME = "09:00"
# 日程到点会起一轮带完整工具的 agent 会话（scheduler 的 prompt 类型任务），提醒类任务
# 必须在提示词里明确禁止行动，否则一个提醒可能演变成工具调用或对外发送。
REMINDER_ONLY_GUARD = (
    "请只做一件事：向用户转述这条提醒并询问是否已完成。"
    "不要调用任何工具，不要替用户回复或联系对方，不要自行安排其它事项。"
)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?$")
TAG = "delegated_chat"


class FollowUp:
    """一条结案后续事项（已校验）。``due`` 原样保留给 TODO；``at`` 是日程用的本地 ISO 或 None。"""

    __slots__ = ("title", "due", "at")

    def __init__(self, title: str, due: str, at: str | None):
        self.title = title
        self.due = due
        self.at = at

    def dump(self) -> dict[str, Any]:
        return {"title": self.title, "due": self.due}


class InvalidFollowUp(ValueError):
    pass


def resolve_at(due: str) -> str | None:
    """``due`` → 日程用的本地 ISO 时间点；解析不出返回 None（不臆造）。"""
    due = (due or "").strip()
    if not due:
        return None
    if _DATE.match(due):
        return f"{due}T{DEFAULT_REMINDER_TIME}"
    if _DATETIME.match(due):
        return due.replace(" ", "T")
    return None


def coerce_items(raw: Any) -> list[FollowUp]:
    """显式 ``follow_ups`` → FollowUp 列表；结构不对抛 InvalidFollowUp（调用方转 400）。"""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise InvalidFollowUp("follow_ups must be a list")
    items: list[FollowUp] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise InvalidFollowUp(f"follow_ups[{idx}] must be an object")
        title = str(entry.get("title") or "").strip()
        if not title or len(title) > MAX_TITLE:
            raise InvalidFollowUp(f"follow_ups[{idx}].title must be 1-{MAX_TITLE} characters")
        due = str(entry.get("due") or "").strip()
        at = resolve_at(due)
        if due and at is None:
            raise InvalidFollowUp(f"follow_ups[{idx}].due must be YYYY-MM-DD or YYYY-MM-DDTHH:MM")
        items.append(FollowUp(title=title, due=due, at=at))
    return items


class CloseLinkage:
    """把结案落到本地 TODO + 日程。存储句柄可注入，测试隔离到 tmp 下的 GINNO_HOME。"""

    def __init__(self, *, todos: Any = None, schedules: Any = None, clock: Any = time.time):
        self.todos = todos or todo_store
        self.schedules = schedules or schedule_store
        self.clock = clock

    def applied(self, store: Any, mandate_id: str) -> bool:
        return store.request(NAMESPACE, mandate_id) is not None

    def apply(self, store: Any, state: dict[str, Any], *, items: list[FollowUp] | None = None) -> dict[str, Any] | None:
        """结案时调用。未开启 / 已应用过 → None；否则创建并返回
        ``{"todo": {...}, "schedule": {...} | None, "skipped_schedule": str | None}``。

        调用方处于 mandate 的 sqlite 事务内：账本键与结案同事务提交。
        """
        mandate_id = state["id"]
        if not state.get("close_linkage"):
            return None
        if self.applied(store, mandate_id):
            return None
        items = items or []
        first = items[0] if items else None
        goal = str(state.get("goal") or "").strip()
        summary = str(state.get("summary") or "").strip()
        title = first.title if first else goal
        if not title:
            return None
        peer = str(state.get("peer_label") or "").strip()

        result: dict[str, Any] = {"todo": None, "schedule": None, "skipped_schedule": None}
        try:
            existing = any(
                (it.get("links") or {}).get("mandate_id") == mandate_id
                for it in self.todos.list_todos()
            )
            if existing:
                store.save_request(NAMESPACE, mandate_id, "todo-exists", {"todo": None, "schedule": None})
                return None
            todo = self.todos.create_todo({
                "title": title,
                "due": first.due if first else "",
                "category": TAG,
                "priority": "medium",
                "emoji": "📋",
                "tags": [TAG] + ([peer] if peer else []),
                "session_ids": [state["session_id"]],
                "links": {"mandate_id": mandate_id, "summary": summary[:MAX_SUMMARY]},
            })
            result["todo"] = {"id": todo["id"], "title": todo["title"], "due": todo["due"]}
        except Exception:  # 联动失败不影响结案
            _log.exception("delegated chat close linkage failed mandate=%s", mandate_id)
            return None

        at = first.at if first else None
        if at is None:
            result["skipped_schedule"] = "no_due_time"
        elif self._in_past(at):
            result["skipped_schedule"] = "due_in_past"
        else:
            try:
                result["schedule"] = self._create_schedule(state, title, summary, at)
            except Exception:
                _log.exception("delegated chat close linkage schedule failed mandate=%s", mandate_id)
                result["skipped_schedule"] = "error"
        store.save_request(NAMESPACE, mandate_id, "applied", result)
        return result

    def _in_past(self, at: str) -> bool:
        try:
            local = datetime.fromisoformat(at).timestamp()
        except ValueError:
            return True
        return local <= float(self.clock())

    def _create_schedule(self, state: dict[str, Any], title: str, summary: str, at: str) -> dict[str, Any]:
        peer = str(state.get("peer_label") or "").strip() or "对方"
        prompt = (
            f"提醒用户：{title}。来源：与{peer}的代聊已结案，这是谈定的后续事项。"
            f"结案摘要：{summary or '（无）'}。{REMINDER_ONLY_GUARD}"
        )
        task = {
            "id": self.schedules.new_task_id(),
            "name": f"[代聊] {title}"[:120],
            "target": {"type": "prompt", "prompt": prompt},
            "schedule": {"kind": "once", "at": at},
            "enabled": True,
            "notify": True,
            "model": None,
            "created": self.clock(),
            "updated": self.clock(),
            "last_scheduled": None,
        }
        errors = self.schedules.validate_task(task)
        if errors:
            raise ValueError("; ".join(errors))
        # 与 api/schedule.create_task 一致：落 next_run_at，调度器据此触发
        nxt = scheduler.compute_next(task, float(self.clock()))
        if nxt is not None:
            task["next_run_at"] = nxt
        self.schedules.upsert_task(task)
        # The schedule store logs failed writes and still returns its input. Only
        # acknowledge a reminder after reading the same task back from disk.
        if self.schedules.get_task(task["id"]) != task:
            raise OSError("could not confirm the persisted reminder")
        return {"id": task["id"], "name": task["name"], "at": at}
