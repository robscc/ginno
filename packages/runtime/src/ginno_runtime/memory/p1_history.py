"""记忆 P1 的历史读取与定位（docs/memory-p1/contract.md §2.2 / §4.4 / §6）。

三件事，全部**只读**、不写任何文件：

* :func:`own_sessions` —— 设置页「从本人历史提炼」的可选会话清单；
* :func:`session_turns` —— 把一条会话折成「用户消息 + 同回合助手回复」的回合列表；
* :func:`resolve_turn_source` —— 聊天「记住」的服务端定位，产出可逐字回源的 ``SourceRef``。

红线（契约 §1 红线 5 / §9.6）：只认「已绑定本人身份的个人会话」。身份核验统一走
:func:`ginno_runtime.memory.scope.resolve_scope`，再叠加 ``meta.agent_id == agent_id``
与个人类型（``PERSONAL_SESSION_TYPES``）两条——他人 / 团队 / 身份不明 / 未绑定的会话
对调用方而言与「不存在」完全同形（``session_not_found``），不泄露存在性。

投影口径：回合里的 ``message_id`` 必须**逐字等于** ``GET /api/sessions/{sid}/history``
的行 ``id``（前端 ``data-msg-id``）。这里不自己拼，直接复用
:func:`ginno_runtime.api.messages_ui._messages_to_ui` 与文件 checkpointer 的链尾读取。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .p1_contract import (
    BLOCK_IDENTITY,
    BLOCK_MODE_HINDSIGHT,
    BLOCK_MODE_OFF,
    BLOCK_TEAM,
    MAX_HISTORY_TURNS_PER_SESSION,
)
from .scope import MODE_HINDSIGHT, MODE_OFF, MODE_NATIVE, PERSONAL_SESSION_TYPES, resolve_scope
from .store import MemoryStoreError

# SourceRef.excerpt 上限（契约 §0 红线 9）
EXCERPT_MAX = 280
# HistoryTurn.at 的来源键：消息自带的创建时间（没有则为会话最近活动时间，见 load_turns）
_TIME_KEYS = ("ginno_created_at", "created_at", "ts")

_INTERNAL_KEYS = ("assistant_message_id",)


def _blocker(meta: dict) -> str:
    """会话级阻断（HistorySession.capture_blocker）。能走到这里的都是已核验的个人会话。"""
    mode = str(meta.get("memory_mode") or MODE_NATIVE)
    if mode == MODE_HINDSIGHT:
        return BLOCK_MODE_HINDSIGHT
    if mode == MODE_OFF:
        return BLOCK_MODE_OFF
    return ""


def _verify(agent_id: str, meta: dict | None) -> str | None:
    """本人个人会话核验。返回 ``None`` = 通过；否则返回阻断原因（调用方决定列不列）。

    与 own_sessions / session_turns / resolve_turn_source / capture 共用同一口径。
    """
    if not isinstance(meta, dict):
        return BLOCK_IDENTITY
    sid = str(meta.get("id") or "")
    if not sid or str(meta.get("agent_id") or "") != agent_id:
        return BLOCK_IDENTITY
    if str(meta.get("type") or "") not in PERSONAL_SESSION_TYPES:
        return BLOCK_TEAM
    scope = resolve_scope(sid, actor_agent_id=agent_id)
    if not scope.identity_ok or scope.agent_id != agent_id:
        return BLOCK_IDENTITY
    if scope.is_team:
        return BLOCK_TEAM
    return None


def _index_rows() -> list[tuple[dict, str]]:
    """各项目会话索引里的全部行 ``(meta, project_slug)``，外加只在内存里的活跃会话。

    与 ``session_meta._find_meta`` 同一扫描方式；内存兜底只为索引尚未落盘的瞬间。"""
    from .. import paths
    from ..server_shared import _SESSIONS
    from ..session_meta import _resolve_session_meta, _session_meta_list

    rows: list[tuple[dict, str]] = []
    seen: set[str] = set()
    for index in sorted(paths.home().glob("projects/*/sessions/_index.json")):
        slug = index.parent.parent.name
        for meta in _session_meta_list(slug):
            sid = str(meta.get("id") or "")
            if sid:
                seen.add(sid)
                rows.append((meta, str(meta.get("project_slug") or slug)))
    for sid in list(_SESSIONS):
        if sid in seen:
            continue
        meta = _resolve_session_meta(sid)
        if isinstance(meta, dict) and meta.get("project_slug"):
            rows.append((meta, str(meta["project_slug"])))
    return rows


def _find_own(agent_id: str, session_id: str) -> tuple[dict, str]:
    """定位一条本人个人会话 → ``(meta, project_slug)``；任何不通过都是 ``session_not_found``（404）。"""
    not_found = MemoryStoreError("session_not_found", "session not found", 404)
    sid = str(session_id or "")
    if not sid:
        raise not_found
    from ..session_meta import _find_meta, _resolve_session_meta

    meta = _resolve_session_meta(sid)
    if not isinstance(meta, dict):
        raise not_found
    slug = str(meta.get("project_slug") or "")
    if not slug:
        found = _find_meta(sid)
        slug = found[1] if found else ""
    if not slug or _verify(agent_id, meta) is not None:
        raise not_found
    return meta, slug


def _count_turns(session_id: str) -> int:
    """HistorySession.turns：有 id 的用户消息数（与 _fold_turns 的「无 id 整回合跳过」同口径）。"""
    try:
        return len(_load_turns(session_id, None)[1])
    except Exception:  # noqa: BLE001 — 计数是展示用的辅助信息，读不出就按 0
        return 0


def own_sessions(agent_id: str, *, project_slug: str | None = None, include_archived: bool = True,
                 limit: int = 200, with_counts: bool = True, offset: int = 0) -> list[dict]:
    """本人历史会话 = 各项目会话索引里 meta.agent_id == agent_id 的个人类型会话。

    每行 = HistorySession 的 dict 形式 + 会话级阻断 ``capture_blocker``。按 updated 倒序。
    身份核验：``resolve_scope(sid, actor_agent_id=agent_id)`` 要求 ``identity_ok``、
    ``scope.agent_id == agent_id`` 且非团队，否则**不列**（不泄露他人会话）。

    ``with_counts=False`` 时 ``turns`` 为 ``None``：不逐会话读 checkpoint（调度器每 tick 走的
    自动路径只要会话级轻量元数据；设置页列表才现算回合数）。
    ``offset``：分页起点（排序后跳过前 offset 条），与 ``limit`` 一起由 HTTP 层换算 ``has_more``。"""
    out: list[dict] = []
    for meta, slug in _index_rows():
        if project_slug and slug != project_slug:
            continue
        if _verify(agent_id, meta) is not None:
            continue
        archived = bool(meta.get("archived"))
        if archived and not include_archived:
            continue
        out.append({
            "session_id": str(meta.get("id")),
            "title": str(meta.get("title") or ""),
            "project_slug": slug,
            "updated": float(meta.get("updated") or meta.get("created") or 0.0),
            "turns": 0,
            "archived": archived,
            "memory_mode": str(meta.get("memory_mode") or MODE_NATIVE),
            "capture_blocker": _blocker(meta),
        })
    out.sort(key=lambda row: (-row["updated"], row["session_id"]))
    # 分页：先跳过 offset 条再取 limit 条（排序在分页之前，翻页不会重 / 漏）
    out = out[max(0, int(offset)) : max(0, int(offset)) + max(0, int(limit))]
    if not with_counts:
        for row in out:
            row["turns"] = None
    if with_counts:
        for row in out:
            row["turns"] = _count_turns(row["session_id"])
    return out


def _message_times(messages: list[Any]) -> dict[str, float]:
    """消息 id → 创建时间（epoch 秒）。LangChain 消息没有统一的时间字段，只在显式
    带了 ``ginno_created_at`` / ``created_at`` / ``ts`` 时才取得到。"""
    out: dict[str, float] = {}
    for m in messages:
        mid = getattr(m, "id", None)
        if not mid:
            continue
        for holder in (getattr(m, "additional_kwargs", None), getattr(m, "response_metadata", None)):
            if not isinstance(holder, dict):
                continue
            for key in _TIME_KEYS:
                try:
                    out[str(mid)] = float(holder[key])
                    break
                except (KeyError, TypeError, ValueError):
                    continue
            if str(mid) in out:
                break
    return out


def _text_of(row: dict) -> str:
    from .pool import sanitize_for_memory

    text = "\n".join(str(b.get("text") or "") for b in (row.get("blocks") or []) if isinstance(b, dict) and b.get("kind") == "text")
    return sanitize_for_memory(text)


def _fold_turns(rows: list[dict], times: dict[str, float], fallback_at: float) -> list[dict]:
    """把 history 投影折成回合：一条用户行 + 其后第一条 id 非空且含文本的助手行。

    * ``turn_id == user_message_id ==`` 用户行 ``id``（契约 §6）；
    * ``message_id`` 为 null 的用户行（被合并/分组的 steer 消息）整回合跳过——回源不到的消息不进提炼；
    * 工具 / 系统行不进回合。
    """
    turns: list[dict] = []
    current: dict | None = None
    for row in rows:
        role = row.get("role")
        if role == "user":
            current = None
            mid = row.get("id")
            if not mid:
                continue
            current = {
                "turn_id": str(mid),
                "user_message_id": str(mid),
                "user_text": _text_of(row),
                "assistant_text": "",
                "assistant_message_id": None,
                "at": float(times.get(str(mid)) or fallback_at),
            }
            turns.append(current)
        elif role == "assistant" and current is not None and current["assistant_message_id"] is None:
            if not row.get("id"):
                continue
            text = _text_of(row)
            if not text:
                continue
            current["assistant_message_id"] = str(row["id"])
            current["assistant_text"] = text
    return turns


def _load_turns(session_id: str, agent_id: str | None) -> tuple[dict, list[dict]]:
    """读链尾 checkpoint → history 投影 → 回合。``agent_id`` 为 None 时只读不计身份（计数用）。"""
    from ..checkpointer import FileCheckpointer
    from ..session_meta import _resolve_session_meta

    meta: dict = {}
    if agent_id is not None:
        meta, slug = _find_own(agent_id, session_id)
    else:
        resolved = _resolve_session_meta(session_id)
        if isinstance(resolved, dict):
            meta = resolved
        slug = str((meta or {}).get("project_slug") or "")
        if not slug:
            from ..session_meta import _find_meta

            found = _find_meta(session_id)
            slug = found[1] if found else ""
    rows: list[dict] = []
    times: dict[str, float] = {}
    tup = None
    if slug:
        try:
            tup = FileCheckpointer(project_slug=slug).get_tuple({"configurable": {"thread_id": session_id}})
        except Exception:  # noqa: BLE001 — checkpoint 读不出 = 没有可用历史
            tup = None
    checkpoint = getattr(tup, "checkpoint", None) or {}
    channel = checkpoint.get("channel_values") or {}
    messages = channel.get("messages") or []
    if messages:
        from ..api.messages_ui import _messages_to_ui

        rows = _messages_to_ui(messages, meta.get("agent_id") if meta else None, channel.get("attached_files") or [],
                               project_slug=slug, session_id=session_id)
        times = _message_times(messages)
    fallback_at = float(meta.get("updated") or meta.get("created") or 0.0) or time.time()
    return meta, _fold_turns(rows, times, fallback_at)


def public_turn(turn: dict) -> dict:
    """HistoryTurn 的对外形状（内部定位键不出 HTTP）。"""
    return {key: value for key, value in turn.items() if key not in _INTERNAL_KEYS}


def _recent(turns: list[dict], limit: int) -> list[dict]:
    return turns[-limit:] if limit and len(turns) > limit else list(turns)


async def session_turns(session_id: str, agent_id: str, *,
                        limit: int = MAX_HISTORY_TURNS_PER_SESSION) -> list[dict]:
    """把会话历史折成回合：一条用户消息 + 同回合的助手回复（工具 / 系统消息不进提炼）。

    先过 own_sessions 同款身份校验（不通过 → ``MemoryStoreError("session_not_found", …, 404)``）。
    数据源与 ``GET /api/sessions/{sid}/history`` 同一投影（链尾 checkpoint + ``_messages_to_ui``），
    ``message_id`` 与前端 ``data-msg-id`` 完全一致。``limit`` 取**最近**的 N 个回合（时间正序）。
    """
    _meta, turns = await asyncio.to_thread(_load_turns, session_id, agent_id)
    return [public_turn(t) for t in _recent(turns, int(limit))]


def locate_turn(session_id: str, turn_id: str, role: str, agent_id: str) -> tuple[dict, dict, str]:
    """``resolve_turn_source`` 的内部形态：``(HistoryTurn, SourceRef, 所选消息全文)``。

    全文已过 sanitize、未截断，供路由层做 excerpt 子串校验；对外只暴露前两项。"""
    if role not in ("user", "assistant"):
        raise MemoryStoreError("invalid_action", "role must be user or assistant", 422)
    meta, turns = _load_turns(session_id, agent_id)
    turn = next((t for t in turns if t["turn_id"] == turn_id), None)
    if turn is None:
        raise MemoryStoreError("turn_not_found", "turn not found", 404)
    message_id = turn["user_message_id"] if role == "user" else turn["assistant_message_id"]
    text = turn["user_text"] if role == "user" else turn["assistant_text"]
    if not message_id or not text:
        raise MemoryStoreError("turn_not_found", "turn not found", 404)
    source = {
        "session_id": str(meta.get("id") or session_id),
        "turn_id": turn["turn_id"],
        "message_id": message_id,
        "role": role,
        "excerpt": text[:EXCERPT_MAX],
    }
    return public_turn(turn), source, text


def resolve_turn_source(session_id: str, turn_id: str, role: str, agent_id: str) -> dict:
    """聊天「记住」的服务端定位：在该会话全部回合里找 ``turn_id``（= 用户行 id）。

    ``role="user"`` → 取用户行；``role="assistant"`` → 取该回合第一条 id 非空、blocks 含 text 的助手行。
    返回 ``{"turn": HistoryTurn, "source": SourceRef}``。找不到 → ``MemoryStoreError("turn_not_found", …, 404)``；
    ``role`` 不合法 → ``invalid_action``（422）。excerpt 校验在路由层做（:func:`check_excerpt`）。
    """
    turn, source, _text = locate_turn(session_id, turn_id, role, agent_id)
    return {"turn": turn, "source": source}


def check_excerpt(full_text: str, excerpt: str | None) -> None:
    """``excerpt`` 必须是所选消息原文（已 sanitize）的子串 → 否则 422 ``excerpt_mismatch``。"""
    if excerpt is None:
        return
    if not isinstance(excerpt, str) or not excerpt.strip():
        raise MemoryStoreError("excerpt_mismatch", "excerpt must be a non-empty string", 422)
    from .pool import sanitize_for_memory

    if sanitize_for_memory(excerpt) not in sanitize_for_memory(full_text):
        raise MemoryStoreError("excerpt_mismatch", "excerpt is not part of the selected message", 422)
