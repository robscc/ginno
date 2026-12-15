"""跨设备会话同步 · 可移植快照（docs: Obsidian「跨设备会话同步与模型切换技术方案」§4/§5）。

一个快照只带继续对话真正需要的东西：会话元信息、当前有效的模型消息、
按回合对齐的展示统计、来源设备的模型选择。不带原始 checkpoint 日志、
运行中的状态、凭据、系统提示词或工作区文件。

消息用显式白名单重建：每条消息换新 id（检查点的增量按 id 比较，复用
id 会静默丢写），只保留文本、工具调用与工具结果，其余附加字段一律丢弃——
对端发来的 ``additional_kwargs`` 里可能藏着审批、执行或供应商私有标记。
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from functools import lru_cache as _lru_cache
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from .. import paths

FORMAT = "ginno-session-v1"
MAX_MESSAGES = 20_000
MAX_BYTES = 64 * 1024 * 1024


class SnapshotError(ValueError):
    """快照不可用或不可信。消息可直接给用户看，不含本地路径。"""


def canonical(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def checksum(manifest: dict) -> str:
    return "sha256:" + hashlib.sha256(canonical(manifest)).hexdigest()


def _text_parts(content: Any) -> tuple[list[dict], int]:
    """Keep text blocks only; report how many non-text blocks were dropped."""
    if isinstance(content, str):
        return ([{"type": "text", "text": content}] if content else []), 0
    out, dropped = [], 0
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                out.append({"type": "text", "text": part["text"]})
            else:
                dropped += 1
    else:
        dropped += 1
    return out, dropped


def _portable_message(m: Any, dropped: dict) -> tuple[dict, str] | None:
    """(portable record, new id) or None when the message is not portable."""
    new_id = f"syn-{uuid.uuid4().hex[:12]}"
    parts, n = _text_parts(getattr(m, "content", None))
    dropped["media"] += n
    kind = getattr(m, "type", "")
    if kind == "human":
        return {"type": "human", "id": new_id, "content": parts}, new_id
    if kind == "ai":
        calls = []
        for tc in getattr(m, "tool_calls", None) or []:
            args = tc.get("args") if isinstance(tc, dict) else None
            if isinstance(args, dict):
                calls.append({
                    "id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                    "name": str(tc.get("name") or ""),
                    "args": args,
                })
        record: dict = {"type": "ai", "id": new_id, "content": parts}
        if calls:
            record["tool_calls"] = calls
        return record, new_id
    if kind == "tool":
        return {
            "type": "tool", "id": new_id, "content": parts,
            "tool_call_id": str(getattr(m, "tool_call_id", "") or ""),
            "name": str(getattr(m, "name", "") or ""),
        }, new_id
    # system / developer / anything else: the destination rebuilds its own.
    dropped["other"] += 1
    return None


async def build_snapshot(slug: str, session_id: str, *, source_device: str) -> dict:
    """Export the session's committed history as a verified portable snapshot."""
    from ..checkpointer import FileCheckpointer
    from ..session_meta import resolve_session_model

    tup = await FileCheckpointer(slug).aget_tuple({"configurable": {"thread_id": session_id}})
    if tup is None:
        raise SnapshotError("会话还没有任何已提交的消息")
    messages = (tup.checkpoint.get("channel_values") or {}).get("messages") or []
    if len(messages) > MAX_MESSAGES:
        raise SnapshotError(f"消息过多（{len(messages)} 条，上限 {MAX_MESSAGES}）")

    dropped = {"media": 0, "other": 0}
    id_map: dict[str, str] = {}
    records: list[dict] = []
    for m in messages:
        if isinstance(m, SystemMessage):
            dropped["other"] += 1
            continue
        old_id = str(getattr(m, "id", "") or "")
        item = _portable_message(m, dropped)
        if item is None:
            continue
        if old_id:
            id_map[old_id] = item[1]
        records.append(item[0])
    _heal_dangling(records)

    provider, model = resolve_session_model(session_id)
    # Where this conversation STARTED matters when a copy comes home: the
    # first device's model travels with every re-export so it can be restored.
    imported = _meta_field(slug, session_id, "sync_import") or {}
    origin_model = imported.get("origin_model") if isinstance(imported, dict) else None
    turns = _read_turns(slug, session_id)
    turn_records = [_remap_turn(t, id_map) for t in turns]
    turn_records = [t for t in turn_records if t]
    manifest = {
        "format": FORMAT,
        "sync_id": str(uuid.uuid4()),
        "source": {"device": source_device, "session": session_id, "project": slug,
                   "exported_at": int(time.time()), "revision": len(turn_records),
                   "device_id": _device_id(str(paths.home()))},
        "session": {
            "title": _title(slug, session_id),
            "agent_id": _meta_field(slug, session_id, "agent_id"),
            "reasoning_mode": _meta_field(slug, session_id, "reasoning_mode") or "standard",
            "thinking_effort": _meta_field(slug, session_id, "thinking_effort") or None,
        },
        # 每台设备独立解析模型：这里只带来源设备的选择，供对端匹配或回退。
        "model": {"provider": provider, "model": model},
        "origin_model": origin_model or {"provider": provider, "model": model},
        "messages": records,
        "turns": turn_records,
        "dropped": dropped,
    }
    if len(canonical(manifest)) > MAX_BYTES:
        raise SnapshotError("快照超过 64 MiB，暂不支持发送")
    return {"manifest": manifest, "checksum": checksum(manifest), "content_id": content_id(manifest)}


