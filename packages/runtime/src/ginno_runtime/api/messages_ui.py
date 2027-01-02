"""Message → UI block conversion (chat history rendering).

Turns persisted LangChain messages into the chat UI's {role, blocks} shape;
shared by the history endpoint (api/sessions.py) and available to the
streaming layer for live rendering helpers.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ..mcp.app_results import message_app_result

from ginno_runtime import jsonx as json
from ginno_runtime.paths import session_files_dir

from .. import workflows as wf_store
from ..api import server_tools
from ..goals.templates import context_row_text as goal_context_row
from ..goals.templates import is_continuation as is_goal_continuation
from ..knowledge.citations import parse_citation_block, strip_citation_block
from ..models import responses_reasoning_parts, responses_request_id
from ..tools.artifact_tools import ARTIFACT_TOOL_NAMES
from ..tools.render_tools import RENDER_TOOL_NAMES, split_attach_tags, widget_event
from ..tools.workflow_tools import RUN_CACHE, WORKFLOW_TOOL_NAMES
from ..context_activity import LEGACY_WS_UPDATE_MARKERS, partition_update
from ..world_state import (
    ALL_CONTEXT_PREFIXES,
    GOAL_CONTEXT_PREFIX,
    MID_COMPACT_PREFIX,
    REINJECT_MSG_PREFIX,
    SUMMARY_MSG_PREFIX,
    TURN_CONTEXT_PREFIX,
    UPDATE_MSG_PREFIX,
    reinject_row_parts,
    summary_row_parts,
)

# Slash-skill turns: commands/resolver.substitute_skill replaces the leading
# ``/name`` with the SKILL.md body wrapped in ``<skill name="...">`` (model
# scaffolding, see wrap_skill_body). The persisted HumanMessage carries it,
# but the user bubble must show what the user actually typed — the SKILL.md
# injection is prompt plumbing, not conversation (same contract as the
# TURN_CONTEXT hide and the citation-block strip).
from .messages_ui_blocks import (  # noqa: F401 — re-export (split-out helpers)
    TOOL_OUTPUT_WS_LIMIT,
    _ARGS_PREVIEW_CAP,
    _ARGS_PREVIEW_KEYS,
    _RETURN_ENV_RE,
    _SKILL_REQUEST_RE,
    _SKILL_WRAP_RE,
    _WEB_RESULT_RE,
    _ai_content_blocks,
    _content_ui_blocks,
    _human_ui_blocks,
    _image_block_url,
    _resolve_source_items,
    _return_envelope_blocks,
    _skill_block,
    _steer_band_blocks,
    _task_event_blocks,
    _text_with_citations,
    _tool_args_preview,
    _tool_content_str,
    _truncate_for_ws,
    _web_ref_map,
    parse_skill_wrap,
    skill_display_text,
)
from .messages_ui_tools import (  # noqa: F401 — re-export (split-out helpers)
    _code_mode_child_details,
    _code_mode_header,
    _code_mode_result_for_ui,
    _gateway_args_preview,
    _gateway_args_summary,
    _gateway_block,
    _gen_image_blocks,
    _glm_tool_blocks,
    _history_code_mode,
    _json_or_none,
    _question_block,
    _replay_edit_diff,
    _run_id_in,
    _search_tool_block,
    _team_receipt_ui,
    _ui_options,
)

def _live_turn_ids() -> set[str]:
    """经活性验证的运行中 turn 会话 id（懒导入避免 api 包环）。"""
    from ..server_shared import live_running_turns

    return set(live_running_turns(via="history"))


def _human_starts_ui_turn(message: HumanMessage) -> bool:
    """Whether this HumanMessage opens a new UI turn (mirrors start_turn calls)."""
    content_raw = getattr(message, "content", "")
    kwargs = getattr(message, "additional_kwargs", None) or {}
    if (
        kwargs.get("ginno_task_event")
        and isinstance(content_raw, str)
        and re.match(r"^(?:[2-9]|[1-9]\d+) background task events arrived:\n\n", content_raw)
    ):
        return True
    if kwargs.get("ginno_subagent_result") and _return_envelope_blocks(content_raw):
        return True
    if _task_event_blocks(kwargs):
        return not kwargs.get("ginno_steer")
    if kwargs.get("ginno_steer"):
        return False
    if isinstance(content_raw, str) and (
        content_raw.startswith(ALL_CONTEXT_PREFIXES)
        or content_raw.startswith(LEGACY_WS_UPDATE_MARKERS)
    ):
        return is_goal_continuation(content_raw)
    return True


def starts_ui_turn(message: Any) -> bool:
    """True when appending ``message`` starts a fresh projected turn row."""
    return isinstance(message, HumanMessage) and _human_starts_ui_turn(message)


def _legacy_recovery_link(
    ui: list[dict], marker: dict, trace_id: str, session_id: str | None,
) -> dict | None:
    """Reconstruct only a provable link for checkpoints from before recovery metadata."""
    if not session_id or marker.get("session_id") != session_id or not ui or ui[-1]["role"] != "assistant":
        return None
    from ..lastwords_restore import _source_id

    prior = ui[-1]
    source = prior.get("turnId")
    if not source and len(ui) > 1 and ui[-2]["role"] == "user":
        source = ui[-2].get("turnId")
    if not source:
        return None
    # Original recoveries derived the receipt UUID from the UI turn. A
    # subsequent restart can reuse it only across an already linked segment.
    rid = _source_id({"session_id": session_id, "registered_turn_id": source})
    for block in prior["blocks"]:
        if block.get("ev") != "lastwords":
            break
        previous = block.get("recovery") or {}
        if previous.get("resumeTurnId") == source and not previous.get("backgroundOnly"):
            rid = previous.get("recoveryId")
    if trace_id == f"lastwords-{rid}":
        return {"sourceTurnId": source, "recoveryId": rid}
    if trace_id.startswith("lw-") and marker.get("recovery_id") == rid:
        return {"sourceTurnId": source, "recoveryId": rid, "resumeTurnId": trace_id}
    return None


def _messages_to_ui(
    messages: list[Any],
    agent_id: str | None,
    attached_files: list[dict] | None = None,
    project_slug: str | None = None,
    session_id: str | None = None,
    *,
    turn_starts: set[int] | None = None,
    message_aliases: dict[str, tuple[int, int | None]] | None = None,
    seed: dict | None = None,
    context_out: dict | None = None,
    turn_start_messages: list[tuple[int, int]] | None = None,
    turn_contexts: list[tuple[int, set[str]]] | None = None,
) -> list[dict]:
    """Convert stored LangChain messages into the chat UI's {role, blocks} shape.

    Consecutive assistant steps between two human messages are merged into a
    single assistant bubble, matching how a live turn renders (one bubble/turn).
    Special tools (render_widget/attach_ref/workflow_*) reproduce their visual
    blocks; ordinary tools fold their ToolMessage result into a tool block.

    ``project_slug``/``session_id`` let code-generated images (bash marker →
    ``ginno_images`` anchor) resolve to file-ledger ids for inline rendering.
    """
    from ..files.images import parse_images_marker

    results: dict[str, str] = {}
    raw_results: dict[str, str] = {}
    failed_tools: set[str] = set()
    background_tools: dict[str, str] = {}
    tool_message_ids: dict[str, str] = {}
    # turn-meta（turn 右下角耗时+token）：读 session 的 turns.jsonl，按
    # message_id 对齐 assistant bubble（engine 收尾追加；缺失=老会话/工具轮）。
    _turn_metas: dict[str, dict] = {}
    if session_id and project_slug:
        try:
            _tf = Path(session_files_dir(project_slug, session_id)) / "turns.jsonl"
            for _line in _tf.read_text(encoding="utf-8").splitlines():
                try:
                    _r = json.loads(_line)
                except ValueError:
                    continue
                if isinstance(_r, dict) and _r.get("message_id"):
                    _turn_metas[str(_r["message_id"])] = _r
        except OSError:
            pass

    code_mode_records = _history_code_mode(messages, project_slug, session_id)
    from ..tools.action_evidence import message_evidence
    from ..tools.browser_tools import BROWSER_TOOL_NAMES
    from ..tools.read_snapshot import TOOLS as snapshot_tools, summary

    app_results = {}
    receipts = {}
    # A provider may reuse IDs in later AI batches. Bind receipts to the
    # requesting message so a denial cannot inherit a previous success.
    matched_results: dict[tuple[int, str], ToolMessage] = {}
    receipt_calls: dict[str, int] = {}
    for index, m in enumerate(messages):
        if isinstance(m, AIMessage):
            receipt_calls = {}
            for call in m.tool_calls:
                if call.get("name") in ("edit_file", "write_file", "bash", *BROWSER_TOOL_NAMES, *snapshot_tools) and (cid := call.get("id")):
                    receipt_calls[cid] = index if cid not in receipt_calls else -1
        if isinstance(m, ToolMessage):
            if _code_mode_header(m.additional_kwargs.get("ginno_code_mode")):
                continue
            raw = getattr(m, "content", "")
            tool_id = m.tool_call_id
            if tool_id in receipt_calls:
                matched_results[receipt_calls[tool_id], tool_id] = m
            if message_aliases is not None and m.id:
                tool_message_ids[tool_id] = m.id
            if evidence := message_evidence(m):
                receipts[tool_id] = evidence
            raw_results[tool_id] = raw if isinstance(raw, str) else ""
            results[tool_id] = _tool_content_str(raw)
            if app := message_app_result(m):
                app_results[tool_id] = app
            if isinstance(task_id := m.additional_kwargs.get("ginno_background_task"), str):
                background_tools[tool_id] = task_id
            if m.status == "error":
                failed_tools.add(tool_id)
    # Citation ids (web|sN) resolve against the web_search outputs of the SAME
    # transcript — build the map once, apply to every sources block below.
    # Z.ai/GLM server-side searches have no ToolMessage: their synthesized
    # web_search tool blocks carry the `[sN] …` lines instead, so merge those
    # in from the same rendering the bubbles will show (ids stay consistent).
    glm_blocks = _glm_tool_blocks(messages)
    glm_seen: set[str] = set(seed.get("glm_seen") or ()) if seed else set()
    if seed and seed.get("glm_seen"):
        for _gid in seed["glm_seen"]:
            glm_blocks.pop(_gid, None)
    ref_map = _web_ref_map(results)
    if seed and seed.get("ref_map"):
        ref_map = {**seed["ref_map"], **ref_map}
    for _tb in glm_blocks.values():
        for _m in _WEB_RESULT_RE.finditer(_tb.get("content") or ""):
            ref_map[_m.group(1).lower()] = _m.group(2)

    ui: list[dict] = []
    acc: list[dict] | None = None
    # Hidden turn triggers have no visible user row to carry the live turn ID.
    assistant_turn: str | None = None
    acc_id: str | None = None
    # Real per-bubble attribution read from the agent_id tag that agent_node
    # writes into AIMessage.additional_kwargs (graph.py). A merged bubble spans
    # exactly one turn, so the first tagged message wins; the session-level
    # ``agent_id`` argument stays as the fallback for old, untagged sessions.
    acc_agent: str | None = None
    # turn-meta 对齐键（见 AIMessage 分支注释）：当前 bubble 内最后一条
    # AIMessage 的 id——turns.jsonl 的 message_id 用同一键匹配。
    acc_last_ai_id: str | None = None
    acc_source_ids: list[str] = []
    # AgentTeam 回帖标记（agent-team-design.md §5.2 要点 2）：成员产出写回主会话
    # 时带 ``ginno_team_reply`` kw，序列化到 bubble 上让前端渲染成**回帖卡**
    # （带头像、可折叠、点「展开全文」跳成员工作台），而不是普通 assistant 气泡。
    acc_team_reply: dict | None = None
    # De-dupe generated-image blocks within a merged bubble (they can arrive via
    # the ginno_images anchor on several AIMessages and/or the bash tool marker).
    # Blocks accumulate separately and are appended at the bubble's end so the
    # pictures render after the turn's prose/tool blocks regardless of which
    # step produced them.
    acc_imgs: set[str] = set()
    acc_img_blocks: list[dict] = []
    # Steer bands awaiting an assistant step to attach to (see the steered
    # HumanMessage branch below): a band that lands before the turn's first
    # AIMessage would otherwise have to render as a standalone row, and the live
    # view (which inserts the band into the bubble it is already streaming into)
    # would then diverge from the replay. One GROUP per steered message — the
    # band plus its attachment chips/gallery — so a standalone row stays one
    # message even when a turn absorbed several.
    pending_bands: list[list[dict]] = []

    def flush_assistant() -> None:
        nonlocal acc, acc_id, acc_agent, acc_imgs, acc_img_blocks, acc_team_reply, acc_last_ai_id
        if acc:
            # A turn can produce the same ref twice — a real attach_ref call
            # plus the XML tag models sometimes write into the answer — and
            # the steps of one turn merge into one bubble, so dedupe here.
            _seen_refs: set[tuple] = set()
            _deduped: list[dict] = []
            for b in acc:
                if b.get("kind") == "ref":
                    key = (b.get("refKind"), b.get("name"), b.get("refId"))
                    if key in _seen_refs:
                        continue
                    _seen_refs.add(key)
                _deduped.append(b)
            acc = _deduped
            if acc_img_blocks:
                acc.extend(acc_img_blocks)
            # turn-meta（turn 右下角耗时+token）：turns.jsonl 按 message_id 精确
            # 对齐（engine 收尾写入；对不上就不显示——老会话/工具轮无 meta）。
            _tm = _turn_metas.get(acc_last_ai_id or "")
            if _tm:
                resolved = _tm.get("sources")
                if isinstance(resolved, list) and resolved:
                    acc = [block for block in acc if block.get("kind") != "sources"]
                    acc.append({"kind": "sources", "items": _resolve_source_items(resolved, ref_map)})
                # 2026-12-12 起新增：contextTokens 是回合末上下文，
                # inputTokens 保持为累计输入。老 turns.jsonl 没有这些键——
                # 缺席的键不下发（不发 null），前端按「只有累计值」显示。
                acc.append(
                    {
                        "kind": "turn_meta",
                        **{
                            k: v
                            for k, v in (
                                ("elapsedS", _tm.get("elapsed_s")),
                                ("inputTokens", _tm.get("input_tokens")),
                                ("outputTokens", _tm.get("output_tokens")),
                                ("contextTokens", _tm.get("context_tokens")),
                                ("calls", _tm.get("calls")),
                                ("cacheCreationTokens", _tm.get("cache_creation_tokens")),
                                ("cacheReadTokens", _tm.get("cache_read_tokens")),
                                ("reasoningTokens", _tm.get("reasoning_tokens")),
                                ("completion", _tm.get("completion")),
                            )
                            if v is not None
                        },
                    }
                )
            bubble = {"id": acc_id, "role": "assistant", "agentId": acc_agent or agent_id, "blocks": acc}
            if assistant_turn:
                bubble["turnId"] = assistant_turn
            if acc_team_reply:
                bubble["teamReply"] = acc_team_reply
            if message_aliases is not None:
                message_aliases.update(dict.fromkeys(acc_source_ids, (len(ui), None)))
                for index, block in enumerate(acc):
                    source_id = block.pop("_code_mode_message_id", None)
                    if not source_id and block.get("kind") == "tool" and "codeMode" not in block:
                        source_id = tool_message_ids.get(block.get("id"))
                    if source_id:
                        message_aliases[source_id] = (len(ui), index)
            ui.append(bubble)
        acc_source_ids.clear()
        acc = None
        acc_id = None
        acc_agent = None
        acc_team_reply = None
        acc_imgs = set()
        acc_img_blocks = []
        acc_last_ai_id = None

    # 运行中 turn 的悬挂工具调用（2026-12-19「刷新后看不到运行中命令」事故）：
    # checkpoint 在 agent_node 结束即落盘，工具仍在执行时 ToolMessage 还不存在，
    # 旧版把它输出成 pending=false + 空内容——刷新后正在跑的命令显示为已结束。
    # 悬挂调用只可能位于 transcript 的最后一条对话消息（带 tool_calls 的
    # AIMessage，其后没有新的用户/助手消息），且仅当本会话 turn 此刻确实在跑；
    # 崩溃遗留、或已被后续消息越过的悬挂调用保持非 pending。
    last_tool_call_index = max(
        (
            i
            for i, msg in enumerate(messages)
            if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None)
        ),
        default=-1,
    )
    last_dialogue_index = max(
        (i for i, msg in enumerate(messages) if isinstance(msg, (AIMessage, HumanMessage))),
        default=-1,
    )
    live_inflight = (
        last_tool_call_index >= 0
        and last_tool_call_index == last_dialogue_index
        and bool(session_id)
        and session_id in _live_turn_ids()
    )

    message_index = -1

    def start_turn() -> None:
        nonlocal assistant_turn
        flush_assistant()
        assistant_turn = None
        if turn_starts is not None:
            turn_starts.add(len(ui))
        if turn_start_messages is not None:
            turn_start_messages.append((message_index, len(ui)))
        if turn_contexts is not None:
            turn_contexts.append((message_index, set(glm_seen)))

    for message_index, m in enumerate(messages):
        if isinstance(m, HumanMessage):
            content_raw = getattr(m, "content", "")
            # Old idle batches only stamped the last event. The legacy
            # renderer needs the original headers to recover every receipt.
            if (
                m.additional_kwargs.get("ginno_task_event")
                and isinstance(content_raw, str)
                and re.match(r"^(?:[2-9]|[1-9]\d+) background task events arrived:\n\n", content_raw)
            ):
                start_turn()
                ui.append({
                    "id": m.id, "role": "user", "blocks": [{"kind": "text", "text": content_raw}],
                })
                continue
            # Mid-turn steered message (docs/steering-design.md §3.5): a REAL user
            # message — never folded into a context row — but it must not break
            # the assistant bubble either. One turn is ONE bubble, and the
            # injection point renders as a full-width band inside it (§4.2/§4.3),
            # so the band joins the open accumulator instead of flushing it.
            trace_id = m.response_metadata.get("ginno_original_turn_id") or m.id
            from ..worker_bus.question_sync import annotate_history

            kwargs = m.additional_kwargs
            if context_out is not None and kwargs.get("ginno_relay_refs"):
                context_out["external_state"] = True
            steer_kw = kwargs.get("ginno_steer")
            # runtime 注入的子代理结果也带 ginno_steer（steer_messages 合并），
            # 但它该折结果卡而非 steer 带——先于 steer 分支检查（契约 3）。
            if kwargs.get("ginno_subagent_result"):
                cards = _return_envelope_blocks(content_raw)
                if cards:
                    # Mid-turn reports sit between the steps that surround the injection.
                    # Only a wake-up envelope starts a separate assistant turn.
                    if steer_kw and acc is not None and all(
                        card["kind"] in {"subagent_result", "plan_update"} for card in cards
                    ):
                        acc.extend(cards)
                        continue
                    start_turn()
                    pending_bands.append(cards)
                    continue
            # 后台任务事件注入（background-tasks-design §5/评审决策 4）：合成
            # 消息是模型侧输入——UI 只出一个极薄的 task_event 标记块，前端按
            # taskId 折进同 transcript 里 bg_run 的常驻卡片；找不到卡片（很老
            # 的历史/卡片被清）时兜底渲染一行完成带。先于 steer 分支（steer
            # 路径注入的消息同时带 ginno_steer 戳）。
            task_blocks = _task_event_blocks(kwargs)
            if task_blocks:
                # 运行中吸收的回执与普通 steer 一样留在原回合。仅空闲唤醒另起一轮。
                if steer_kw:
                    if acc is not None:
                        acc.extend(task_blocks)
                    else:
                        pending_bands.append(task_blocks)
                    continue
                start_turn()
                # A notification-only receipt has no resume turn. Older compacted
                # snapshots may only retain a keep_ ID and the recovery marker.
                # An idle task wake has no visible user row. Without its own ID,
                # history inherits the prior user turn and cannot retire the live reply.
                if task_blocks[0]["ev"] != "lastwords":
                    assistant_turn = trace_id
                marker = kwargs.get("ginno_lastwords")
                link = marker.get("recovery") if isinstance(marker, dict) else None
                if task_blocks[0]["ev"] == "lastwords" and isinstance(marker, dict):
                    if link is None and isinstance(trace_id, str):
                        link = _legacy_recovery_link(ui, marker, trace_id, session_id)
                    if isinstance(link, dict):
                        task_blocks[0]["recovery"] = link
                if (task_blocks[0]["ev"] == "lastwords" and isinstance(trace_id, str)
                        and (not isinstance(link, dict) or link.get("resumeTurnId") == trace_id)
                        and (trace_id.startswith("lw-") or (
                            trace_id.startswith("keep_") and isinstance(marker, dict)
                            and marker.get("recovery_id")
                        ))):
                    assistant_turn = trace_id
                    if trace_id.startswith("keep_"):
                        task_blocks[0]["legacyResume"] = True
                pending_bands.append(task_blocks)
                continue
            if steer_kw:
                group = _steer_band_blocks(content_raw, steer_kw)
                annotate_history(session_id, kwargs, group)
                if acc is not None:
                    acc.extend(group)
                else:
                    pending_bands.append(group)
                continue
            # WorldState scaffolding messages (plan C2/E3/E4/B1): render the
            # user-facing ones as centered "context" rows (chips in the
            # transcript); hide the per-turn context bundle entirely — it is
            # model scaffolding, not conversation.
            if isinstance(content_raw, str) and (
                content_raw.startswith(ALL_CONTEXT_PREFIXES)
                or content_raw.startswith(LEGACY_WS_UPDATE_MARKERS)
            ):
                if content_raw.startswith(TURN_CONTEXT_PREFIX):
                    continue
                update_display = None
                if content_raw.startswith((UPDATE_MSG_PREFIX, *LEGACY_WS_UPDATE_MARKERS)):
                    update_display, _ = partition_update(content_raw.removeprefix(UPDATE_MSG_PREFIX))
                    if not update_display:
                        continue
                if is_goal_continuation(content_raw):
                    start_turn()
                    assistant_turn = trace_id
                else:
                    flush_assistant()
                # Goal steering messages (continuation / objective-updated) fold
                # into a SHORT centered row — the full prompt is model
                # scaffolding, not conversation (goal-design.md §4.3.2). The E3
                # summary and E4 re-injection follow the same contract: one
                # short row, never the raw machine prefix + full body.
                if content_raw.startswith(GOAL_CONTEXT_PREFIX):
                    display = goal_context_row(content_raw)
                    row_key: str | None = None
                    row_params: dict = {}
                elif content_raw.startswith((SUMMARY_MSG_PREFIX, MID_COMPACT_PREFIX)):
                    display, row_key, row_params = summary_row_parts(content_raw)
                elif content_raw.startswith(REINJECT_MSG_PREFIX):
                    display, row_key, row_params = reinject_row_parts(content_raw)
                else:
                    # The update prefix is a machine marker — never show it.
                    display = update_display if update_display is not None else content_raw
                    row_key = None
                    row_params = {}
                row_block: dict = {"kind": "context", "text": display}
                # Event contract (i18n-design.md §3): key + params ride the
                # block so replay renders localized; text stays the English
                # fallback so old clients / missing keys degrade gracefully.
                if row_key:
                    row_block["i18n_key"] = row_key
                    row_block["params"] = row_params
                ui.append(
                    {
                        "id": getattr(m, "id", None),
                        "role": "system",
                        "blocks": [row_block],
                    }
                )
                continue
            start_turn()
            blocks = _human_ui_blocks(content_raw)
            annotate_history(session_id, kwargs, blocks)
            image_names = m.additional_kwargs.get("ginno_image_names")
            if isinstance(image_names, list):
                images = (block for block in blocks if block["kind"] == "image")
                for block, name in zip(images, image_names):
                    if isinstance(name, str) and name:
                        block["name"] = name
            if attached_files and not ui:
                # first user bubble carries the turn's file chips
                file_blocks = [
                    {
                        "kind": "file",
                        "fileId": f.get("id"),
                        "name": f.get("name"),
                        "path": f.get("path"),
                        "fileKind": f.get("kind"),
                    }
                    for f in attached_files
                ]
                blocks = file_blocks + blocks
            if blocks:
                _ub: dict = {"id": getattr(m, "id", None), "role": "user", "blocks": blocks, "turnId": trace_id}
                _td = (getattr(m, "additional_kwargs", None) or {}).get("ginno_team_delivery")
                if isinstance(_td, dict):
                    _ub.update(_team_receipt_ui(_td))
                ui.append(_ub)
        elif isinstance(m, AIMessage):
            if acc is None:
                acc = []
                acc_id = getattr(m, "id", None)
                # Steer bands absorbed before this step lead the bubble.
                if pending_bands:
                    for _group in pending_bands:
                        acc.extend(_group)
                    pending_bands.clear()
            # turn-meta 对齐键：bubble 内最后一条 AIMessage 的 id（engine 收尾
            # 写 turns.jsonl 用的同一键）。flush 时据此附加耗时+token 小字块。
            if getattr(m, "id", None):
                acc_last_ai_id = m.id
                if message_aliases is not None:
                    acc_source_ids.append(m.id)
            if acc_agent is None:
                acc_agent = (getattr(m, "additional_kwargs", None) or {}).get("agent_id")
            if acc_team_reply is None:
                acc_team_reply = (getattr(m, "additional_kwargs", None) or {}).get(
                    "ginno_team_reply"
                )
            step = list(_ai_content_blocks(getattr(m, "content", ""), glm_blocks))
            # The gateway replays a turn's server_tool_use blocks — and the
            # narration that names the same calls — on every continuation
            # request: show each synthesized bubble/card once. Widget blocks
            # carry their gateway id as ``renderId``.
            for blk in step:
                gid = blk.get("id") if blk.get("kind") == "tool" else blk.get("renderId")
                if gid in glm_blocks:
                    glm_blocks.pop(gid)
                    glm_seen.add(gid)
            # Resolve `web|sN` citation ids to URLs (from web_search outputs)
            # so the 来源 card is clickable on history replay.
            for blk in step:
                if blk.get("kind") == "sources" and blk.get("items"):
                    blk["items"] = _resolve_source_items(blk["items"], ref_map)
            request_id = responses_request_id(m, fallback_id=f"history-{message_index}")
            parts = responses_reasoning_parts(m, request_id=request_id)
            if parts:
                visible_parts = [part for part in parts if part["text"].strip()]
                if visible_parts:
                    step.insert(0, {"kind": "reasoning_summary", "requestId": request_id, "parts": visible_parts})
            else:
                reasoning = (getattr(m, "additional_kwargs", None) or {}).get("reasoning_content")
                if reasoning:
                    step.insert(0, {"kind": "thinking", "text": reasoning})
            for tc in getattr(m, "tool_calls", None) or []:
                nm = tc.get("name")
                args = tc.get("args") or {}
                tid = tc.get("id")
                res = results.get(tid, "")
                if record := code_mode_records.get((message_index, tid)):
                    header, result = record
                    block = {
                        "kind": "tool", "id": tid, "name": nm,
                        "executionMode": "code_mode", "codeMode": header,
                        "content": _code_mode_result_for_ui(_tool_content_str(result.content)) if result else "",
                        "pending": result is None,
                    }
                    if result is not None and result.status == "error":
                        block["failed"] = True
                    if message_aliases is not None and result is not None and result.id:
                        block["_code_mode_message_id"] = result.id
                    step.append(block)
                elif nm == "render_widget":
                    ev = widget_event(args, tid)
                    step.append({
                        "kind": "widget",
                        "widgetKind": ev["kind"],
                        "data": ev["data"],
                        "renderId": ev["render_id"],
                    })
                elif nm == "attach_ref":
                    step.append({
                        "kind": "ref",
                        "refKind": args.get("kind", "file"),
                        "name": args.get("name", ""),
                        "refId": args.get("ref_id", ""),
                    })
                elif nm in WORKFLOW_TOOL_NAMES:
                    if context_out is not None:
                        context_out["external_state"] = True
                    rid = _run_id_in(res)
                    run = (RUN_CACHE.get(rid) if rid else None) or (wf_store.get_run(rid) if rid else None)
                    if run:
                        step.append({"kind": "workflow", "run": run})
                    else:
                        step.append({
                            "kind": "tool", "id": tid, "name": nm, "content": res,
                            "pending": False, "argsPreview": _tool_args_preview(nm, args),
                        })
                elif nm == "ask_user" and (_qb := _question_block(tid, args, res)):
                    # The question card IS the UI for this call — but only for
                    # a call that actually parked or returned a receipt;
                    # _question_block returns None for an error result, which
                    # falls through to the ordinary tool bubble below.
                    step.append(_qb)
                elif nm in ARTIFACT_TOOL_NAMES or nm in RENDER_TOOL_NAMES:
                    pass  # silent / already handled above
                else:
                    failed = tid in failed_tools
                    receipt = receipts.get(tid)
                    preview = {}
                    if nm in ("edit_file", "write_file", "bash", *BROWSER_TOOL_NAMES, *snapshot_tools):
                        result = matched_results.get((message_index, tid))
                        if result and result.name and result.name != nm:
                            result = None
                        res = _tool_content_str(result.content) if result else ""
                        failed = bool(result and result.status == "error")
                        receipt = message_evidence(result)
                        if nm in snapshot_tools and (info := summary(result)):
                            preview["snapshot"] = info
                    if nm in ("edit_file", "write_file"):
                        # Only legacy results without an action artifact may
                        # use the old display strings. Never infer evidence.
                        show_preview = receipt.get("verified") is True
                        if result and result.artifact is None:
                            first_line = res.partition("\n")[0].rstrip("\r")
                            if nm == "edit_file":
                                show_preview = first_line in ("ok", "Edited.")
                            else:
                                show_preview = first_line.startswith("wrote ")
                        if not failed and show_preview:
                            preview = _replay_edit_diff(nm, args, project_slug, session_id)
                    step.append({
                        "kind": "tool", "id": tid, "name": nm, "content": res,
                        "pending": (
                            live_inflight
                            and message_index == last_tool_call_index
                            and tid not in results
                        ),
                        "argsPreview": _tool_args_preview(nm, args),
                        **({"failed": True} if failed else {}),
                        **({"evidence": receipt} if receipt else {}),
                        **({"backgroundTaskId": background_tools[tid]} if tid in background_tools else {}),
                        **({"mcpApp": app_results[tid]} if tid in app_results else {}),
                        **preview,
                    })
                    # Fallback path for code-generated images: if the turn ended
                    # before agent_node could lift the bash marker into
                    # additional_kwargs (crash/interrupt), the persisted
                    # ToolMessage still carries it — surface the pictures here.
                    image_paths = parse_images_marker(raw_results.get(tid, ""))
                    if context_out is not None and image_paths:
                        context_out["external_state"] = True
                    for blk in _gen_image_blocks(
                        image_paths,
                        project_slug, session_id, acc_imgs,
                    ):
                        acc_img_blocks.append(blk)
            # Durable anchor: agent_node lifts this turn's bash-generated image
            # paths into additional_kwargs["ginno_images"] (survives microcompact,
            # which clears old ToolMessage bodies). Resolve them to image blocks.
            gi = (getattr(m, "additional_kwargs", None) or {}).get("ginno_images")
            if isinstance(gi, list):
                if context_out is not None and gi:
                    context_out["external_state"] = True
                for blk in _gen_image_blocks(gi, project_slug, session_id, acc_imgs):
                    acc_img_blocks.append(blk)
            acc.extend(step)
        # ToolMessage: folded into the tool blocks above
    # A steer band no assistant step ever followed (the transcript ends on it):
    # render it as its own full-width row rather than dropping the user's words.
    for group in pending_bands:
        ui.append({"id": None, "role": "user", "blocks": group})
    pending_bands.clear()
    flush_assistant()
    if context_out is not None:
        context_out["ref_map"] = ref_map
        context_out["glm_seen"] = glm_seen
    return ui
