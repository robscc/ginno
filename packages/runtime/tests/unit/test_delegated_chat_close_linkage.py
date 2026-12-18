"""代聊 P2 ⑬ · 结案联动 TODO/日程（本地数据模块，隔离到 tmp 的 GINNO_HOME）。"""

from contextlib import asynccontextmanager
from datetime import datetime

import pytest

from ginno_runtime.delegated_chat import close_linkage as _close_linkage

from ginno_runtime import paths, schedule_store
from ginno_runtime.delegated_chat import DelegatedChatConflict, DelegatedChatError, DelegatedChatService
from ginno_runtime.delegated_chat.coordinator import _fingerprint
from ginno_runtime.delegated_chat import close_linkage as cl
from ginno_runtime.todos import store as todo_store

from test_delegated_chat_coordinator import OWNER, BINDING, Clock, Driver, Shim, act, create, phase


pytestmark = pytest.mark.unit
TITLE = "周五前把合同发给王宁"
DUE = "2099-01-15T10:00"


@pytest.fixture
def runtime(tmp_path):
    """与 test_delegated_chat_coordinator 同款的 service 工厂（本文件自带，避免 fixture 跨模块遮蔽）。"""
    clock, shim, driver, events = Clock(), Shim(), Driver(), []

    @asynccontextmanager
    async def running(**options):
        service = DelegatedChatService(tmp_path / "delegate.sqlite3", shim, driver, clock=clock,
                                       on_owner_event=events.append, **options)
        shim.service = service
        async with service.lifespan():
            yield service

    return running, clock, shim, driver, events


@pytest.fixture
def home(tmp_path, monkeypatch):
    """单独的 GINNO_HOME：断言「结案前零写入」时不被 sqlite 等其它文件干扰。"""
    target = tmp_path / "linkage-home"
    monkeypatch.setenv("GINNO_HOME", str(target))
    schedule_store.reset_cache()
    return target


def todos():
    return todo_store.list_todos()


def schedules():
    return schedule_store.list_tasks()


async def ready(service, **overrides):
    snapshot = await create(service, **overrides)
    return await phase(service, snapshot, "ready")


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_create_replay_checks_consent_even_after_restart(runtime, home, enabled, legacy):
    running, _, shim, _, _ = runtime
    async with running() as service:
        mandate = await ready(service, close_linkage=enabled)
        if legacy:
            # Older create receipts omitted the flag. The stored mandate still records consent.
            old = [BINDING["instance_id"], BINDING["binding_ref"], mandate["goal"], mandate["scope"],
                   "review", None, None, None]
            service.store.db.execute("UPDATE requests SET fingerprint=? WHERE id='create'", (_fingerprint(old),))
    async with running() as revived:
        same = await create(revived, close_linkage=enabled)
        assert same["id"] == mandate["id"] and same["close_linkage"] is enabled
        with pytest.raises(DelegatedChatConflict, match="different payload"):
            await create(revived, close_linkage=not enabled)
        with pytest.raises(DelegatedChatConflict, match="different payload"):
            await create(revived, close_linkage=enabled, scope="changed")
        assert (await revived.get(mandate["id"], **OWNER))["close_linkage"] is enabled
        assert len(await revived.list(**OWNER)) == 1
        assert shim.sent == [] and todos() == [] and schedules() == []

