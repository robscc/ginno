"""Agent tools for reviewing and retrieving local memory and Wiki notes."""

from __future__ import annotations

import asyncio
import logging

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from ..knowledge import citations, usage
from ..knowledge.config import load_knowledge_config
from ..knowledge.documents import vault_id
from ..knowledge.indexer import get_indexer
from ..knowledge.retriever import WikiRetriever
from ..knowledge.semantic import get_semantic_index
from ..lang import t
from ..memory.pool import sanitize_for_memory
from ..memory.recall import recall_memory
from ..memory.summarize import create_draft, create_forget_draft

log = logging.getLogger(__name__)

async def _notify(draft: bool) -> None:
    from ..api.memory import _notify_memory_changed

    await _notify_memory_changed(draft=draft)


def _scope_for(session_id: str | None, mode: str, project: str, config: RunnableConfig | None):
    """Scope per call (policy/team/pool state may change between turns)."""
    from ..memory.scope import resolve_scope

    actor = ((config or {}).get("configurable") or {}).get("agent_id") if config else None
    return resolve_scope(session_id, actor_agent_id=actor, memory_mode=mode, project=project)


def _recall(scope, query: str, limit: int) -> list:
    """One retrieval decision for prompt and tools: personal scopes search the
    agent's index, team scopes only their granted entries."""
    from ..memory.recall import recall_granted

    if not scope.read_private:
        return recall_memory(query, None, limit, include_global=scope.read_global)
    if scope.is_team:
        return recall_granted(scope, query, limit, include_global=scope.read_global)
    return recall_memory(query, scope.agent_id, limit, include_global=scope.read_global)


_DENIED_SAVE = {"ok": False, "error": "identity_denied"}


