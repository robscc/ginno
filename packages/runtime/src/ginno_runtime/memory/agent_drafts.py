"""Per-agent distillation drafts (提炼审核分区, 技术方案 §6).

An agent's private pool distills into a draft under
``agents/<id>/.memory/drafts/`` — never into the global draft queue and never
straight into memory. The draft is a *projection* of the exact sample ids it
was built from:

* ``accept`` writes ONE new entry (actor ``distill``) and clears only the
  confirmed sample ids — turns that arrived after the draft was built survive.
  The entry text is the **reviewer's** text (``content``): the draft body is a
  verbatim list of the sample turns, a review aid, never long-term memory by
  itself. Accepting without ``content`` is refused (``content_required``).
* ``auto-save`` (personal policy ``capture: "auto-save"`` only) is the one
  automatic path: the samples are distilled by the summarizer model into
  concise facts and written to the agent's own private store. No model / failed
  call / anything odd → the draft stays pending for human review. It never
  touches the global MEMORY.md and never shares.
* Accepting refuses when the store revision moved since the draft was built
  (someone edited/deleted an entry meanwhile) unless ``force``.
* ``reject`` drops the draft; the pool is kept and can be re-distilled.
* A draft whose every sample was deleted meanwhile cannot revive anything:
  deleted entry ids are tombstoned and accept never writes an entry with a
  pre-existing id.
"""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any

from ..atomic_json import write_text
from . import summarize
from .pool import read_pool, sanitize_for_memory, clear_pool
from .store import MemoryStore, MemoryStoreError, agent_store

PENDING = "pending"
ACCEPTED = "accepted"
REJECTED = "rejected"

MIN_DRAFT_SAMPLES = 3


def _meta_path(store: MemoryStore, draft_id: str) -> Path:
    return store.drafts_dir / f"{draft_id}.json"


def _atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _load(store: MemoryStore, draft_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_meta_path(store, draft_id).read_text(encoding="utf-8") or "null")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _save(store: MemoryStore, meta: dict[str, Any]) -> None:
    _atomic(_meta_path(store, str(meta["id"])), json.dumps(meta, ensure_ascii=False, indent=2))