def content_id(manifest: dict) -> str:
    """Identity of WHAT is shared, independent of when and under which export
    id: two exports of the same history give the same content id, so a retried
    send is recognised as the same offer."""
    # Message ids and turn alignment ids are re-minted on every export; what
    # makes two exports "the same share" is the content they carry.
    messages = [{k: v for k, v in m.items() if k != "id"} for m in manifest.get("messages") or []]
    turns = sorted(
        (json.dumps({k: v for k, v in t.items() if k != "message_id"}, sort_keys=True, ensure_ascii=False)
         for t in manifest.get("turns") or [])
    )
    src = {k: v for k, v in (manifest.get("source") or {}).items() if k not in ("sync_id", "exported_at")}
    return "sha256:" + hashlib.sha256(canonical({
        "session": manifest.get("session"), "model": manifest.get("model"),
        "messages": messages, "turns": turns, "source": src,
    })).hexdigest()


def _heal_dangling(records: list[dict]) -> None:
    """Answer tool calls that have no result in the COPY (the source turn is
    still running). Without this the first request on the other device 400s."""
    answered = {r.get("tool_call_id") for r in records if r.get("type") == "tool"}
    tail = records[-1] if records else None
    if not tail or tail.get("type") != "ai":
        return
    for tc in tail.get("tool_calls") or []:
        if tc["id"] not in answered:
            records.append({"type": "tool", "id": f"syn-{uuid.uuid4().hex[:12]}",
                            "content": [{"type": "text", "text": "(interrupted)"}],
                            "tool_call_id": tc["id"], "name": tc["name"]})


def _read_turns(slug: str, session_id: str) -> list[dict]:
    try:
        raw = (paths.session_files_dir(slug, session_id) / "turns.jsonl").read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("message_id"):
            out.append(row)
    return out


def _remap_turn(turn: dict, id_map: dict[str, str]) -> dict | None:
    """Turn stats are aligned by the last AI message id; follow it to the copy."""
    new = id_map.get(str(turn.get("message_id")))
    if not new:
        return None
    keep = ("elapsed_s", "input_tokens", "output_tokens", "context_tokens", "calls",
            "cache_read_tokens", "reasoning_tokens", "ts")
    return {"message_id": new, **{k: turn[k] for k in keep if isinstance(turn.get(k), (int, float))}}


