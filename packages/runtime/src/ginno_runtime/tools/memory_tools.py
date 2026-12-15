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
from ..memory.pool import append_to_pool, sanitize_for_memory
from ..memory.recall import recall_memory
from ..memory.summarize import create_draft, create_forget_draft

log = logging.getLogger(__name__)

async def _notify(draft: bool) -> None:
    from ..api.memory import _notify_memory_changed

    await _notify_memory_changed(draft=draft)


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
        agent_id = (config.get("configurable") or {}).get("agent_id") or ""
        try:
            return {"ok": True, "hits": recall_memory(query[:1000], agent_id, min(max(limit, 1), 10))}
        except (OSError, UnicodeError):
            log.warning("could not read approved memory", exc_info=True)
            return {"ok": False, "error": "memory_unavailable"}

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

        return [obsidian_recall, *build_hindsight_tools(project)]
    if not session_id:
        return [memory_recall, obsidian_recall]

    @tool
    async def memory_save(text: str, config: RunnableConfig, tags: list[str] | None = None) -> dict:
        """Queue a durable fact or preference the user explicitly asked to
        remember. The Review flow decides when it becomes approved memory.
        """
        text = text.strip()
        if not text or len(text) > 4000:
            return {"ok": False, "error": "memory_text_must_be_1_to_4000_chars"}
        labels = list(dict.fromkeys(
            clean for tag in (tags or [])[:12] if (clean := " ".join(sanitize_for_memory(tag).split())[:40])
        ))
        agent_id = (config.get("configurable") or {}).get("agent_id")
        try:
            saved = await asyncio.to_thread(append_to_pool, session_id, agent_id, text, tags=labels)
        except OSError:
            log.warning("could not queue memory", exc_info=True)
            return {"ok": False, "error": "memory_unavailable"}
        if not saved:
            return {"ok": False, "error": "no_memory_text"}
        await _notify(draft=False)
        return {"ok": True, "status": "queued", "message": t("Queued for memory review.", "已加入记忆提炼队列。")}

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
    async def memory_summarize() -> dict:
        """Create a draft from pending memories for the user to review. Never
        applies the draft. Reuses the existing pending draft, if one exists.
        """
        result = await create_draft(trigger="agent")
        if result.get("ok") and result.get("id"):
            if not result.get("draft_exists"):
                await _notify(draft=True)
            return {"ok": True, "id": result["id"], "status": "pending_review"}
        return result

    return [memory_recall, obsidian_recall, memory_save, memory_forget, memory_summarize]
