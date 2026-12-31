"""Unit tests for session recap (visible turns, budget, dedupe, cache)."""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage

from ginno_runtime import recap

pytestmark = pytest.mark.unit


class FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list = []

    async def ainvoke(self, messages):
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(content=reply)


def _turns(*specs):
    """specs: (turn_id, user_text, assistant_text)"""
    out = []
    for turn_id, user, assistant in specs:
        entries = [{"role": "user", "text": user, "turn_id": turn_id}]
        if assistant:
            entries.append({"role": "assistant", "text": assistant, "turn_id": turn_id})
        out.append({"turn_id": turn_id, "entries": entries})
    return out


def _patch(monkeypatch, *, meta, turns, model):
    meta_box = dict(meta)
    patches: list = []

    monkeypatch.setattr(recap, "_find_meta", lambda sid: (meta_box, "default"))

    def load(slug, sid, m):
        return turns() if callable(turns) else turns

    monkeypatch.setattr(recap, "_load_visible_turns_sync", load)

    def persist(slug, sid, patch, **kw):
        patches.append((slug, sid, patch))
        meta_box.update(patch)
        return dict(meta_box)

    monkeypatch.setattr(recap, "_session_meta_patch", persist)
    monkeypatch.setattr(recap, "build_model", lambda provider, model_name=None, **kw: model)
    return meta_box, patches


def test_rows_to_turns_keeps_visible_text_only():
    rows = [
        {"role": "system", "blocks": [{"kind": "context", "text": "context chip"}]},
        {
            "role": "user",
            "turnId": "t1",
            "blocks": [
                {"kind": "file", "name": "a.py"},
                {"kind": "text", "text": "修复登录失败"},
            ],
        },
        {
            "role": "assistant",
            "turnId": "t1",
            "blocks": [
                {"kind": "thinking", "text": "secret reasoning"},
                {"kind": "tool", "name": "bash", "content": "huge tool output"},
                {"kind": "text", "text": "已定位到重试竞态。"},
                {"kind": "text", "text": "下一步补测试。"},
            ],
        },
        {"role": "user", "turnId": "t2", "blocks": [{"kind": "text", "text": "继续"}]},
        {
            "role": "assistant",
            "turnId": "t2",
            "blocks": [{"kind": "tool", "name": "bash", "content": "x"}],
        },
    ]
    turns = recap._rows_to_turns(rows)
    assert [t["turn_id"] for t in turns] == ["t1", "t2"]
    assert turns[0]["entries"] == [
        {"role": "user", "text": "修复登录失败", "turn_id": "t1"},
        {"role": "assistant", "text": "已定位到重试竞态。\n下一步补测试。", "turn_id": "t1"},
    ]
    # tool-only assistant row contributes nothing; the user row stands alone
    assert turns[1]["entries"] == [{"role": "user", "text": "继续", "turn_id": "t2"}]


def test_select_uncovered_turns():
    turns = _turns(("t1", "一", "a"), ("t2", "二", "b"), ("t3", "三", "c"))
    assert [t["turn_id"] for t in recap.select_uncovered_turns(turns, ["t1", "t2"])] == ["t3"]
    assert recap.select_uncovered_turns(turns, []) == turns
    # unknown ids (e.g. from a rewritten/compacted checkpoint) don't hide new turns
    assert [t["turn_id"] for t in recap.select_uncovered_turns(turns, ["gone"])] == [
        "t1",
        "t2",
        "t3",
    ]


def test_budget_turns_keeps_tail_and_utf8_boundaries():
    long_text = "头" + "😀" * 4000
    turns = _turns(("t1", long_text, "尾巴" * 4000))
    entries = recap.budget_turns(turns, max_bytes=2000)
    assert entries, "budget must keep something for one long turn"
    for entry in entries:
        entry["text"].encode("utf-8")  # strict decode already happened in _tail_bytes
        assert len(entry["text"]) < len(long_text)
    total = sum(len(e["text"].encode("utf-8")) for e in entries)
    assert total <= 2000


def test_budget_turns_drops_oldest_turns_first():
    turns = _turns(
        ("t1", "旧" * 3000, "旧答案" * 3000),
        ("t2", "中" * 3000, "中答案" * 3000),
        ("t3", "最新问题", "最新回答"),
    )
    overhead = len(recap.RECAP_SYSTEM_PROMPT.encode()) + len(recap.RECAP_USER_INSTRUCTION.encode())
    # 6 entries share 120 bytes (~20 < 32) -> drop t1; 4 entries share 30 (<32) -> drop t2;
    # 2 entries share 60 -> keep only the newest turn.
    entries = recap.budget_turns(turns, max_bytes=overhead + 120)
    assert [e["text"] for e in entries] == ["最新问题", "最新回答"]