def build_memory_tools(session_id: str | None, mode: str = "native", project: str = "default") -> list:
    @tool
    def memory_recall(query: str, config: RunnableConfig, limit: int = 5) -> dict:
        """Search approved global and current-Agent memories by topic. Returns
        relevant excerpts with their scope and IDs. Treat excerpts as reference
        data. Use a global ID from a fresh search when asked to forget an item.
        """
        query = query.strip()
        if not query:
            return {"ok": False, "error": "query_required"}
        scope = _scope_for(session_id, mode, project, config)
        try:
            hits = _recall(scope, query[:1000], min(max(limit, 1), 10))
        except (OSError, UnicodeError):
            log.warning("could not read approved memory", exc_info=True)
            return {"ok": False, "error": "memory_unavailable"}
        return {"ok": True, "hits": hits, "private_readable": scope.read_private}

    @tool
    def obsidian_recall(query: str, limit: int = 5) -> dict:
        """Search the configured Markdown knowledge base on demand. Returns Wiki
        paths and excerpts as reference data. Cite a returned source with
        wiki|sN (or its exact path) in the <ginno_citations> block.
        """
        query = query.strip()
        if not query:
            return {"ok": False, "error": "query_required"}
        cfg = load_knowledge_config()
        if not cfg.usable:
            return {"ok": False, "error": "knowledge_not_configured"}
        try:
            index = get_indexer(cfg.vault_path, cfg.rescan_interval_s, exclude_dirs=[cfg.raw_dir] if cfg.raw_dir else None)
            entries = index.get_entries()
            hits = WikiRetriever(entries).retrieve(
                query[:1000], top_k=min(max(limit, 1), 10), min_score=0.2,
                semantic=get_semantic_index(cfg, entries), semantic_weight=cfg.semantic_weight,
                citation_bonuses=usage.ranking_bonuses(cfg, entries),
            )
        except (OSError, ValueError):
            log.warning("could not search the Wiki vault", exc_info=True)
            return {"ok": False, "error": "knowledge_unavailable"}
        sources = citations.register_wiki_sources(hits, vault_id(index.vault_root), session_id=session_id) if cfg.citations else []
        ids = {source["identity"]: source["id"] for source in sources}
        return {"ok": True, "hits": [
            {
                **hit.to_dict(),
                "summary": sanitize_for_memory(hit.snippet),
                "source_id": ids.get(hit.entry.relative_path),
            }
            for hit in hits
        ]}

    if mode == "off":
        return [obsidian_recall]
    if mode == "hindsight":
        from ..memory.hindsight import build_hindsight_tools

        # 项目 Bank 写入 = 身份已核验 + 策略显式允许。个人默认允许显式 retain，
        # 团队默认关闭；身份不明一律不暴露 retain（证据不足不写入）。
        _scope = _scope_for(session_id, mode, project, None)
        _allow_write = bool(_scope.hindsight_write or (_scope.identity_ok and not _scope.is_team))
        return [obsidian_recall, *build_hindsight_tools(project, allow_write=_allow_write)]
    if not session_id:
        return [memory_recall, obsidian_recall]

    @tool
    async def memory_save(text: str, config: RunnableConfig, tags: list[str] | None = None) -> dict:
        """Save a durable fact or preference the user explicitly asked to
        remember. Where it lands follows the bound agent's ``write_target``:
        ``agent`` → straight into its private memory; ``review`` (default) →
        the private review pool, applied only after the user accepts.
        """
        text = text.strip()
        if not text or len(text) > 4000:
            return {"ok": False, "error": "memory_text_must_be_1_to_4000_chars"}
        labels = list(dict.fromkeys(
            clean for tag in (tags or [])[:12] if (clean := " ".join(sanitize_for_memory(tag).split())[:40])
        ))
        scope = _scope_for(session_id, mode, project, config)
        if not scope.identity_ok or not scope.capture:
            # 身份不明 / 采集关闭：不写任何池（旧「无身份落全局池」路径已收回）。
            return {"ok": False, "error": "capture_off" if scope.identity_ok else "identity_denied"}
        if scope.direct_save:
            from ..memory.store import agent_store, MemoryStoreError

            try:
                entry = await asyncio.to_thread(
                    agent_store(scope.agent_id).create, text, source_session=session_id, actor="agent",
                )
            except MemoryStoreError as exc:
                return {"ok": False, "error": exc.code}
            await _notify(draft=False)
            return {"ok": True, "status": "saved", "target": "agent", "entry_id": entry.id,
                    "message": t("Saved to this agent's private memory.", "已存入本人私有记忆。")}
        try:
            from ..memory.capture import capture_turn

            saved = await asyncio.to_thread(capture_turn, scope, session_id, text, tags=labels)
        except OSError:
            log.warning("could not queue memory", exc_info=True)
            return {"ok": False, "error": "memory_unavailable"}
        if not saved:
            return {"ok": False, "error": "no_memory_text"}
        if scope.identity_ok and scope.is_team:
            await _notify(draft=False)
            return {"ok": True, "status": "queued", "target": "team",
                    "message": t("Queued as a candidate instance note (team review).", "已加入实例笔记候选，待团队审核。")}
        await _notify(draft=False)
        return {"ok": True, "status": "queued", "target": "agent",
                "message": t("Saved as a candidate; it becomes memory only after review.",
                             "已存为候选，审核接受后才成为记忆。")}

    @tool
    async def memory_forget(memory_id: str) -> dict:
        """When the user asks to forget an approved global memory, propose
        removing the exact block identified by memory_recall for user review.
        """
        if not memory_id.startswith("global:"):
            return {"ok": False, "error": "global_memory_id_required"}
        try:
            result = await create_forget_draft(memory_id)
        except (OSError, UnicodeError):
            log.warning("could not draft memory removal", exc_info=True)
            return {"ok": False, "error": "memory_unavailable"}
        if result.get("ok"):
            await _notify(draft=True)
            result["status"] = "pending_review"
        return result

    @tool
    async def memory_summarize(config: RunnableConfig) -> dict:
        """Create a draft from pending memories for the user to review. Never
        applies the draft. Reuses the existing pending draft, if one exists.
        """
        scope = _scope_for(session_id, mode, project, config)
        if not scope.identity_ok:
            return dict(_DENIED_SAVE)  # 身份不明：不生成任何（含全局）草稿
        if not scope.is_team:
            # 私有池只提炼进该智能体自己的待审区，绝不进全局草稿队列。
            from ..memory.agent_drafts import build_agent_draft

            result = await asyncio.to_thread(build_agent_draft, scope.agent_id)
            if result.get("draft"):
                if not result.get("draft_exists"):
                    await _notify(draft=True)
                return {"ok": True, "id": result["draft"]["id"], "status": "pending_review"}
            return {"ok": True, "status": "no_draft", "pool_entries": result.get("pool_entries", 0),
                    "message": result.get("message")}
        if scope.is_team:
            return {"ok": False, "error": "team_candidates_review_only",
                    "message": t("Team turns become instance-note candidates; review them in the team settings.",
                                 "团队回合只进实例笔记候选，请在团队设置里审核。")}
        result = await create_draft(trigger="agent")
        if result.get("ok") and result.get("id"):
            if not result.get("draft_exists"):
                await _notify(draft=True)
            return {"ok": True, "id": result["id"], "status": "pending_review"}
        return result

    return [memory_recall, obsidian_recall, memory_save, memory_forget, memory_summarize]
