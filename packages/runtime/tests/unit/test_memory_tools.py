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


SID = "memory-session"


@pytest.fixture
def session_tools(isolated_home):
    # 工具按会话归属解析 scope：会话必须真实登记并绑定 dev（未登记的 sid 一律拒绝）。
    from ginno_runtime.agents import registry as agents_reg
    from ginno_runtime.server_shared import _SESSIONS

    agents_reg.ensure_seeded()
    # 这组用例验证「先审」写入去向下的工具语义（显式保存进候选、提炼进待审）；全自动见 test_memory_p1_auto_integration.py
    agents_reg.update_agent("dev", {"memory_policy": dict(agents_reg.LEGACY_MEMORY_POLICY)})
    _SESSIONS[SID] = {"agent_id": "dev", "type": "main"}
    return {tool.name: tool for tool in build_memory_tools(SID)}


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
    # 先审：接受必须带人工改写后的内容；样本原文（草稿正文）不能直接成为长期记忆
    assert accept_agent_draft("dev", draft["id"])["error"] == "content_required"
    assert agent_store("dev").entries() == []
    accepted = accept_agent_draft("dev", draft["id"], content="- Prefers Jasmine tea, no sugar")
    assert accepted["ok"] and accepted["cleared"] == 4
    assert read_pool("dev") == [] and read_pool() == []
    entry = agent_store("dev").get(accepted["entry_id"])
    assert entry is not None and entry.actor == "distill" and entry.text == "- Prefers Jasmine tea, no sugar"
    # 已接受条目可被 dev 检索到，writer 检索不到
    assert recall.invoke({"query": "jasmine"}, config)["hits"][0]["scope"] == "private"
    assert recall.invoke({"query": "jasmine"}, {"configurable": {"agent_id": "writer"}})["hits"] == []


@pytest.mark.asyncio
async def test_unresolvable_identity_writes_nowhere(session_tools):
    """P06：身份解析不出（角色不存在 / 会话未登记）→ 不落任何池、不生成任何草稿。
    旧的「无身份落全局池 + LLM 全局草稿」路径已收回：证据不足不写入。"""
    from ginno_runtime.server_shared import _SESSIONS

    config = {"configurable": {"agent_id": "ghost-agent"}}
    result = await session_tools["memory_save"].ainvoke({"text": "Prefers Jasmine tea"}, config)
    assert result == {"ok": False, "error": "identity_denied"}
    assert await session_tools["memory_summarize"].ainvoke({}, config) == {"ok": False, "error": "identity_denied"}
    assert read_pool() == [] and read_pool("dev") == []
    assert session_tools["memory_recall"].invoke({"query": "jasmine"}, config)["private_readable"] is False
    # 会话已登记但 sid 任何登记处都查不到：同样拒绝（禁止凭请求体自报身份读写）
    _SESSIONS.pop(SID)
    orphan = {tool.name: tool for tool in build_memory_tools(SID)}
    denied = await orphan["memory_save"].ainvoke({"text": "x"}, {"configurable": {"agent_id": "dev"}})
    assert denied == {"ok": False, "error": "identity_denied"} and read_pool("dev") == []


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
    assert [row["content"] for row in read_pool("dev")] == ["Queued separately"]  # 落绑定角色私有池，不进全局池
    assert read_pool() == []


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


@pytest.mark.asyncio
async def test_memory_save_follows_write_target(session_tools, monkeypatch):
    """write_target 必须有运行时差异（此前只存不用）：
    review（默认）→ 只进本人候选池，条目零写入；agent → 直接成为本人私有条目。"""
    from ginno_runtime.agents import registry as agents_reg
    from ginno_runtime.memory.scope import resolve_scope
    from ginno_runtime.memory.store import agent_store

    config = {"configurable": {"agent_id": "dev"}}
    assert agents_reg.get_agent("dev").to_dict()["memory_policy"]["write_target"] == "review"  # 默认先审
    scope = resolve_scope(SID, actor_agent_id="dev")
    assert scope.direct_save is False and scope.auto_save is False
    queued = await session_tools["memory_save"].ainvoke({"text": "Prefers Jasmine tea"}, config)
    assert queued["status"] == "queued" and queued["target"] == "agent" and "entry_id" not in queued
    assert [e["content"] for e in read_pool("dev")] == ["Prefers Jasmine tea"]
    assert agent_store("dev").entries() == []

    agents_reg.update_agent("dev", {"memory_policy": {"write_target": "agent", "capture": "auto-save"}})
    scope = resolve_scope(SID, actor_agent_id="dev")
    assert scope.direct_save is True and scope.auto_save is True
    assert scope.to_dict()["write_target"] == "agent"
    saved = await session_tools["memory_save"].ainvoke({"text": "No sugar"}, config)
    assert saved["ok"] and saved["status"] == "saved" and saved["target"] == "agent"
    entry = agent_store("dev").get(saved["entry_id"])
    assert entry is not None and entry.text == "No sugar" and entry.actor == "agent" and entry.source_session == SID
    assert [e["content"] for e in read_pool("dev")] == ["Prefers Jasmine tea"]  # 直接保存不经过候选池
    assert session_tools["memory_recall"].invoke({"query": "sugar"}, config)["hits"][0]["scope"] == "private"
    assert agent_store("writer").entries() == []  # 他人零写入

    # 团队范围 / 身份不明：write_target=agent 也不得直写
    from ginno_runtime.server_shared import _SESSIONS

    _SESSIONS["mem-team-main"] = {"agent_id": "dev", "type": "team"}
    assert resolve_scope("mem-team-main", actor_agent_id="dev").direct_save is False
    assert resolve_scope("mem-ghost", actor_agent_id="ghost-agent").direct_save is False