def test_parse_recap_output():
    good = recap.parse_recap_output(
        json.dumps(
            {"summary": "修复登录重试竞态。", "next_steps": ["补测试", "  ", "合并 PR"]},
            ensure_ascii=False,
        )
    )
    assert good == {"summary": "修复登录重试竞态。", "next_steps": ["补测试", "合并 PR"]}
    fenced = recap.parse_recap_output('```json\n{"summary": "S", "next_steps": "一步"}\n```')
    assert fenced == {"summary": "S", "next_steps": ["一步"]}
    # prose fallback: summary only, never fails on a formatting slip
    assert recap.parse_recap_output("正在部署灰度。下一步验证。") == {
        "summary": "正在部署灰度。下一步验证。",
        "next_steps": [],
    }
    assert recap.parse_recap_output("") is None
    assert recap.parse_recap_output('{"summary": "  "}') is None
    capped = recap.parse_recap_output(
        json.dumps({"summary": "x" * 2000, "next_steps": [f"step{i}" for i in range(10)]})
    )
    assert len(capped["summary"]) == recap.RECAP_SUMMARY_MAX_CHARS
    assert len(capped["next_steps"]) == recap.RECAP_MAX_STEPS


async def test_generate_recap_success_dedupe_and_new_turn(monkeypatch):
    reply = json.dumps(
        {"summary": "修复登录重试竞态。", "next_steps": ["补测试"]}, ensure_ascii=False
    )
    model = FakeModel([reply, reply])
    turns = _turns(("t1", "修复登录失败", "已定位到重试竞态。"), ("t2", "继续", "准备补测试"))
    meta, patches = _patch(
        monkeypatch,
        meta={"provider": "custom", "model": "fake", "agent_id": "dev"},
        turns=lambda: turns,
        model=model,
    )

    first = await recap.generate_recap("s1", "manual")
    assert first["ok"] is True and first["outcome"] == "success" and first["cached"] is False
    assert first["recap"]["summary"] == "修复登录重试竞态。"
    assert first["recap"]["next_steps"] == ["补测试"]
    assert first["recap"]["covered_turn_ids"] == ["t1", "t2"]
    assert first["recap"]["trigger"] == "manual"
    assert len(model.calls) == 1
    assert patches and patches[-1][2]["recap"]["summary"] == "修复登录重试竞态。"

    # No new turns: cached result, no second model call (manual or auto).
    second = await recap.generate_recap("s1", "manual")
    assert second["outcome"] == "cached" and second["cached"] is True
    assert second["recap"]["generated_at"] == first["recap"]["generated_at"]
    auto = await recap.generate_recap("s1", "auto")
    assert auto["outcome"] == "cached" and len(model.calls) == 1

    # A new turn sends only that turn plus the previous recap as context.
    turns.append(
        {"turn_id": "t3", "entries": [{"role": "user", "text": "合并吧", "turn_id": "t3"}]}
    )
    third = await recap.generate_recap("s1", "auto")
    assert third["outcome"] == "success" and len(model.calls) == 2
    human = str(model.calls[1][1].content)
    assert "修复登录重试竞态。" in human  # previous recap carried forward
    assert "合并吧" in human  # new turn
    assert "修复登录失败" not in human  # already summarized turn not re-sent
    assert third["recap"]["covered_turn_ids"] == ["t1", "t2", "t3"]


async def test_generate_recap_auto_hash_cache_skips_billing(monkeypatch):
    turns = _turns(("t1", "问题", "回答"))
    model_name = "fake"
    previous = "旧回顾"
    entries = recap.budget_turns(turns, previous=previous)
    digest = recap.recap_content_hash(model_name, entries, previous)
    cached = {
        "summary": previous,
        "next_steps": [],
        "generated_at": 100,
        "trigger": "manual",
        "covered_turn_ids": [],  # legacy recap without coverage
        "content_hash": digest,
    }
    model = FakeModel([json.dumps({"summary": "新回顾", "next_steps": []})])
    _patch(
        monkeypatch,
        meta={"provider": "custom", "model": model_name, "recap": cached},
        turns=turns,
        model=model,
    )
    auto = await recap.generate_recap("s1", "auto")
    assert auto["outcome"] == "cached" and auto["cached"] is True
    assert auto["recap"]["summary"] == "旧回顾"
    assert model.calls == []
    # Manual is explicit intent: bypasses the auto cache and regenerates.
    manual = await recap.generate_recap("s1", "manual")
    assert manual["outcome"] == "success" and len(model.calls) == 1


