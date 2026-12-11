"""E2E: a summarizer that keeps failing pauses automatic compaction over the real WS flow."""

from __future__ import annotations

import pytest
import time

from conftest import events_of

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.compaction import BREAKER_KIND
from langchain_core.messages import AIMessage

from ginno_runtime.testing.fake_model import ScriptedChatModel

pytestmark = pytest.mark.e2e


def _settings_context(home, **overrides):
    sp = home / "settings.json"
    s = json.loads(sp.read_text()) if sp.exists() else {}
    s.setdefault("context", {}).update({"compaction_enabled": True, "compact_threshold_tokens": 10,
                                        "compact_keep_turns": 1, "compact_mid_turn": False, "compact_breaker_failures": 3,
                                        "compact_breaker_cooldown_s": 900}, **overrides)
    sp.write_text(json.dumps(s))


def _history(client, sid):
    return client.get(f"/api/sessions/{sid}/history").json()


class _Model(ScriptedChatModel):
    """Answers chat turns; fails every summarization until told otherwise.

    The session model also serves titles and other side calls, so the behaviour
    is keyed on the request (the summarizer prompt), not on call order."""

    summarizer_ok: bool = False
    summaries: int = 0

    def _next(self, messages=None):
        last = messages[-1] if messages else None
        if str(getattr(last, "content", "")).startswith(("Summarize the following", "请总结以下对话")):
            object.__setattr__(self, "summaries", self.summaries + 1)
            if not self.summarizer_ok:
                raise RuntimeError("summarizer down")
            return AIMessage(content="manual summary")
        return AIMessage(content="ok")


def test_repeated_summarizer_failure_pauses_auto_compaction(create_session, ws_conv, client, isolated_home):
    _settings_context(isolated_home)
    model = _Model()
    sid = create_session(model, agent_id="dev")
    def ask(turn: int) -> list:
        with ws_conv(sid) as conv:
            conv.invoke(f"question-{turn}")
            return conv.recv_until("message.end", "error")

    for turn in range(10):
        events = ask(turn)
        assert not events_of(events, "error")
        assert "".join(ev["content"] for ev in events_of(events, "token.delta")) == "ok"
        if model.summaries == 3:
            break
    assert model.summaries == 3, "three summarizer attempts must happen"
    events = ask(99)
    assert not events_of(events, "error") and model.summaries == 3  # the breaker stopped the retries

    history = client.get(f"/api/sessions/{sid}/history").json()
    [entry] = history["context_activity"]
    assert (entry["kind"], entry["count"], entry["reason"]) == (BREAKER_KIND, 3, "failed")

    # Manual compaction is not blocked by the breaker; it runs in the background
    # and its success closes it.
    model.summarizer_ok = True
    with ws_conv(sid) as conv:
        conv.invoke("/compact")
        events = conv.recv_until("message.end", "error")
    assert not events_of(events, "error")
    deadline = time.monotonic() + 10
    while model.summaries < 4 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert model.summaries == 4  # the breaker never blocks an explicit /compact
