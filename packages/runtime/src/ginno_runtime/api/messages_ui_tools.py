"""Tool / gateway / ask-user UI block builders (split out of api/messages_ui.py).

GLM gateway search blocks, recovered built-in calls, ask-user cards, generated
images, edit diffs and code-mode headers. Every name is re-exported from
:mod:`api.messages_ui`, so existing imports keep working unchanged.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage

from ginno_runtime import jsonx as json

from ..api import server_tools
from ..tools.render_tools import widget_event

from .messages_ui_blocks import _tool_args_preview

def _search_tool_block(grp: dict, counter: list[int]) -> dict:
    """One synthesized ``web_search`` tool block for a gateway search group.
    ``counter`` is a one-element list so the sN numbering runs across ALL
    groups (structured and narration-recovered alike) in render order."""
    id_by_url: dict[str, str] = {}
    pairs: list[tuple[str, dict]] = []
    for h in grp["hits"]:
        sid = f"s{counter[0]}"
        counter[0] += 1
        id_by_url[h["url"]] = sid
        pairs.append((sid, h))
    content = server_tools.format_hits_block(grp["name"], grp["query"], pairs)
    return {
        "kind": "tool",
        "id": grp["tool_id"],
        "name": server_tools.DISPLAY_TOOL_NAME,
        "content": content,
        "pending": False,
        "argsPreview": _tool_args_preview(
            server_tools.DISPLAY_TOOL_NAME, {"query": grp["query"]}
        ),
    }


def _gateway_args_preview(args: dict) -> str:
    """A one-line label for a recovered built-in call: the arg a reader
    actually recognizes the action by (the file path, the widget title…)."""
    for key in ("path", "summary", "query", "search_query", "title"):
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())[:120]
    data = args.get("data")
    if isinstance(data, dict):
        t = data.get("title")
        if isinstance(t, str) and t.strip():
            return " ".join(t.split())[:120]
    return ""


def _gateway_args_summary(args: dict) -> str:
    """Readable stand-in for a recovered call's output: one ``key: value`` line
    per argument, long values elided. These calls ran gateway-side, so there
    is no tool result to show — only the args the model passed, and the raw
    JSON of a write_file carries a whole document."""
    lines: list[str] = []
    for key, val in args.items():
        if isinstance(val, str):
            flat = " ".join(val.split())
            if len(flat) > 200:
                flat = f"{flat[:200]}… ({len(val)} chars)"
            lines.append(f"{key}: {flat}")
        else:
            raw = json.dumps(val, ensure_ascii=False)
            lines.append(f"{key}: {raw[:200]}{'…' if len(raw) > 200 else ''}")
    return "\n".join(lines)


def _gateway_block(grp: dict, counter: list[int]) -> dict:
    """UI block for one gateway built-in call recovered from narration.

    Searches become the standard ``web_search`` hit card; a ``render_widget``
    round-trips through the real widget payload so the replay shows the card
    the gateway drew; anything else (``write_file`` …) becomes an ordinary
    tool bubble — same shape the local tools produce, instead of a page of raw
    JSON in the middle of the prose.
    """
    if grp["name"] in server_tools.SERVER_SEARCH_TOOL_NAMES:
        return _search_tool_block(grp, counter)
    args = grp.get("args") or {}
    if grp["name"] == "render_widget" and args.get("kind"):
        ev = widget_event(args, grp["tool_id"])
        return {
            "kind": "widget",
            "widgetKind": ev["kind"],
            "data": ev["data"],
            "renderId": ev["render_id"],
        }
    return {
        "kind": "tool",
        "id": grp["tool_id"],
        "name": grp["name"],
        "content": _gateway_args_summary(args),
        "pending": False,
        "argsPreview": _gateway_args_preview(args),
    }


def _glm_tool_blocks(messages: list[Any]) -> dict[str, dict]:
    """tool_id -> synthesized UI block for every Z.ai/GLM gateway built-in in
    the transcript (structured ``server_tool_use`` pairs *and* calls recovered
    from the model's narration). Numbering is assigned sequentially across ALL
    groups in content order, so the `[sN]` ids inside the rendered content are
    the same ones `_web_ref_map`'s callers merge into the citation ref map."""
    out: dict[str, dict] = {}
    counter = [1]
    for m in messages:
        if not isinstance(m, AIMessage):
            continue
        content = getattr(m, "content", None)
        if isinstance(content, str):
            _prose, groups = server_tools.split_narration(content)
            for grp in groups:
                out[grp["tool_id"]] = _gateway_block(grp, counter)
            continue
        if not isinstance(content, list):
            continue
        structured = {
            g["tool_id"]: g for g in server_tools.glm_server_search_groups(content)
        }
        # Walk blocks in order so sN numbering matches the render order of
        # _ai_content_blocks (which interleaves structured and narration cards).
        for b in content:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "server_tool_use":
                grp = structured.get(str(b.get("id") or ""))
                if grp:
                    out[grp["tool_id"]] = _gateway_block(grp, counter)
            elif bt == "text":
                _prose, groups = server_tools.split_narration(b.get("text") or "")
                for grp in groups:
                    out[grp["tool_id"]] = _gateway_block(grp, counter)
    return out


def _run_id_in(text: str) -> str | None:
    m = re.search(r"run_id=([0-9a-f]{6,})", text or "")
    return m.group(1) if m else None


def _json_or_none(text: str) -> dict | None:
    """Tolerant JSON-object parse of a tool result (None when it is not a JSON
    object — e.g. the literal ``(interrupted)`` a stopped turn writes)."""
    try:
        v = json.loads(text)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _ui_options(raw: object) -> list[str]:
    """Coerce a tool-call ``options`` arg into card labels.

    Models JSON-ENCODE array arguments — observed live 2026-09-20 (turn
    aa49c475) as ``'["装进仓库", "装进全局"]'``. Iterating that string renders
    ONE OPTION PER CHARACTER, so never iterate a raw value here."""
    from ..tools.ask_tools import normalize_options

    return normalize_options(raw)


def _question_block(tid: str | None, args: dict, result: str) -> dict | None:
    """ask_user tool call → UI question block, or None if it is not a card.

    No side store is needed: the checkpoint carries the card fields in the
    tool-call args and the user's choice in the tool result — an empty result
    means still parked (pending), ``(interrupted)`` means stopped while parked
    (skipped), otherwise the result is the tool's JSON receipt.

    Returns None for a call that NEVER SHOWED A CARD: an input-validation
    failure (the model stringified ``options``) or an ``[error]`` refusal (ask
    budget spent / unattended turn). Those replay as ordinary tool bubbles,
    matching what the live stream showed — rendering them as cards put two
    junk cards (one per character!) into a real transcript.
    """
    res = (result or "").strip()
    receipt = None
    if res and res != "(interrupted)":
        receipt = _json_or_none(res)
        if not isinstance(receipt, dict) or "ok" not in receipt:
            return None
    blk: dict = {
        "kind": "question",
        "question": str(args.get("question") or ""),
        "options": _ui_options(args.get("options")),
        "allowFreeText": bool(args.get("allow_free_text", True)),
        "status": "pending",
    }
    if tid:
        blk["id"] = tid
    header = str(args.get("header") or "").strip()
    if header:
        blk["header"] = header
    if receipt and receipt.get("resolved_elsewhere"):
        blk.update(resolved_elsewhere=True, outcome=receipt.get("outcome"))
        if receipt.get("source") == "resolved_elsewhere":
            blk.update(status="resolved", relayOutcome=receipt.get("outcome"))
            res = ""
    # ---- 多问题（契约 v2，ask_tools questions 参数）：args 逐题重建，
    # receipt.results 逐题回填答案（skipped 挂在子题上）。----
    raw_qs = args.get("questions")
    if isinstance(raw_qs, list) and len(raw_qs) >= 2:
        blk["multi"] = True
        blk["questions"] = [
            {
                "question": str(e.get("question") or ""),
                "header": (str(e.get("header") or "").strip() or None),
                "options": _ui_options(e.get("options")),
                "allowFreeText": bool(e.get("allow_free_text", True)),
            }
            for e in raw_qs
            if isinstance(e, dict)
        ]
        if not res:
            return blk  # still parked
        if receipt is None:
            blk["status"] = "skipped"
            return blk
        blk["status"] = "answered"
        results = receipt.get("results")
        results = results if isinstance(results, list) else []
        for i, sq in enumerate(blk["questions"]):
            r = results[i] if i < len(results) and isinstance(results[i], dict) else {}
            if r.get("source") == "skipped":
                sq["skipped"] = True
            else:
                sq["answer"] = str(r.get("answer") or "")
                ridx = r.get("option_index")
                sq["optionIndex"] = ridx if isinstance(ridx, int) else None
        return blk
    if not res:
        return blk  # still parked
    if receipt is None:
        # Stopped mid-park: never leave the card interactive on replay — a
        # pending block reads as a live ask.
        blk["status"] = "skipped"
        return blk
    if receipt.get("skipped") or receipt.get("source") == "skipped":
        blk["status"] = "skipped"
        return blk
    blk["status"] = "answered"
    blk["answer"] = str(receipt.get("answer") or receipt.get("free_text") or "")
    idx = receipt.get("option_index")
    blk["optionIndex"] = idx if isinstance(idx, int) else None
    return blk


def _gen_image_blocks(
    paths_list: list[str], slug: str | None, session_id: str | None, seen: set[str]
) -> list[dict]:
    """Resolve code-generated image paths (from the bash marker / the
    ``ginno_images`` anchor) into UI image blocks: ``{kind:"image", fileId,
    name, mtime}``. The frontend builds the actual URL from ``fileId`` via its
    inline preview helper (+ ``?t=mtime`` cache-busting).

    Self-heals: a path not yet in the file ledger (e.g. the live emit was lost
    to a restart) is registered here so replay still resolves it. ``seen``
    de-duplicates by file id across the merged bubble's sources.
    """
    from .. import artifacts as art_store
    from .. import files as files_mod

    from ..files.images import is_bundled_image

    blocks: list[dict] = []
    if not slug or not paths_list:
        return blocks
    reg = files_mod.get_registry(slug)
    for p in paths_list:
        pp = Path(p).expanduser()
        if not pp.is_file():
            continue
        norm = files_mod.norm_path(str(pp))
        entry = reg.find_by_path(norm)
        if entry is None:
            art = art_store.add_artifact(slug, "image", pp.name, norm, session_id or "", automatic=True)
            entry = reg.register(
                pp.name, str(pp), kind="image", session_id=session_id or "",
                artifact_id=art.get("id"),
            )
        if is_bundled_image(norm):
            continue
        fid = entry.get("id")
        if not fid or fid in seen:
            continue
        seen.add(fid)
        blocks.append(
            {
                "kind": "image",
                "fileId": fid,
                "name": entry.get("name", pp.name),
                "mtime": int(entry.get("mtime") or 0),
            }
        )
    return blocks



def _replay_edit_diff(
    nm: str, args: dict, slug: str | None, session_id: str | None
) -> dict:
    """回放侧编辑 diff（2026-11-21）：edit/write 的 diff 从 checkpoint 自带
    的 tool_call args 惰性重算——数据天然持久（args + 首写前 baseline），
    无需 sidecar 文件（曾设计 diffs.jsonl，惰性计算更简且免写放大）。
    非 edit/write 或算不出 → 空 dict（调用处 **{} 展开零影响）。
    best-effort：任何异常退化无 diff。"""
    if nm not in ("edit_file", "write_file") or not isinstance(args, dict):
        return {}
    try:
        from ..editdiff import make_edit_diff
        from ..workflows.secret_redact import redact_text

        path = args.get("path") or ""
        if not path:
            return {}

        def preview(op, old, new):
            diff = make_edit_diff(op, path, old, new)
            if not diff:
                return {}
            return {"diff": {**diff, "path": redact_text(path), "text": redact_text(diff["text"])}}

        if nm == "edit_file":
            old, new = args.get("old"), args.get("new")
            if old is None or new is None:
                return {}
            return preview("edit", old, new)
        new = args.get("content")
        if new is None:
            return {}
        old: str | None = None
        try:
            if slug and session_id:
                from .files import _session_workspace
                from ..files.baselines import get_baseline

                pp = Path(path).expanduser()
                if not pp.is_absolute():
                    pp = Path(
                        str(_session_workspace(slug, session_id) / path)
                    ).expanduser()
                entry = get_baseline(session_id, pp)
                if entry and entry.get("content") is not None:
                    old = entry["content"]
        except Exception:  # noqa: BLE001 — baseline 缺失按新文件
            old = None
        return preview("add" if old is None else "overwrite", old, new)
    except Exception:  # noqa: BLE001
        return {}


def _code_mode_header(data: object) -> dict | None:
    """Project the public header from native graph or run-store metadata."""
    if not isinstance(data, dict) or not isinstance(data.get("runId"), str) or not data["runId"]:
        return None
    revision = data.get("revision", data.get("runRevision", 0))
    count = data.get("innerCount", 0)
    return {
        "runId": data["runId"],
        "revision": revision if type(revision) is int else 0,
        "innerCount": count if type(count) is int else 0,
        "detailAvailable": data.get("detailAvailable", True) is True,
        **({"purePython": True} if data.get("purePython") is True else {}),
    }


def _code_mode_child_details(data: dict) -> dict:
    from ..workflows.secret_redact import redact_text
    from ..tools.action_evidence import public_evidence

    strings = ("innerCallId", "name", "status", "argsPreview", "outputPreview", "stdoutPreview", "stderrPreview")
    integers = ("sequence", "exitCode")
    booleans = ("previewTruncated", "dataPartial", "timedOut")
    child = {key: redact_text(data[key]) for key in strings if isinstance(data.get(key), str)}
    child.update({key: data[key] for key in integers if type(data.get(key)) is int})
    child.update({key: data[key] for key in booleans if isinstance(data.get(key), bool)})
    if evidence := public_evidence(data.get("evidence")):
        child["evidence"] = evidence
    if isinstance(diff := data.get("diff"), str):
        child["diff"] = redact_text(diff)
    elif isinstance(diff, dict):
        strings = ("op", "path", "text")
        child["diff"] = {
            **{key: redact_text(diff[key]) for key in strings if isinstance(diff.get(key), str)},
            **{key: diff[key] for key in ("added", "removed") if type(diff.get(key)) is int},
            **({"truncated": diff["truncated"]} if isinstance(diff.get("truncated"), bool) else {}),
        }
    return child


def _code_mode_result_for_ui(text: str) -> str:
    from ..workflows.secret_redact import redact, redact_text

    try:
        value = json.loads(text)
    except ValueError:
        return redact_text(text)
    public = redact(value)
    return json.dumps(public, ensure_ascii=False) if public != value else text


def _history_code_mode(messages: list[Any], project_slug: str | None, session_id: str | None) -> dict:
    """Associate a native result with its own AI batch, even if call IDs repeat."""
    records: dict[tuple[int, str], tuple[dict, ToolMessage | None]] = {}
    current: dict[str, tuple[int, str]] = {}
    for index, message in enumerate(messages):
        if isinstance(message, AIMessage):
            current = {call["id"]: (index, call["id"]) for call in message.tool_calls if call.get("id")}
            stamp = message.additional_kwargs.get("ginno_code_mode")
            if isinstance(stamp, dict):
                for call_id, key in current.items():
                    if header := _code_mode_header(stamp.get(call_id)):
                        records[key] = (header, None)
        elif isinstance(message, ToolMessage) and (key := current.get(message.tool_call_id)):
            header = _code_mode_header(message.additional_kwargs.get("ginno_code_mode"))
            if header is not None:
                records[key] = (header, message)
            elif key in records:
                records[key] = (records[key][0], message)
    if records and project_slug and session_id:
        from ..code_mode.store import run_headers

        latest = run_headers(project_slug, session_id, list(dict.fromkeys(key[1] for key in records)))
        for key, (header, message) in records.items():
            candidate = _code_mode_header(latest.get(key[1]))
            if candidate and candidate["runId"] == header["runId"] and candidate["revision"] >= header["revision"]:
                records[key] = (candidate, message)
    return records


def _team_receipt_ui(envelope: dict) -> dict:
    """旧广场信封只证明路由意图。成员侧信封随实际收到的消息落盘。"""
    receipts = envelope.get("receipts") or {"": envelope}
    legacy = str(envelope.get("routed_to") or "") if not envelope.get("receipts") else ""
    rank = {"failed": 2, "stalled": 1, "delivered": 0}
    deliveries = []
    for r in receipts.values():
        target = r.get("agent_id", "")
        status = r.get("receipt")
        reason = r.get("reason", "")
        if status not in rank:
            if r is envelope and "routed_to" not in r and r.get("instance_id"):
                status = "delivered"
            else:
                status, reason = "stalled", "unconfirmed"
        deliveries.append({
            "agentId": target, "receipt": status, "reason": reason,
            "error": r.get("error", ""), "channel": r.get("channel", ""),
            "displayName": r.get("display_name") or target or legacy,
            "memberSessionId": r.get("session_id", ""), "teamId": r.get("team_id", ""),
            "instanceId": r.get("instance_id") or legacy,
        })
    return {
        **({"turnId": envelope["turn_id"]} if envelope.get("turn_id") else {}),
        "teamDeliveries": deliveries,
        "teamDelivery": max(reversed(deliveries), key=lambda d: rank[d["receipt"]]),
    }