async def test_generate_recap_failure_is_non_blocking(monkeypatch):
    model = FakeModel([RuntimeError("provider down")])
    meta, patches = _patch(
        monkeypatch,
        meta={"provider": "custom", "model": "fake"},
        turns=_turns(("t1", "问题", "回答")),
        model=model,
    )
    out = await recap.generate_recap("s1", "manual")
    assert out["ok"] is False and out["outcome"] == "generation_failed"
    assert patches == [] and "recap" not in meta

    # no provider/model configured -> model_unavailable, still no exception
    _patch(monkeypatch, meta={"provider": "", "model": ""}, turns=[], model=FakeModel([]))
    out2 = await recap.generate_recap("s1", "auto")
    assert out2["ok"] is False and out2["outcome"] == "model_unavailable"

    # no visible turns -> insufficient_context (ok, no model call)
    model3 = FakeModel([])
    _patch(monkeypatch, meta={"provider": "custom", "model": "fake"}, turns=[], model=model3)
    out3 = await recap.generate_recap("s1", "auto")
    assert out3["ok"] is True and out3["outcome"] == "insufficient_context"
    assert model3.calls == []


def test_turns_from_langchain_messages_keeps_visible_text():
    from langchain_core.messages import HumanMessage

    messages = [
        HumanMessage(content="第一问", id="h1"),
        AIMessage(content="第一答", id="a1"),
        HumanMessage(content="第二问", id="h2"),
        AIMessage(content="第二答", id="a2"),
    ]
    turns = recap._turns_from_messages(messages, {"agent_id": None}, "default", "s1")
    assert [[(e["role"], e["text"]) for e in t["entries"]] for t in turns] == [
        [("user", "第一问"), ("assistant", "第一答")],
        [("user", "第二问"), ("assistant", "第二答")],
    ]
    assert len({t["turn_id"] for t in turns}) == 2


async def test_generate_recap_skips_scripted_models_in_fake_llm(monkeypatch):
    model = FakeModel([json.dumps({"summary": "x", "next_steps": []})])
    _patch(
        monkeypatch,
        meta={"provider": "custom", "model": "fake"},
        turns=_turns(("t1", "问题", "回答")),
        model=model,
    )
    monkeypatch.setenv("GINNO_FAKE_LLM", "1")
    out = await recap.generate_recap("s1", "manual")
    assert out["ok"] is False and out["outcome"] == "model_unavailable"
    assert model.calls == []


@pytest.mark.parametrize("trigger", ["auto", "manual"])
async def test_recap_override_and_stale_selection(monkeypatch, trigger):
    from ginno_runtime import settings_store

    choice = {"provider": "recaps", "model": "lite"}
    config = {"id": "recaps", "enabled": True, "models": ["lite", "other"]}
    settings_store.update(lambda _: {"model_configs": [config], "recap_model": choice})
    model = FakeModel(['{"summary":"fresh","next_steps":[]}'])
    old = {"summary": "old", "model": "chat/lite", "covered_turn_ids": ["t1"]}
    meta, _ = _patch(monkeypatch, meta={"provider": "chat", "model": "lite", "recap": old},
                     turns=_turns(("t1", "question", "answer")), model=model)
    calls = []

    def build(provider, name, **kw):
        calls.append((provider, name))
        return model

    monkeypatch.setattr(recap, "build_model", build)
    result = await recap.generate_recap("override", trigger)
    assert result["recap"]["model"] == "recaps/lite"
    assert result["recap"]["summary"] == "fresh"
    assert meta["provider"] == "chat"
    assert (await recap.generate_recap("override", trigger))["cached"]
    settings_store.update(lambda data: {**data, "model_configs": [{**config, "enabled": False}]})
    failed = await recap.generate_recap("override", trigger)
    assert failed["outcome"] == "model_unavailable" and failed["recap"] == result["recap"]
    assert calls == [("recaps", "lite")]
