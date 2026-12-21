"""Compaction thrash breaker: repeated failing or ineffective compaction pauses
the automatic path while manual compaction keeps working."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from ginno_runtime import compaction as cmod
from ginno_runtime import context_activity, suggestions, usage_store
from ginno_runtime.compaction import (
    BREAKER_KIND,
    breaker_open,
    breaker_state,
    maybe_compact_history,
    note_compaction,
    reset_breaker,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean():
    cmod._BREAKER.clear()
    yield
    cmod._BREAKER.clear()


def _breaker_settings(**extra) -> dict:
    return {"compact_breaker_failures": 3, "compact_breaker_cooldown_s": 900, **extra}


# --------------------------------------------------------------------------- #
# state machine
# --------------------------------------------------------------------------- #
def test_opens_after_consecutive_failures_and_resets_on_success():
    settings = _breaker_settings()
    for _ in range(2):
        assert note_compaction("s", "failed", settings) is None
    assert breaker_open("s", settings) is False
    opened = note_compaction("s", "ineffective", settings, "est_after=9 threshold=1")
    assert opened["failures"] == 3 and opened["reason"] == "ineffective"
    assert breaker_open("s", settings) is True
    assert breaker_state("s") == {"failures": 3, "reason": "ineffective", "since": opened["since"]}
    # A closed breaker never announces twice; sessions are independent
    assert note_compaction("s", "failed", settings) is None
    assert (
        note_compaction("other", "failed", settings) is None
        and breaker_open("other", settings) is False
    )
    note_compaction("s", "ok", settings)
    assert breaker_open("s", settings) is False and breaker_state("s") is None


def test_manual_success_closes_the_breaker_but_counts_toward_it_when_failing():
    settings = _breaker_settings(compact_breaker_failures=2, compact_breaker_cooldown_s=0)
    note_compaction("s", "empty", settings)
    assert note_compaction("s", "failed", settings)["failures"] == 2
    assert breaker_open("s", settings) is True  # cooldown 0: stays closed until a success
    reset_breaker("s")
    assert breaker_open("s", settings) is False


def test_cooldown_goes_half_open_and_the_next_failure_reopens():
    settings = _breaker_settings(compact_breaker_cooldown_s=60)
    note_compaction("s", "failed", settings)
    note_compaction("s", "failed", settings)
    state = note_compaction("s", "failed", settings)
    assert breaker_open("s", settings) is True
    cmod._BREAKER["s"]["opened_at"] -= 61
    assert breaker_open("s", settings) is False  # one attempt is allowed again
    assert breaker_state("s") is None
    reopened = note_compaction("s", "failed", settings)
    assert reopened["failures"] == 3 and breaker_open("s", settings) is True  # it reopens at once


@pytest.mark.parametrize("sid,outcome", [("", "failed"), ("s", "nonsense")])
def test_empty_session_or_unknown_outcome_is_ignored(sid, outcome):
    assert note_compaction(sid, outcome, _breaker_settings()) is None
    assert breaker_open(sid, _breaker_settings()) is False


def test_invalid_limits_fall_back_to_defaults():
    assert cmod._breaker_limits(
        {"compact_breaker_failures": "x", "compact_breaker_cooldown_s": None}
    ) == (3, 900.0)
    assert cmod._breaker_limits(
        {"compact_breaker_failures": 0, "compact_breaker_cooldown_s": -5}
    ) == (1, 0.0)


def test_table_is_bounded_and_never_evicts_an_open_breaker(monkeypatch):
    monkeypatch.setattr(cmod, "_BREAKER_MAX_SESSIONS", 3)
    note_compaction("open", "failed", _breaker_settings(compact_breaker_failures=1))  # stays open
    note_compaction("a", "failed", _breaker_settings())  # closed: the oldest, evicted first
    note_compaction("b", "failed", _breaker_settings())
    assert note_compaction("c", "failed", _breaker_settings()) is None
    assert set(cmod._BREAKER) == {"open", "b", "c"} and breaker_open("open") is True

    # Every entry open: nothing can be evicted, so the new session is simply not tracked.
    for name in ("b", "c"):
        note_compaction(name, "failed", _breaker_settings(compact_breaker_failures=1))
    assert note_compaction("d", "failed", _breaker_settings(compact_breaker_failures=1)) is None
    assert "d" not in cmod._BREAKER and len(cmod._BREAKER) == 3


# --------------------------------------------------------------------------- #
# E3 — between turns
# --------------------------------------------------------------------------- #
async def _session(isolated_home, thread_id: str, summarizer, threshold: int = 10):
    from ginno_runtime.graph import build_graph
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    (isolated_home / "settings.json").write_text(
        json.dumps(
            {
                "context": {
                    "compact_threshold_tokens": threshold,
                    "compact_keep_turns": 1,
                    **_breaker_settings(),
                }
            }
        )
    )
    model = ScriptedChatModel(scripts=[script(text="reply " + "y" * 400)] * 20)
    graph = build_graph(model=model, project_slug="default", workspace="/tmp/ws")
    config = {"configurable": {"thread_id": thread_id, "project_slug": "default"}}
    for question in ("q1", "q2", "q3"):
        await graph.ainvoke({"messages": [HumanMessage(content=question)]}, config)
    return {
        "graph": graph,
        "model": summarizer,
        "project_slug": "default",
        "session_id": thread_id,
    }, config


async def _grow(session: dict, config: dict, turns: int = 2) -> None:
    """Add more turns so the next attempt has something older than the keep window."""
    for index in range(turns):
        await session["graph"].ainvoke(
            {"messages": [HumanMessage(content=f"extra-{index} " + "z" * 400)]}, config
        )


async def test_failing_summarizer_pauses_auto_compaction_but_not_manual(isolated_home):
    summarizer = AsyncMock()
    summarizer.ainvoke.side_effect = RuntimeError("summarizer down")
    session, config = await _session(isolated_home, "br-fail", summarizer)

    for _ in range(3):
        with pytest.raises(RuntimeError, match="summarizer down"):
            await maybe_compact_history(session, config)
    assert summarizer.ainvoke.await_count == 3
    assert breaker_open("br-fail") is True

    assert await maybe_compact_history(session, config) is None
    assert summarizer.ainvoke.await_count == 3  # the automatic path stopped trying

    with pytest.raises(RuntimeError):
        await maybe_compact_history(session, config, force=True)
    assert summarizer.ainvoke.await_count == 4  # manual /compact still runs

    [entry] = context_activity.history("default", "br-fail", [])
    assert (entry["kind"], entry["count"], entry["reason"]) == (BREAKER_KIND, 3, "failed")


async def test_manual_success_reopens_the_automatic_path(isolated_home):
    summarizer = AsyncMock()
    summarizer.ainvoke.side_effect = [RuntimeError("down")] * 3 + [AIMessage(content="摘要。")] * 5
    session, config = await _session(isolated_home, "br-manual", summarizer, threshold=3000)
    for _ in range(3):
        usage_store.record(
            input_tokens=5000,
            output_tokens=1,
            provider="p",
            model="m",
            source="chat",
            session_id="br-manual",
        )
        with pytest.raises(RuntimeError):
            await maybe_compact_history(session, config)
    assert breaker_open("br-manual") is True and summarizer.ainvoke.await_count == 3
    assert await maybe_compact_history(session, config) is None
    assert summarizer.ainvoke.await_count == 3

    # The user runs /compact: force bypasses the breaker and an effective result closes it.
    assert await maybe_compact_history(session, config, force=True) is not None
    assert breaker_open("br-manual") is False and breaker_state("br-manual") is None
    await _grow(session, config, 3)
    usage_store.record(
        input_tokens=5000,
        output_tokens=1,
        provider="p",
        model="m",
        source="chat",
        session_id="br-manual",
    )
    assert await maybe_compact_history(session, config) is not None
    assert summarizer.ainvoke.await_count == 5  # automatic compaction works again


async def test_ineffective_compaction_is_counted_until_it_pauses(isolated_home):
    summarizer = AsyncMock()
    summarizer.ainvoke.return_value = AIMessage(content="摘要。")
    session, config = await _session(isolated_home, "br-ineff", summarizer)
    for index in range(3):
        await _grow(session, config)
        assert await maybe_compact_history(session, config) is not None
        assert breaker_open("br-ineff") is (index == 2)
    assert breaker_state("br-ineff")["reason"] == "ineffective"
    summarizer.ainvoke.reset_mock()
    await _grow(session, config)
    assert await maybe_compact_history(session, config) is None
    summarizer.ainvoke.assert_not_called()

    [entry] = context_activity.history("default", "br-ineff", [])
    assert (
        entry["kind"] == BREAKER_KIND and entry["reason"] == "ineffective" and entry["count"] == 3
    )


async def test_effective_compaction_keeps_the_breaker_closed(isolated_home):
    from langchain_core.messages import AIMessage as Reply

    summarizer = AsyncMock()
    summarizer.ainvoke.return_value = Reply(content="摘要。")
    session, config = await _session(isolated_home, "br-ok", summarizer, threshold=3000)
    for _ in range(4):
        await _grow(session, config, 3)
        usage_store.record(
            input_tokens=5000,
            output_tokens=1,
            provider="p",
            model="m",
            source="chat",
            session_id="br-ok",
        )
        assert await maybe_compact_history(session, config) is not None
    assert breaker_open("br-ok") is False and "br-ok" not in cmod._BREAKER
    assert context_activity.history("default", "br-ok", []) == []


async def test_empty_summary_counts_as_failure(isolated_home):
    summarizer = AsyncMock()
    summarizer.ainvoke.return_value = AIMessage(content="")
    session, config = await _session(isolated_home, "br-empty", summarizer)
    for _ in range(2):
        assert await maybe_compact_history(session, config) is None
    assert breaker_open("br-empty") is False
    assert await maybe_compact_history(session, config) is None
    assert breaker_open("br-empty") is True and breaker_state("br-empty")["reason"] == "empty"


# --------------------------------------------------------------------------- #
# mid-turn node and suggestions
# --------------------------------------------------------------------------- #
async def test_mid_turn_node_skips_while_open(monkeypatch):
    from ginno_runtime.compaction import compact_check_node_factory

    model = AsyncMock()
    node = compact_check_node_factory(lambda: model)
    settings = {
        "compact_mid_turn": True,
        "compact_mid_headroom_tokens": 10,
        "compact_mid_trigger_margin_tokens": 0,
        "compact_mid_max_per_turn": 2,
        **_breaker_settings(),
    }
    import ginno_runtime.world_state as ws

    monkeypatch.setattr(ws, "context_settings", lambda: settings)
    monkeypatch.setattr(cmod, "estimate_messages_tokens", lambda m: 5000)
    monkeypatch.setattr(cmod, "_effective_compact_threshold", lambda s, sess: 5000)
    messages = [HumanMessage(content="old " + "x" * 300) for _ in range(20)]
    config = {"configurable": {"thread_id": "mid-br", "session_id": "mid-br"}}

    model.ainvoke.side_effect = RuntimeError("down")
    assert await node({"messages": messages}, config) == {}
    cmod.reset_mid_compact_state("mid-br")
    assert await node({"messages": messages}, config) == {}
    cmod.reset_mid_compact_state("mid-br")
    assert await node({"messages": messages}, config) == {}
    assert model.ainvoke.await_count == 3 and breaker_open("mid-br", settings) is True

    cmod.reset_mid_compact_state("mid-br")
    assert await node({"messages": messages}, config) == {}
    assert model.ainvoke.await_count == 3  # skipped without calling the model


def test_suggestion_explains_the_pause_next_to_the_overflow_hint(monkeypatch):
    meta = {"last_error": {"message": "Error code: 400 - context_length_exceeded"}}
    monkeypatch.setattr(suggestions, "_find_meta", lambda sid: (meta, "default"))
    [plain] = suggestions.suggestions_for("sug")["suggestions"]
    assert "暂停" not in plain["detail"]

    note_compaction("sug", "ineffective", _breaker_settings(compact_breaker_failures=1))
    [paused] = suggestions.suggestions_for("sug")["suggestions"]
    assert paused["id"] == "failure.context_length" and paused["action"] == {"type": "compact"}
    assert "自动压缩已暂停" in paused["detail"] and "压缩后上下文仍高于阈值" in paused["detail"]

    note_compaction("sug", "ok", _breaker_settings(compact_breaker_failures=1))
    [closed] = suggestions.suggestions_for("sug")["suggestions"]
    assert closed["detail"] == plain["detail"]


def test_breaker_entry_is_excluded_from_model_input_and_kept_for_ui(isolated_home, monkeypatch):
    monkeypatch.setenv("GINNO_HOME", str(isolated_home))
    context_activity.record(
        "default",
        "act-1",
        [{"id": "compaction-paused:1", "kind": BREAKER_KIND, "count": 3, "reason": "failed"}],
    )
    [row] = context_activity.history("default", "act-1", [])
    assert row["kind"] == BREAKER_KIND and row["count"] == 3 and time.time() - row["at"] < 5
