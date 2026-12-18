"""P2/P4 Agent tools reuse the approved memory and Wiki authorities."""

from __future__ import annotations

import pytest

from ginno_runtime import paths
from ginno_runtime.knowledge import semantic
from ginno_runtime.knowledge.config import update_knowledge_config
from ginno_runtime.memory.pool import read_pool
from ginno_runtime.memory.summarize import apply_draft, auto_apply_draft, read_draft
from ginno_runtime.testing.fake_model import ScriptedChatModel, script
from ginno_runtime.tools.memory_tools import build_memory_tools

pytestmark = pytest.mark.unit


@pytest.fixture
def session_tools(isolated_home):
    return {tool.name: tool for tool in build_memory_tools("memory-session")}


@pytest.mark.asyncio
async def test_save_distills_into_the_bound_agents_private_review(session_tools, monkeypatch):
    monkeypatch.setattr("ginno_runtime.memory.agent_drafts.MIN_DRAFT_SAMPLES", 4)
    """P06：绑定 dev 的会话保存 → 只进 dev 的私有池；提炼进 dev 自己的待审区，
    全局池 / 全局草稿队列零写入；接受后成为 dev 的私有条目。"""
    from ginno_runtime.memory.agent_drafts import accept_agent_draft, list_agent_drafts
    from ginno_runtime.memory.store import agent_store

    config = {"configurable": {"agent_id": "dev"}}
    recall = session_tools["memory_recall"]
    result = await session_tools["memory_save"].ainvoke(
        {"text": "Prefers Jasmine tea", "tags": ["preferences", "preferences"]}, config,
    )
    assert result["status"] == "queued"
    assert recall.invoke({"query": "jasmine"}, config)["hits"] == []  # 待审，未入选
    assert read_pool("dev")[0]["tags"] == ["preferences"]
    assert read_pool("dev")[0]["agent_id"] == "dev"
    assert read_pool("dev")[0]["scope"] == "agent"
    assert read_pool() == []  # 全局池零写入
    assert read_pool("writer") == []  # 他人私有池零写入
    for text in ("Prefers loose leaf", "Brews 3 minutes"):
        await session_tools["memory_save"].ainvoke({"text": text}, config)
    too_small = await session_tools["memory_summarize"].ainvoke({}, config)
    assert too_small["status"] == "no_draft" and too_small["pool_entries"] == 3
    await session_tools["memory_save"].ainvoke({"text": "No sugar"}, config)
    draft = await session_tools["memory_summarize"].ainvoke({}, config)
    assert draft["status"] == "pending_review", draft
    from ginno_runtime.memory.summarize import has_draft

    assert not has_draft()  # 全局草稿队列零写入
    pending = list_agent_drafts("dev", status="pending")
    assert [d["id"] for d in pending] == [draft["id"]]
    assert pending[0]["sample_ids"] and len(pending[0]["sample_ids"]) == 4
    accepted = accept_agent_draft("dev", draft["id"])
    assert accepted["ok"] and accepted["cleared"] == 4
    assert read_pool("dev") == [] and read_pool() == []
    entry = agent_store("dev").get(accepted["entry_id"])
    assert entry is not None and entry.actor == "distill" and "Jasmine" in entry.text
    # 已接受条目可被 dev 检索到，writer 检索不到
    assert recall.invoke({"query": "jasmine"}, config)["hits"][0]["scope"] == "private"
    assert recall.invoke({"query": "jasmine"}, {"configurable": {"agent_id": "writer"}})["hits"] == []


@pytest.mark.asyncio
async def test_legacy_unbound_session_keeps_global_review_flow(session_tools, monkeypatch):
    """旧数据路径：身份无法解析（agent 不存在）时沿用全局池 + LLM 草稿 + 人工审核。"""
    monkeypatch.setattr(
        "ginno_runtime.memory.summarize.build_model",
        lambda *_: ScriptedChatModel(scripts=[script(text="## Preferences\n- Prefers Jasmine tea")]),
    )
    config = {"configurable": {"agent_id": "ghost-agent"}}
    recall = session_tools["memory_recall"]
    result = await session_tools["memory_save"].ainvoke({"text": "Prefers Jasmine tea"}, config)
    assert result["status"] == "queued"
    assert read_pool()[0]["agent_id"] == "ghost-agent"
    draft = await session_tools["memory_summarize"].ainvoke({}, config)
    assert draft["status"] == "pending_review", draft
    assert auto_apply_draft(draft["id"]) == {"ok": False, "error": "review_required"}
    assert apply_draft(draft_id=draft["id"])["ok"]
    assert "Jasmine" in recall.invoke({"query": "jasmine"}, config)["hits"][0]["text"]