def list_agent_drafts(agent_id: str, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    store = agent_store(agent_id)
    if not store.drafts_dir.exists():
        return []
    rows = []
    for p in sorted(store.drafts_dir.glob("*.json"), reverse=True):
        try:
            meta = json.loads(p.read_text(encoding="utf-8") or "null")
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(meta, dict) and (status is None or meta.get("status") == status):
            rows.append(meta)
    return rows[: max(1, limit)]


def build_agent_draft(agent_id: str) -> dict[str, Any]:
    """Project the agent's private pool into a pending draft (no LLM, no memory write)."""
    store = agent_store(agent_id)
    pending = [d for d in list_agent_drafts(agent_id, status=PENDING)]
    if pending:
        return {"ok": True, "draft_exists": True, "draft": pending[0]}
    pool = read_pool(agent_id)
    if len(pool) < MIN_DRAFT_SAMPLES:
        return {"ok": True, "pool_entries": len(pool), "message": "pool too small"}
    rows = []
    for entry in pool:
        stamp = time.strftime("%Y-%m-%d", time.localtime(float(entry.get("timestamp") or 0)))
        rows.append(f"- ({stamp}) {sanitize_for_memory(str(entry.get('content') or ''))}")
    text = "\n".join(rows)
    meta = {
        "id": f"a-{int(time.time())}-{secrets.token_hex(3)}",
        "agent_id": agent_id,
        "created_at": time.time(),
        "status": PENDING,
        "source": "distill",
        "pool_entries": len(pool),
        "sample_ids": sorted(str(e.get("id") or f"{e.get('timestamp')}:{e.get('session_id')}") for e in pool),
        "base_revision": store.revision,
        "text": text,
        "chars": len(text),
    }
    _save(store, meta)
    return {"ok": True, "draft": meta}


def accept_agent_draft(agent_id: str, draft_id: str, *, content: str | None = None,
                       force: bool = False) -> dict[str, Any]:
    store = agent_store(agent_id)
    meta = _load(store, draft_id)
    if not meta:
        return {"ok": False, "error": "no_draft"}
    if meta.get("status") != PENDING:
        return {"ok": False, "error": "not_pending"}
    if not force and int(meta.get("base_revision") or 0) != store.revision:
        return {"ok": False, "error": "memory_changed", "current_revision": store.revision}
    text = (content if isinstance(content, str) else "").strip()
    if not text:
        # 草稿正文是逐条样本的原文投影（审阅用）；不接受「原文整段入记忆」。
        return {"ok": False, "error": "content_required"}
    if len(text) > 4000:
        return {"ok": False, "error": "invalid_text"}
    ids = set(meta.get("sample_ids") or [])
    live = {str(e.get("id")) for e in read_pool(agent_id)}
    try:
        entry = store.create(text, actor="distill", source_session=None)
    except MemoryStoreError as exc:
        return {"ok": False, "error": exc.code}
    clear_pool(agent_id=agent_id, entry_ids=ids & live)
    meta["status"] = ACCEPTED
    meta["entry_id"] = entry.id
    meta["resolved_at"] = time.time()
    _save(store, meta)
    return {"ok": True, "entry_id": entry.id, "cleared": len(ids & live),
            "pool_remaining": len(read_pool(agent_id))}


def reject_agent_draft(agent_id: str, draft_id: str) -> dict[str, Any]:
    store = agent_store(agent_id)
    meta = _load(store, draft_id)
    if not meta:
        return {"ok": False, "error": "no_draft"}
    if meta.get("status") != PENDING:
        return {"ok": False, "error": "not_pending"}
    meta["status"] = REJECTED
    meta["resolved_at"] = time.time()
    _save(store, meta)
    return {"ok": True, "pool_entries": len(read_pool(agent_id))}


DISTILL_PROMPT = """\
你是记忆提炼器。下面是某个智能体近期对话回合的逐条摘录。只提取可长期复用、\
值得该智能体记住的结论：技术决策与通用结论、用户偏好、项目约束。
不要保留一次性操作过程、调试步骤、寒暄、已被后续推翻的说法，不要逐句复述原文。\
输出 3 到 8 条简短的第三人称要点（每条一行，以 "- " 开头，总长不超过 1200 字），\
不要标题、不要解释。若没有任何值得长期保留的内容，只输出：NOTHING。"""


async def distill_text(samples: list[dict]) -> str:
    """Distill private-pool samples into concise facts with the summarizer
    model. Empty string when nothing is worth keeping or the model fails."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from ..graph import text_of_content
    from ..knowledge.config import load_knowledge_config
    from ..models import build_model

    cfg = load_knowledge_config()
    provider = (cfg.summarize_model or None) or summarize._get_default_provider()
    model = build_model(provider, (cfg.summarize_model_id or "").strip() or None)
    excerpts = "\n\n---\n\n".join(
        sanitize_for_memory(str(e.get("content") or "")) for e in samples if e.get("content"))
    response = await model.ainvoke([
        SystemMessage(content=DISTILL_PROMPT),
        HumanMessage(content=f"## Conversation Excerpts\n{excerpts}\n\nProduce the facts to keep."),
    ])
    lines = [ln.strip() for ln in sanitize_for_memory(text_of_content(getattr(response, "content", ""))).splitlines()
             if ln.strip()]
    out = "\n".join(lines).strip()
    if not out or out.startswith("NOTHING") or len(out) > 4000:
        return ""
    return out


async def auto_save_private(agent_id: str) -> bool:
    """Explicit ``capture: auto-save`` path: distil the freshly built pending
    draft with the summarizer model and write it to the agent's private store.
    Returns True only when an entry was written; otherwise the draft stays
    pending. Never raises."""
    pending = list_agent_drafts(agent_id, status=PENDING)
    if not pending:
        return False
    meta = pending[0]
    ids = set(meta.get("sample_ids") or [])
    samples = [e for e in read_pool(agent_id) if str(e.get("id") or f"{e.get('timestamp')}:{e.get('session_id')}") in ids]
    try:
        text = await distill_text(samples)
    except Exception:  # noqa: BLE001 — 自动路径绝不抛；留在待审区
        return False
    if not text:
        return False
    result = accept_agent_draft(agent_id, str(meta["id"]), content=text)
    if result.get("ok"):
        store = agent_store(agent_id)
        saved = _load(store, str(meta["id"]))  # accept 已改写状态；在其结果上打标，不回写旧副本
        if saved:
            saved["auto_saved"] = True
            _save(store, saved)
    return bool(result.get("ok"))