def _find(slug: str, session_id: str) -> dict:
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    if not found or found[1] != slug:
        raise SnapshotError("找不到这个会话")
    return found[0]


def _title(slug: str, session_id: str) -> str:
    return str(_find(slug, session_id).get("title") or "").strip() or "同步的会话"


def _meta_field(slug: str, session_id: str, key: str) -> Any:
    return _find(slug, session_id).get(key)


def verify(payload: Any) -> dict:
    """Validate an untrusted payload and return its manifest."""
    if not isinstance(payload, dict) or not isinstance(payload.get("manifest"), dict):
        raise SnapshotError("不是 Ginno 会话快照")
    manifest = payload["manifest"]
    if not isinstance(payload.get("checksum"), str) or checksum(manifest) != payload["checksum"]:
        raise SnapshotError("快照校验失败：内容与校验和不一致")
    if manifest.get("format") != FORMAT:
        raise SnapshotError("不认识的快照格式版本")
    messages = manifest.get("messages")
    if not isinstance(messages, list) or len(messages) > MAX_MESSAGES:
        raise SnapshotError("快照里的消息列表无效")
    for rec in messages:
        if not _valid_record(rec):
            raise SnapshotError("快照里有不支持的消息类型，已拒绝导入")
    for turn in manifest.get("turns") or []:
        if not isinstance(turn, dict) or not isinstance(turn.get("message_id"), str):
            raise SnapshotError("快照里的回合统计无效")
    if not isinstance(manifest.get("model"), dict) or not isinstance(manifest.get("session"), dict):
        raise SnapshotError("快照缺少会话或模型信息")
    return manifest


_ALLOWED_TURN_KEYS = {"message_id", "elapsed_s", "input_tokens", "output_tokens", "context_tokens",
                      "calls", "cache_read_tokens", "reasoning_tokens", "ts"}


def _valid_record(rec: Any) -> bool:
    if not isinstance(rec, dict) or rec.get("type") not in ("human", "ai", "tool"):
        return False
    if not isinstance(rec.get("id"), str) or not rec["id"]:
        return False
    content = rec.get("content")
    if not isinstance(content, list) or not all(
        isinstance(p, dict) and set(p) == {"type", "text"} and p["type"] == "text"
        and isinstance(p["text"], str) for p in content
    ):
        return False
    if rec["type"] == "tool":
        return isinstance(rec.get("tool_call_id"), str) and isinstance(rec.get("name"), str)
    if rec["type"] == "ai":
        return all(
            isinstance(tc, dict) and set(tc) == {"id", "name", "args"}
            and isinstance(tc["id"], str) and isinstance(tc["name"], str) and isinstance(tc["args"], dict)
            for tc in rec.get("tool_calls") or []
        )
    return set(rec) <= {"type", "id", "content"}


def _to_message(rec: dict) -> Any:
    text = "".join(p["text"] for p in rec["content"]) or ""
    if rec["type"] == "human":
        return HumanMessage(content=text, id=rec["id"])
    if rec["type"] == "ai":
        return AIMessage(content=text, id=rec["id"], tool_calls=[
            {"id": tc["id"], "name": tc["name"], "args": tc["args"], "type": "tool_call"}
            for tc in rec.get("tool_calls") or []
        ])
    return ToolMessage(content=text, id=rec["id"], tool_call_id=rec["tool_call_id"], name=rec["name"])


