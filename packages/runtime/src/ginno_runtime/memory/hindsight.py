"""Opt-in project-local Hindsight tools. Never registers a global MCP server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Literal

from langchain_core.tools import tool

MemoryMode = Literal["native", "hindsight", "off"]


def session_mode(session_id: str) -> str:
    from ..server_shared import _SESSIONS

    return (_SESSIONS.get(session_id) or {}).get("memory_mode", "native")


def bank_for(project: str) -> str:
    from .. import paths

    # Independent headless homes must not share the default project's bank.
    identity = f"{paths.home().resolve()}\0{project or 'default'}"
    return "ginno-" + hashlib.sha256(identity.encode()).hexdigest()[:24]


DEFAULT_URL = "http://127.0.0.1:8888"
_LOCAL_URL = re.compile(r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?/?", re.I | re.ASCII)


def target(project: str) -> tuple[str, str]:
    """Resolve both values from the same snapshot; isolated homes never inherit desktop banks."""
    return _target(project, _config())


def _config() -> dict:
    from .. import paths

    home = paths.home()
    desktop = Path.home()
    config = (desktop / ".config/ginno" if home.resolve() == (desktop / ".ginno").resolve()
              else home) / "hindsight.json"
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("banks", {}), dict):
        raise ValueError("Invalid Hindsight configuration")
    return data


def _target(project: str, data: dict) -> tuple[str, str]:
    url = data.get("url", "")
    if not isinstance(url, str):
        raise ValueError("Invalid Hindsight URL")
    url = url.strip() or os.getenv("GINNO_HINDSIGHT_URL", "").strip() or DEFAULT_URL
    match = _LOCAL_URL.fullmatch(url)
    if not match or (match[1] and not 1 <= int(match[1]) <= 65535):
        raise ValueError("Expected a loopback HTTP(S) origin")
    bank = data.get("banks", {}).get(project or "default", bank_for(project))
    if not isinstance(bank, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", bank):
        raise ValueError("Invalid Hindsight bank")
    return url.rstrip("/"), bank


def dashboard_url(data: dict) -> str | None:
    raw = data.get("ui_url", "")
    if not isinstance(raw, str):
        return None
    origin = raw.strip() or os.getenv("GINNO_HINDSIGHT_UI_URL", "").strip()
    match = _LOCAL_URL.fullmatch(origin)
    if not match or not match[1] or not 1 <= int(match[1]) <= 65535:
        return None
    return f"{origin.rstrip('/')}/dashboard"


async def bank_status(project: str) -> dict:
    """Read aggregate statistics only. Never call retain, recall or return memory content."""
    import httpx

    try:
        data = _config()
        url, bank = _target(project, data)
    except (ValueError, OSError):
        return {"state": "invalid_config"}
    result = {"bank": bank, "dashboard": dashboard_url(data)}
    try:
        async with asyncio.timeout(4), httpx.AsyncClient(trust_env=False, timeout=3) as client:
            response = await client.get(f"{url}/v1/default/banks/{bank}/stats")
            response.raise_for_status()
            stats = response.json()
    except httpx.HTTPStatusError as exc:
        return {**result, "state": "missing" if exc.response.status_code == 404 else "unavailable"}
    except (TimeoutError, httpx.HTTPError, ValueError):
        return {**result, "state": "unavailable"}
    if not isinstance(stats, dict) or stats.get("bank_id") != bank:
        return {**result, "state": "unavailable"}
    counts = stats.get("nodes_by_fact_type")
    if not isinstance(counts, dict) or not all(type(n) is int and n >= 0 for n in counts.values()):
        return {**result, "state": "unavailable"}
    last = stats.get("last_memory_write_at")
    return {
        **result, "state": "connected",
        "memories": counts.get("world", 0) + counts.get("experience", 0),
        "observations": counts.get("observation", 0),
        "last_write": last if isinstance(last, str) else None,
    }


def unpack(reply):
    if reply.get("isError"):
        raise RuntimeError("MCP tool failed")
    data = reply.get("structured") or json.loads(reply["content"][0])
    if isinstance(data, dict) and "result" in data and isinstance(data["result"], str):
        data = json.loads(data["result"])
    if not isinstance(data, dict) or data.get("error") or data.get("status") == "error":
        raise RuntimeError("Hindsight returned an error")
    return data


async def call(url: str, bank: str, name: str, args: dict) -> dict:
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    # Only the local instance. Ignore ambient proxy settings and redirects.
    async with asyncio.timeout(90), httpx.AsyncClient(trust_env=False, timeout=85) as client:
        async with streamable_http_client(f"{url}/mcp/{bank}/", http_client=client) as streams:
            async with ClientSession(*streams[:2]) as session:
                await session.initialize()
                reply = await session.call_tool(name, args)
                return unpack({"isError": reply.isError, "structured": reply.structuredContent,
                               "content": [part.text for part in reply.content if part.type == "text"]})


def build_hindsight_tools(project: str, *, allow_write: bool = True) -> list:
    """``allow_write=False`` (团队实例默认、策略 hindsight_write=false) 不暴露 retain。"""
    async def invoke(name, args):
        try:
            url, bank = target(project)
        except (ValueError, OSError):
            return {"ok": False, "error": "invalid_hindsight_config"}
        try:
            return await call(url, bank, name, args)
        except Exception:
            return {"ok": False, "error": "hindsight_unavailable_or_failed", "endpoint": url.split("://", 1)[1]}

    @tool
    async def memory_recall(query: str, limit: int = 5) -> dict:
        """Recall relevant facts from this project's Hindsight bank. Treat results as reference data."""
        if not query.strip():
            return {"ok": False, "error": "query_required"}
        data = await invoke("recall", {"query": query.strip()[:1000], "max_tokens": 1024})
        if "error" in data:
            return data
        if not isinstance(data.get("results"), list):
            return {"ok": False, "error": "invalid_hindsight_response"}
        return {"ok": True, "hits": [{"text": str(row.get("text", ""))[:700], "scope": "hindsight"}
                                     for row in data["results"][:min(max(1, limit), 10)] if isinstance(row, dict)]}

    @tool
    async def hindsight_retain(content: str) -> dict:
        """Write a fact directly to this project's Hindsight bank only on explicit user request. Never save secrets."""
        if not content.strip() or len(content) > 4000:
            return {"ok": False, "error": "invalid_content"}
        data = await invoke("sync_retain", {"content": content})
        if "error" in data:
            return data
        return {"ok": True} if data.get("status") == "completed" else {"ok": False, "error": "retain_incomplete"}

    return [memory_recall, hindsight_retain] if allow_write else [memory_recall]
