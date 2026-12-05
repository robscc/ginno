"""每会话停止事件注册表（``server_shared._TURN_STOP``）的测试间隔离。

保护的行为：每个测试开始时注册表为空。否则「把注册表里所有事件都置位并计数」
的用例（test_transient_retry 的 stop-during-backoff）会把上一个测试留下的、
已置位的事件多算一个——CI 的调度顺序下实际发生过 ``2 != 1``。

两条用例共用一个 xdist 分组，保证并行时也落在同一个 worker、按定义顺序执行。
"""

from __future__ import annotations

import asyncio

import pytest

from ginno_runtime import server_shared


@pytest.mark.xdist_group("turn-stop-registry-leak")
def test_a_previous_test_can_leave_a_set_stop_event_behind():
    """模拟「上一个测试」：往注册表里留一个已置位的事件（不清理）。"""
    stale = asyncio.Event()
    stale.set()
    server_shared._TURN_STOP["leak-probe-session"] = stale
    assert "leak-probe-session" in server_shared._TURN_STOP


@pytest.mark.xdist_group("turn-stop-registry-leak")
def test_the_next_test_starts_with_an_empty_stop_registry():
    """紧随其后：注册表必须已被根夹具清空，残留不得越过一个测试的边界。"""
    assert dict(server_shared._TURN_STOP) == {}, server_shared._TURN_STOP
