"""A failed /compact ends its active status exactly once."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from ginno_runtime import context_activity
from ginno_runtime.commands.session_cmds import _compact_async_handler
from ginno_runtime.subagent_plan import run_background_command

pytestmark = pytest.mark.unit


class _FakeGraph:
    """Minimal graph stand-in: one snapshot, no live turn."""

    def __init__(self, msgs):
        self._snap = SimpleNamespace(values={"messages": msgs}, next=None)

    async def aget_state(self, config):
        return self._snap

    async def aupdate_state(self, config, update, **kwargs):
        raise RuntimeError("fixture save failed")


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("write_fails", [False, True], ids=["summarizer-failure", "write-failure"])
async def test_compact_failure_done_event_sent_exactly_once(monkeypatch, isolated_home, background, write_fails):
    events: list[tuple[str, dict]] = []

    async def fake_push_session_event(sid, event, payload, turn_id=None):
        events.append((event, payload))

    # Handlers import these lazily inside the function body → patch the source
    # module attributes; each late import picks up the patched reference.
    monkeypatch.setattr(
        "ginno_runtime.server_shared._push_session_event", fake_push_session_event
    )
    monkeypatch.setattr("ginno_runtime.subagent_plan._push_session_event", fake_push_session_event)
    monkeypatch.setattr(
        "ginno_runtime.world_state.context_settings",
        lambda: {"compact_keep_turns": 1},
    )
    monkeypatch.setattr(
        "ginno_runtime.microcompact.maybe_microcompact_history",
        AsyncMock(return_value=None),
    )

    graph = _FakeGraph([HumanMessage(content=f"q{i}", id=f"h{i}") for i in range(2)])
    summary = AsyncMock(return_value=AIMessage(content="Summary")) if write_fails else AsyncMock(side_effect=RuntimeError("boom"))
    session = {
        "session_id": "cc-done-1", "graph": graph, "project_slug": "default",
        "model": SimpleNamespace(ainvoke=summary),
    }
    if background:
        await run_background_command(session, "compact", "", "command")
        event, receipt = events[-1]
        assert event == "notice" and receipt["compaction_outcome"] == "failed"
        out = receipt["message"]
        record, = receipt["activity"]
        assert record["outcome"] == "failed" and record["detail"] == out
        assert context_activity.history("default", "cc-done-1", []) == [record]
    else:
        out = await _compact_async_handler(session=session)

    assert "Compaction failed" in out or "压缩失败" in out
    phases = [payload for event, payload in events if event == "context.compacting"]
    assert [phase["stage"] for phase in phases] == ["summarizing", *(["writing"] if write_fails else []), "done"]
    assert len({phase["started_at"] for phase in phases}) == 1
    summary.assert_awaited_once()