async def test_switch_off_by_default_closes_without_creating_anything(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await ready(service)
        ended = await act(service, mandate, "end", follow_ups=[{"title": TITLE, "due": DUE}])
        assert ended["summary"] == "用户结束代聊"
        assert ended["close_linkage"] is False and ended["close_linkage_result"] is None
        assert todos() == [] and schedules() == []
        assert not paths.todos_path().exists() and not paths.schedules_path().exists()


async def test_switch_on_creates_exactly_one_todo_and_one_schedule_with_summary_and_due(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await ready(service, close_linkage=True)
        assert mandate["close_linkage"] is True
        # ③ 结案前不创建
        assert todos() == [] and schedules() == []
        ended = await act(service, mandate, "end", follow_ups=[{"title": TITLE, "due": DUE}])

        rows = todos()
        assert len(rows) == 1
        todo = rows[0]
        assert todo["title"] == TITLE and todo["due"] == DUE
        assert todo["links"] == {"mandate_id": mandate["id"], "summary": "用户结束代聊"}
        assert todo["category"] == "delegated_chat" and "delegated_chat" in todo["tags"]
        assert "王宁" in todo["tags"] and todo["session_ids"] == [OWNER["session_id"]]
        assert todo["done"] is False

        tasks = schedules()
        assert len(tasks) == 1
        task = tasks[0]
        assert task["schedule"] == {"kind": "once", "at": DUE}
        assert TITLE in task["name"] and task["target"]["type"] == "prompt"
        assert "用户结束代聊" in task["target"]["prompt"] and task["enabled"] is True
        # 到点会起一轮带完整工具的会话：提醒提示词必须明确禁止行动与对外发送
        prompt = task["target"]["prompt"]
        assert _close_linkage.REMINDER_ONLY_GUARD in prompt
        assert "不要调用任何工具" in prompt and "不要替用户回复或联系对方" in prompt
        assert task["next_run_at"] == pytest.approx(datetime.fromisoformat(DUE).timestamp())

        result = ended["close_linkage_result"]
        assert result["todo"]["id"] == todo["id"] and result["schedule"]["id"] == task["id"]
        assert result["skipped_schedule"] is None
        # 回查：账本键 = mandate_id
        assert service.linkage.applied(service.store, mandate["id"]) is True


async def test_repeat_close_does_not_duplicate(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await ready(service, close_linkage=True)
        items = [{"title": TITLE, "due": DUE}]
        first = await act(service, mandate, "end", key="end-1", follow_ups=items)
        # 同 request_id 重放 → 返回已存结果，不重复创建
        again = await act(service, mandate, "end", key="end-1", follow_ups=items)
        assert again["close_linkage_result"] == first["close_linkage_result"]
        for changed in (None, [{"title": "changed"}], [{"title": TITLE, "due": "2099-01-16T10:00"}]):
            with pytest.raises(DelegatedChatConflict, match="different payload"):
                await act(service, mandate, "end", key="end-1", follow_ups=changed)
        # 新 request_id 再结案 → 409，不重复创建
        with pytest.raises(DelegatedChatError):
            await act(service, mandate, "end", key="end-2", follow_ups=items)
        # 重启后的新 service 实例 + 直接重放 apply → 账本拦截
        state = service.store.get(mandate["id"])
        async with running() as revived:
            assert revived.linkage.apply(revived.store, state, items=cl.coerce_items(items)) is None
            snapshot = await revived.get(mandate["id"], **OWNER)
            assert snapshot["close_linkage_result"] == first["close_linkage_result"]
        assert len(todos()) == 1 and len(schedules()) == 1


async def test_without_explicit_items_falls_back_to_goal_and_skips_schedule(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await ready(service, close_linkage=True, goal="确认评审时间")
        ended = await act(service, mandate, "end")
        rows = todos()
        assert len(rows) == 1
        assert rows[0]["title"] == "确认评审时间" and rows[0]["due"] == ""
        assert ended["close_linkage_result"]["schedule"] is None
        assert ended["close_linkage_result"]["skipped_schedule"] == "no_due_time"
        assert schedules() == []


async def test_date_only_due_schedules_at_default_time_and_past_due_is_skipped(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        first = await ready(service, close_linkage=True)
        await act(service, first, "end", follow_ups=[{"title": "周前回电", "due": "2099-03-01"}])
        assert [t["schedule"]["at"] for t in schedules()] == ["2099-03-01T09:00"]

        # 第二个委托：已过去的截止时间 → 仍建 TODO（保留 due），不建日程
        mandate = await create(service, request_id="create-2", close_linkage=True, replace_token=None,
                               goal="过期事项", scope="只谈时间")
        mandate = await phase(service, mandate, "ready")
        await act(service, mandate, "end", follow_ups=[{"title": "昨天的会", "due": "2000-01-01T09:00"}])
        rows = todos()
        assert len(rows) == 2 and rows[1]["due"] == "2000-01-01T09:00"
        assert len(schedules()) == 1


async def test_invalid_follow_ups_are_rejected_before_anything_is_created(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await ready(service, close_linkage=True)
        with pytest.raises(DelegatedChatError, match="due must be"):
            await act(service, mandate, "end", follow_ups=[{"title": "x", "due": "下周五"}])
        with pytest.raises(DelegatedChatError, match="end action"):
            await act(service, mandate, "take_over", follow_ups=[{"title": "x"}])
        assert todos() == [] and schedules() == []
        assert (await service.get(mandate["id"], **OWNER))["summary"] is None


async def test_expiry_and_replacement_never_link(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await ready(service, close_linkage=True, expires_at=datetime.fromtimestamp(
            clock.time + 10, tz=datetime.now().astimezone().tzinfo).isoformat())
        clock.advance(11)
        expired = await phase(service, mandate, "expired")
        assert expired["summary"] == "授权期限已到" and expired["close_linkage_result"] is None
        assert todos() == [] and schedules() == []
        # 换绑路径（linkage=False）同样不联动
        state = service.store.get(mandate["id"])
        state.update(terminal=None)
        service._finish(state, "finished", "用户已换绑这条单聊", linkage=False)
        assert todos() == []


async def test_schedule_write_failure_never_reports_success_or_duplicates_todo(runtime, home):
    running, _, shim, _, _ = runtime
    async with running() as service:
        mandate = await ready(service, close_linkage=True)
        # Block the atomic write in this isolated home. The schedule store logs and returns normally.
        path = paths.schedules_path()
        assert path.parent == home
        path.with_suffix(".json.tmp").mkdir(parents=True)
        items = [{"title": TITLE, "due": DUE}]
        first = await act(service, mandate, "end", key="blocked", follow_ups=items)
        result = first["close_linkage_result"]
        assert first["phase"] == "finished" and schedules() == []
        assert result["schedule"] is None and result["skipped_schedule"] == "error"
        assert [item["id"] for item in todos()] == [result["todo"]["id"]]
        path.with_suffix(".json.tmp").rmdir()
        replay = await act(service, mandate, "end", key="blocked", follow_ups=items)
        assert replay["close_linkage_result"] == result
        assert len(todos()) == 1 and schedules() == [] and shim.sent == []

async def test_linkage_failure_does_not_break_close(runtime, home):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        class Broken:
            def list_todos(self):
                raise RuntimeError("disk full")

        service.linkage.todos = Broken()
        mandate = await ready(service, close_linkage=True)
        ended = await act(service, mandate, "end", follow_ups=[{"title": TITLE, "due": DUE}])
        assert ended["summary"] == "用户结束代聊" and ended["close_linkage_result"] is None
        assert todos() == []


def test_resolve_at_and_coerce_items():
    assert cl.resolve_at("2099-01-15") == "2099-01-15T09:00"
    assert cl.resolve_at("2099-01-15 10:30") == "2099-01-15T10:30"
    assert cl.resolve_at("") is None and cl.resolve_at("周五") is None
    assert cl.coerce_items(None) == []
    with pytest.raises(cl.InvalidFollowUp):
        cl.coerce_items("x")
    with pytest.raises(cl.InvalidFollowUp):
        cl.coerce_items([{"title": ""}])
    assert cl.coerce_items([{"title": TITLE, "due": DUE}])[0].dump() == {"title": TITLE, "due": DUE}