def resolve_model(manifest: dict) -> tuple[str | None, str | None, dict]:
    """Pick this device's model for the imported session.

    The source's choice is used only when the SAME provider id is enabled here
    with the same model; otherwise this device's default is used and the
    change is reported — never swapped silently.
    """
    from .. import providers

    # Order: the model this conversation STARTED with (a copy coming home
    # gets its own model back), then the sending device's last model. Same
    # provider id AND still offered by it — a provider whose account or model
    # list changed on this device is not "the same model".
    for via, src in (("origin", manifest.get("origin_model") or {}), ("last", manifest.get("model") or {})):
        pid, model = src.get("provider"), src.get("model")
        cfg = providers.load_providers().get(pid) if pid else None
        offered = cfg.get("models") if cfg else None
        if cfg and cfg.get("enabled") and model and (not offered or model in offered):
            return pid, model, {"matched": True, "via": via, "source": {"provider": pid, "model": model}}
    src = manifest.get("model") or {}
    pid, model = src.get("provider"), src.get("model")
    fallback_pid = providers.get_default_provider()
    fallback_cfg = providers.load_providers().get(fallback_pid) or {}
    return None, None, {
        "matched": False,
        "source": {"provider": pid, "model": model},
        "local_default": {"provider": fallback_pid,
                          "model": providers.model_for_provider(providers.load_providers(), fallback_pid),
                          "enabled": bool(fallback_cfg.get("enabled"))},
    }


def _fingerprint(rec: dict) -> tuple:
    """What makes two messages "the same" across devices: type, text and the
    tool calls by name/args. Ids and tool_call ids are re-minted per export."""
    text = "".join(p["text"] for p in rec.get("content") or [])
    if rec.get("type") == "ai":
        calls = tuple((tc["name"], canonical(tc["args"])) for tc in rec.get("tool_calls") or [])
        return ("ai", text, calls)
    return (rec.get("type"), text)


def _local_fingerprint(m: Any) -> tuple:
    text = _text_parts(getattr(m, "content", None))[0]
    joined = "".join(p["text"] for p in text)
    if getattr(m, "type", "") == "ai":
        calls = tuple((str(tc.get("name") or ""), canonical(tc.get("args") or {}))
                      for tc in getattr(m, "tool_calls", None) or [])
        return ("ai", joined, calls)
    return (getattr(m, "type", ""), joined)


async def _append_to_copy(slug: str, sid: str, manifest: dict, synced: int) -> dict | None:
    """Bring an existing copy up to date with a newer snapshot of its source.

    Only appends. The snapshot must START with the ``synced`` messages the
    copy received last time; what either side said after that is not compared
    (a copy is an independent conversation, so the two histories legitimately
    diverge). When that common part no longer matches — compaction, an edit, a
    rewritten history — nothing is touched and the caller makes a new copy
    rather than guessing how two diverged histories relate.
    """
    from ..checkpointer import FileCheckpointer

    tup = await FileCheckpointer(slug).aget_tuple({"configurable": {"thread_id": sid}})
    local = (tup.checkpoint.get("channel_values") or {}).get("messages") or [] if tup else []
    local_fp = [_local_fingerprint(m) for m in local if getattr(m, "type", "") in ("human", "ai", "tool")]
    incoming = [_fingerprint(r) for r in manifest["messages"]]
    if synced < 1 or len(local_fp) < synced or len(incoming) < synced or incoming[:synced] != local_fp[:synced]:
        return None
    new_records = manifest["messages"][synced:]
    if not new_records:
        return {"messages": 0, "turns": 0}
    # Never land on a dangling tool call: the tail of the incoming history may
    # belong to a turn still running on the source device.
    healing = [dict(r) for r in new_records]
    _heal_dangling(healing)
    session = _session_of(sid)
    if (session or {}).get("graph") is None:
        # Not loaded in THIS process (a session the user chats with day to day
        # lives in the desktop runtime; a handover coming back to it lands in
        # the sync listener, or in a CLI). Load it the way a turn would.
        from ..api.sessions import _ensure_session

        session = _ensure_session(sid)
    if (session or {}).get("graph") is None:
        return None
    await session["graph"].aupdate_state(
        {"configurable": {"thread_id": sid, "project_slug": slug,
                          "agent_id": session.get("agent_id")}},
        {"messages": [_to_message(r) for r in healing]},
        as_node="agent",
    )
    _write_turns(slug, sid, manifest.get("turns") or [])
    return {"messages": len(healing), "turns": len(manifest.get("turns") or [])}


