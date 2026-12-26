import asyncio
import logging
from types import SimpleNamespace

import pytest

from ginno_runtime import startup_tasks as startup
from ginno_runtime.mcp import session
from ginno_runtime.mcp.registry import MCPRegistry

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_global_and_session_servers_close_concurrently(isolated_home, monkeypatch):
    registry = MCPRegistry()
    monkeypatch.setattr(startup.shared, "_mcp", registry)
    entered = []
    finished = []
    barrier = asyncio.Event()

    def server(index):
        async def close():
            entered.append(index)
            if len(entered) == 5:
                barrier.set()
            await barrier.wait()
            finished.append(index)
            if index == 1:
                raise RuntimeError("one bad connection")
        return SimpleNamespace(close=close)

    registry._live = {str(i): server(i) for i in range(3)}
    monkeypatch.setattr(session, "_scopes", {str(i): server(i) for i in (3, 4)})
    await asyncio.wait_for(startup._task_mcp_close_all(startup.LifespanHandles()), 1)
    assert sorted(finished) == list(range(5))
    assert not registry._live and not session._scopes


async def test_mcp_budget_does_not_block_later_shutdown_steps(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ginno.turn")
    stopped = asyncio.Event()
    release = asyncio.Event()
    later = []

    async def hung():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await release.wait()
        finally:
            stopped.set()

    monkeypatch.setattr(startup.shared, "_mcp", SimpleNamespace(close_all=hung))
    monkeypatch.setattr(session, "_scopes", {})
    monkeypatch.setattr(startup, "_MCP_CLOSE_SECONDS", 0.03)
    phase = startup.PHASE_SHUTDOWN
    tasks = [startup.PhaseTask("mcp", phase, startup._task_mcp_close_all),
             startup.PhaseTask("mods", phase, lambda _: later.append(True))]
    try:
        await asyncio.wait_for(startup.execute_phase(tasks, phase, startup.LifespanHandles()), 1)
        assert later == [True]
        assert "shutdown_mcp timeout" in caplog.text
        for name in ("mcp", "mods"):
            assert f"shutdown_step begin task={name}" in caplog.text
            assert f"shutdown_step end task={name}" in caplog.text
        assert "elapsed_ms=" in caplog.text
    finally:
        release.set()
        await asyncio.wait_for(stopped.wait(), 1)