@pytest.mark.asyncio
async def test_forget_selects_one_block_keeps_pool_and_guards_version(session_tools):
    original = "## Preferences\n- Prefers Jasmine tea\n- Prefers Oolong tea\n"
    paths.memory_index_path().write_text(original, encoding="utf-8")
    await session_tools["memory_save"].ainvoke({"text": "Queued separately"})
    lookup = session_tools["memory_recall"]
    old_id = lookup.invoke({"query": "jasmine"})["hits"][0]["memory_id"]
    forget = session_tools["memory_forget"]
    paths.memory_index_path().write_text(original + "\n", encoding="utf-8")
    assert (await forget.ainvoke({"memory_id": old_id}))["error"] == "memory_changed_or_missing"

    current_id = lookup.invoke({"query": "jasmine"})["hits"][0]["memory_id"]
    proposal = await forget.ainvoke({"memory_id": current_id})
    assert proposal["status"] == "pending_review"
    assert paths.memory_index_path().read_text() == original + "\n"
    assert "Jasmine" not in read_draft(proposal["id"])["draft"]
    assert auto_apply_draft(proposal["id"])["error"] == "review_required"
    paths.memory_index_path().write_text(original + "\n\n", encoding="utf-8")
    assert apply_draft(draft_id=proposal["id"])["error"] == "memory_changed"
    paths.memory_index_path().write_text(original + "\n", encoding="utf-8")
    assert apply_draft(draft_id=proposal["id"])["ok"]
    assert "Oolong" in paths.memory_index_path().read_text()
    assert lookup.invoke({"query": "jasmine"})["hits"] == []
    assert [row["content"] for row in read_pool()] == ["Queued separately"]


def test_recall_private_memory_and_optional_semantics(session_tools, monkeypatch):
    paths.memory_index_path().write_text("## Equipment\n- Use the espresso machine.", encoding="utf-8")
    private = paths.agent_memory_index_path("dev")
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_text("## Preferences\n- Prefer pumpernickel for reviews.", encoding="utf-8")
    recall = session_tools["memory_recall"]
    result = recall.invoke({"query": "pumpernickel"}, {"configurable": {"agent_id": "dev"}})
    assert result["hits"][0]["scope"] == "private"
    assert recall.invoke({"query": "pumpernickel"}, {"configurable": {"agent_id": "writer"}})["hits"] == []

    class Vector(list):
        def tolist(self):
            return self

    class Encoder:
        def __init__(self, _name):
            pass

        def encode(self, texts, **_kwargs):
            return [Vector([1.0, 0.0] if "espresso" in text or text == "coffee maker" else [0.0, 1.0]) for text in texts]

    monkeypatch.setattr(semantic, "_ST", Encoder)
    update_knowledge_config({"use_semantic": True})
    assert "espresso" in recall.invoke({"query": "coffee maker"})["hits"][0]["text"]
    assert not (paths.home() / "vectorstore").exists()
    monkeypatch.setattr(semantic, "_ST", None)
    assert recall.invoke({"query": "espresso"})["hits"]
    assert recall.invoke({"query": "coffee maker"})["hits"] == []


def test_config_listing_has_read_tools_only(isolated_home):
    tools = {tool.name: tool for tool in build_memory_tools(None)}
    assert set(tools) == {"memory_recall", "obsidian_recall"}
    assert "config" not in tools["memory_recall"].tool_call_schema.model_json_schema()["properties"]


def test_obsidian_recall_uses_semantic_results_and_reuses_turn_source(session_tools, kb_vault, monkeypatch):
    from ginno_runtime.knowledge import citations

    class WikiScores:
        ready = True

        def scores(self, query):
            assert query == "access control"
            return {"Ginno/Wiki/concepts/permission.md": 0.9}

    update_knowledge_config({"use_semantic": True})
    monkeypatch.setattr("ginno_runtime.tools.memory_tools.get_semantic_index", lambda cfg, entries: WikiScores())
    citations.begin_turn_sources("memory-session")
    try:
        recall = session_tools["obsidian_recall"]
        first = recall.invoke({"query": "access control"})["hits"]
        second = recall.invoke({"query": "access control"})["hits"]
        assert first[0]["title"] == "LangGraph 权限节点"
        assert first[0]["source_id"] == second[0]["source_id"] == "s1"
        assert len(citations.peek_turn_sources("memory-session")) == 1
    finally:
        citations.end_turn_sources("memory-session")
