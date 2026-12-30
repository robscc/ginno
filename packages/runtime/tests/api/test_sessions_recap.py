"""API tests for the session recap endpoints (GET cached / POST generate)."""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage

from ginno_runtime import recap
from ginno_runtime.session_meta import _session_meta_patch
from ginno_runtime.testing.fake_model import ScriptedChatModel, script

pytestmark = pytest.mark.api


class FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(content=reply)


def _pin_model(sid: str) -> None:
    _session_meta_patch("default", sid, {"provider": "custom", "model": "fake"}, touch=False)


def _turns(*specs):
    return [
        {
            "turn_id": tid,
            "entries": [{"role": "user", "text": user, "turn_id": tid}]
            + ([{"role": "assistant", "text": assistant, "turn_id": tid}] if assistant else []),
        }
        for tid, user, assistant in specs
    ]


def test_recap_get_empty_generate_and_cached(client, create_session, monkeypatch):
    sid = create_session(ScriptedChatModel(scripts=[script(text="ok")]))
    _pin_model(sid)
    turns = _turns(("t1", "修复登录失败", "已定位重试竞态。"))
    model = FakeModel([json.dumps({"summary": "修复登录重试竞态。", "next_steps": ["补测试"]})])
    monkeypatch.setattr(recap, "_load_visible_turns_sync", lambda slug, s, meta: turns)
    monkeypatch.setattr(recap, "build_model", lambda provider, model_name=None, **kw: model)

    assert client.get(f"/api/sessions/{sid}/recap").json() == {"ok": True, "recap": None}

    r = client.post(f"/api/sessions/{sid}/recap", json={"trigger": "manual"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["outcome"] == "success" and body["cached"] is False
    assert body["recap"]["summary"] == "修复登录重试竞态。"
    assert body["recap"]["next_steps"] == ["补测试"]
    assert body["recap"]["covered_turn_ids"] == ["t1"]
    assert model.calls == 1

    cached = client.get(f"/api/sessions/{sid}/recap").json()
    assert cached["recap"]["summary"] == "修复登录重试竞态。"

    # Same content again: cached, no model call (auto and manual alike).
    again = client.post(f"/api/sessions/{sid}/recap", json={"trigger": "auto"}).json()
    assert again["outcome"] == "cached" and again["cached"] is True
    assert model.calls == 1

    # New turn -> generated again, covering both turns.
    turns.append(
        {"turn_id": "t2", "entries": [{"role": "user", "text": "合并吧", "turn_id": "t2"}]}
    )
    model.replies.append(json.dumps({"summary": "准备合并。", "next_steps": ["合并 PR"]}))
    newer = client.post(f"/api/sessions/{sid}/recap", json={"trigger": "auto"}).json()
    assert newer["outcome"] == "success" and newer["recap"]["covered_turn_ids"] == ["t1", "t2"]
    assert model.calls == 2


def test_recap_failure_returns_200_and_keeps_cache(client, create_session, monkeypatch):
    sid = create_session(ScriptedChatModel(scripts=[script(text="ok")]))
    _pin_model(sid)
    turns = _turns(("t1", "问题", "回答"))
    monkeypatch.setattr(recap, "_load_visible_turns_sync", lambda slug, s, meta: turns)
    monkeypatch.setattr(
        recap,
        "build_model",
        lambda provider, model_name=None, **kw: FakeModel([RuntimeError("boom")]),
    )
    r = client.post(f"/api/sessions/{sid}/recap", json={"trigger": "manual"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and body["outcome"] == "generation_failed"
    assert client.get(f"/api/sessions/{sid}/recap").json()["recap"] is None


def test_recap_validation_and_unknown_session(client):
    assert client.get("/api/sessions/nope/recap").status_code == 404
    assert client.post("/api/sessions/nope/recap", json={}).status_code == 404


def test_recap_rejects_bad_trigger(client, create_session):
    sid = create_session(ScriptedChatModel(scripts=[script(text="ok")]))
    r = client.post(f"/api/sessions/{sid}/recap", json={"trigger": "scheduled"})
    assert r.status_code == 422


def test_recap_usage_is_not_session_context():
    from ginno_runtime.usage import NON_CONTEXT_SOURCES

    assert "recap" in NON_CONTEXT_SOURCES