def find_copy(slug: str, source_device_id: str, source_session: str) -> dict | None:
    """The local session that is a copy of (device, session), if this device
    imported one. Latest import wins when there are several."""
    from ..session_meta import _session_meta_list

    hits = []
    for m in _session_meta_list(slug):
        imp = m.get("sync_import")
        if (isinstance(imp, dict) and imp.get("from_device_id") == source_device_id
                and imp.get("source_session") == source_session):
            hits.append(m)
    return max(hits, key=lambda m: m.get("created_at") or 0) if hits else None


async def import_snapshot(slug: str, manifest: dict, *, from_device: str,
                          from_device_id: str = "", mode: str = "copy", content_id: str = "",
                          readonly: bool = False, lineage: str = "", exclusive: bool = False,
                          epoch: int = 0) -> dict:
    """Create a NEW local session from a verified snapshot and seed its history.

    ``mode="follow"`` first looks for an earlier copy of the same source
    session on this device and brings THAT up to date instead of adding another
    one; it falls back to a new copy when there is none or the histories no
    longer line up. Returns the public result: the session id, what changed,
    and how the model was resolved on this device.

    ``readonly`` marks the copy as a mirror: the conversation is executed on
    the source device, so this one refuses to write to it (see authority.py).
    On an existing copy it can only be added, never removed, and the caller
    decides whether the user agreed to it.

    ``exclusive`` is a handoff: from now on THIS device executes the
    conversation. The session it lands on gets (or raises) its authority record
    with ``writable=True`` at ``epoch`` — never lower than its own last epoch,
    so a delayed or replayed transfer cannot roll the right back. A mirror that
    is handed the conversation stops being read-only. ``lineage`` names the
    conversation across devices; with it, the copy is looked up in ANY project.
    """
    from ..api.sessions.crud import CreateSessionRequest, _create_session
    from ..session_meta import _session_meta_patch

    from . import authority as auth

    src, info = manifest["source"], manifest["session"]
    existing = None
    if mode == "follow":
        hit = auth.find_by_lineage(lineage) if lineage else None
        if hit:
            slug, existing = hit
        else:
            existing = find_copy(slug, from_device_id, str(src.get("session") or ""))
    if existing:
        synced = int(((existing.get("sync_import") or {}).get("messages")) or 0)
        if synced < 1:
            # The ORIGINAL session (never imported here): what it handed over.
            synced = int((auth.authority_of(existing) or {}).get("synced") or 0)
        applied = await _append_to_copy(slug, str(existing["id"]), manifest, synced)
        if applied is not None:
            _session_meta_patch(slug, str(existing["id"]), {
                "sync_import": {**(existing.get("sync_import") or {}),
                                "readonly": bool((existing.get("sync_import") or {}).get("readonly") or readonly),
                                "content_id": content_id,
                                "messages": len(manifest["messages"]), "updated_at": int(time.time())},
            })
            ro = bool((existing.get("sync_import") or {}).get("readonly") or readonly)
            if auth.authority_of(existing) and not exclusive:
                # A handed-off conversation catching up: next time it comes
                # back, append after THIS many messages.
                auth.set_authority(slug, str(existing["id"]), synced=len(manifest["messages"]))
            handoff = _take_authority(slug, str(existing["id"]), lineage, exclusive, epoch, clear_readonly=ro)
            return {"ok": True, "session_id": existing["id"], "title": existing.get("title"),
                    "project": slug,  # where it REALLY landed: a lineage lookup may cross projects
                    "readonly": False if handoff else ro, "updated": True,
                    "messages": applied["messages"], "turns": applied["turns"],
                    "dropped": {}, "model": {"matched": None, "unchanged": True}, **handoff}

    from .. import providers
    from ..reasoning_mode import session_mode

    provider, model, model_report = resolve_model(manifest)
    mode = "standard"
    if provider and manifest.get("model") == {"provider": provider, "model": model}:
        mode = session_mode(info, providers.load_providers().get(provider), model)
    meta = await _create_session(CreateSessionRequest(
        project_slug=slug,
        workspace="",
        agent_id=info.get("agent_id") or None,
        title=str(info.get("title") or "同步的会话"),
        provider=provider,
        model=model,
        reasoning_mode=mode,
        thinking_effort=str(info.get("thinking_effort") or "") or None,
    ))
    if meta.get("ok") is False or not meta.get("id"):
        raise SnapshotError("创建本地会话失败")
    sid = str(meta["id"])
    messages = [_to_message(r) for r in manifest["messages"]]
    session = _session_of(sid)
    graph = (session or {}).get("graph")
    if graph is None:
        raise SnapshotError("新会话没有可用的运行图")
    await graph.aupdate_state(
        {"configurable": {"thread_id": sid, "project_slug": slug,
                          "agent_id": (session or {}).get("agent_id")}},
        {"messages": messages},
        as_node="agent",
    )
    _write_turns(slug, sid, manifest.get("turns") or [])
    _session_meta_patch(slug, sid, {
        "sync_import": {
            "from_device": from_device,
            "from_device_id": from_device_id,
            "sync_id": str(src.get("sync_id") or ""),
            "source_session": str(src.get("session") or ""),
            "content_id": content_id,
            "exported_at": src.get("exported_at"),
            "messages": len(messages),
            "readonly": bool(readonly),
            # The conversation's id across devices (first device / first session).
            "lineage": lineage or f"{from_device_id or from_device}/{src.get('session')}",
            # The first device's binding, carried onward by every re-export.
            "origin_model": manifest.get("origin_model") or manifest.get("model") or {},
        },
    })
    handoff = _take_authority(slug, sid, lineage, exclusive, epoch, clear_readonly=bool(readonly))
    return {
        "ok": True, "session_id": sid, "title": meta.get("title"), "updated": False,
        "project": slug,
        "readonly": False if handoff else bool(readonly),
        "messages": len(messages), "turns": len(manifest.get("turns") or []),
        "dropped": dict(manifest.get("dropped") or {}),
        "model": model_report, **handoff,
    }


