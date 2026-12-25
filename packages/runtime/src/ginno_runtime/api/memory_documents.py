"""Agent Studio document editing and native personal-context simulation."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from ..memory import documents, render_injected, sanitize_for_memory
from ..memory.inject import build_injection
from ..memory.scope import resolve_scope
from .agent_memory import _if_match, _notify, _run, _store

router = APIRouter()


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=4000)


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[Edit] = Field(min_length=1)


class Index(BaseModel):
    model_config = ConfigDict(extra="forbid")
    before: str
    after: str


class GlobalDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str


def _required(value: str | None) -> str:
    if not value or not value.strip():
        raise HTTPException(
            428, detail={"code": "revision_required", "message": "If-Match required"}
        )
    return value.strip().strip('"')


async def _save(fn, *args):
    result = await asyncio.to_thread(_run, fn, *args)
    await _notify(False)
    return result


@router.patch("/api/agents/{agent_id}/memories")
async def batch_edit(agent_id: str, body: Batch, if_match: str | None = Header(None)) -> dict:
    store = _store(agent_id, write=True)
    expected = _if_match(_required(if_match))
    if expected is None:
        raise HTTPException(400, detail={"code": "invalid_if_match"})
    edits = [(e.id, e.revision, e.text, None) for e in body.entries]
    return await _save(documents.edit_entries, store, edits, expected)


@router.get("/api/agents/{agent_id}/memory/index")
def get_index(agent_id: str, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return _run(documents.index_document, _store(agent_id))


@router.put("/api/agents/{agent_id}/memory/index")
async def put_index(agent_id: str, body: Index, if_match: str | None = Header(None)) -> dict:
    return await _save(
        documents.save_index,
        _store(agent_id, write=True),
        body.before,
        body.after,
        _required(if_match),
    )


@router.get("/api/memory/document")
def get_document(response: Response, version_id: str | None = None) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return _run(documents.global_document, version_id)


@router.put("/api/memory/document")
async def put_document(body: GlobalDocument, if_match: str | None = Header(None)) -> dict:
    expected = _required(if_match)
    content = sanitize_for_memory(body.content)
    if not content:
        raise HTTPException(422, detail={"code": "invalid_text", "message": "content required"})
    result = await _save(documents.replace_global, content, expected)
    result.pop("backup", None)
    return result


@router.get("/api/agents/{agent_id}/memory/preview")
def preview(agent_id: str, response: Response) -> dict:
    from ..world_state import DEFAULT_MEMORY_MAX_CHARS, context_settings

    store = _store(agent_id)
    response.headers["Cache-Control"] = "no-store"
    scope = resolve_scope(None, actor_agent_id=agent_id)
    if not scope.identity_ok or scope.agent_id != agent_id:
        raise HTTPException(404, detail={"code": "agent_not_found"})
    budget = int(context_settings().get("memory_max_chars", DEFAULT_MEMORY_MAX_CHARS))
    with documents.editing(store):
        private, public, manifest = build_injection(scope, budget)
    text, truncated = render_injected(public, private, budget)
    return {
        "ok": True,
        "simulation": True,
        "agent_id": agent_id,
        "mode": scope.mode,
        "read_private": scope.read_private,
        "read_global": scope.read_global,
        "text": text,
        "budget": budget,
        "truncated": truncated or manifest["truncated"],
        "selected_ids": [e["id"] for e in manifest["entries"]],
        "skipped": manifest["skipped"],
    }