def _take_authority(slug: str, sid: str, lineage: str, exclusive: bool, epoch: int,
                    *, clear_readonly: bool) -> dict:
    """Handoff bookkeeping at import time. ``{}`` when this is not a handoff."""
    if not exclusive or not lineage:
        return {}
    from ..session_meta import _find_meta, _session_meta_patch

    from . import authority as auth

    found = _find_meta(sid)
    mine = auth.authority_of(found[0]) if found else None
    # Never backwards: a transfer that is older than what this session already
    # went through (replayed, delayed) cannot hand it a stale right.
    effective = max(int(epoch or 1), int((mine or {}).get("epoch") or 0) + 1, 1)
    auth.set_authority(slug, sid, lineage=lineage, writable=True, epoch=effective, holder="", holder_id="")
    if clear_readonly:
        imp = dict((found or [{}])[0].get("sync_import") or {})
        imp["readonly"] = False  # a mirror that is handed the conversation may now write
        _session_meta_patch(slug, sid, {"sync_import": imp})
    return {"handoff": {"writable": True, "epoch": effective, "lineage": lineage}}


@_lru_cache(maxsize=8)
def _device_id(home: str = "") -> str:
    """This device's id for the home in effect right now (cached per home)."""
    from .identity import load_identity

    return load_identity().device_id


def _session_of(sid: str):
    from .. import server_shared

    return server_shared._SESSIONS.get(sid)


def _write_turns(slug: str, sid: str, turns: list[dict]) -> None:
    path = paths.session_files_dir(slug, sid) / "turns.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for turn in turns:
            row = {k: v for k, v in turn.items() if k in _ALLOWED_TURN_KEYS}
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
