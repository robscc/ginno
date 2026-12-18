"""Turn preparation: steer payloads, attached files, graph refresh, _run_stream.

Split out of the former single-module ``api/stream.py`` (pure structural
move — no behavior change). The package ``__init__`` re-exports the whole
historical namespace and mirrors patch writes into the submodules, so
``ginno_runtime.api.stream.X`` keeps working as the import/patch surface.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import WebSocket
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from ... import artifacts as art_store
from ... import context_activity
from ... import files as files_mod
from ... import projects as projects_mod
from ... import server_shared as shared
from ...checkpointer import CODE_MODE_TURN_KEY, FileCheckpointer, checkpoint_code_mode
from ... import vibe_island as _vibe_island
from ... import workflows as wf_store
from ...classifier.middlewares import build_middlewares
from ...code_mode import contract as code_mode_contract
from ...exec_access import MOUNT_KEY
from ...graph import build_all_tools, build_graph, build_turn_context
from ...lang import t
from ...agents.identity import guard_session_agent
from ...server_shared import _log, _push_session_event, spawn_bg
from ...session_sync import authority as _sync_authority
from ...skills.policy import SkillScope
from ...world_state import (
    TURN_CONTEXT_PREFIX,
    UPDATE_MSG_PREFIX,
    SessionCtx,
    context_settings,
    sync_world_state,
)
from ..files import _compact_schema, _heal_workspace_ref
from ..sessions import AGENT_ARCHIVED_EN, AGENT_ARCHIVED_ZH, archived_session_agent
from .heal import _heal_interrupted_turn
from .outcome import TurnOutcome
# 批次 5-2 起的分流入口（legacy 路已删，staged 为唯一引擎路径）。
from .stages import dispatch_stream_graph as _stream_graph

# Default intent for an attachment-only send (no text typed): the picture or
# document IS the request. Same wording as the turn-start fallback in
# _run_stream — a mid-turn steer must not behave differently just because it
# happened while the agent was working. Bilingual via t() (lang.py): the text
# is BOTH the user-visible bubble copy and the model's instruction, so it
# follows the request locale (i18n 分流规则 — prompt/model-context text uses
# inline t(), never a catalog key).
_ATTACH_ONLY_TEXT_EN = (
    "Summarize the files I attached: structure, data quality, and key metrics, "
    "then give a short conclusion."
)
_ATTACH_ONLY_TEXT_ZH = "请概览我附加的文件：结构、数据质量与关键指标，并给出简短结论。"


def _attach_only_text() -> str:
    return t(_ATTACH_ONLY_TEXT_EN, _ATTACH_ONLY_TEXT_ZH)


async def _prepare_steer_payload(
    text: str,
    images: list | None,
    files: list | None,
    slug: str,
    session_id: str,
) -> dict:
    """Turn a steered message's attachments into MODEL-facing payloads.

    Why here, and not in ``graph.agent_node``: the model only ever sees
    attachments through shapes built at the START of a turn — images are merged
    into that turn's entry HumanMessage multimodal content, documents become a
    ``[turn context]`` message via :func:`build_turn_context` — and the node
    that absorbs a mid-turn message cannot rebuild either for it. The node also
    cannot import this module (stream imports graph → cycle), so the conversion
    happens here, at enqueue time, and rides the stash entry as plain data (the
    brief's "path B").

    This is SYNC FILE IO (registry lookups, schema extraction, artifact
    writes), so it MUST be awaited OFF the WebSocket receive loop — see the
    ``asyncio.to_thread`` below: run inline it would stall keepalive and the
    ``stop`` handler for every socket of the session.

    Returns the stash-entry fields: ``text`` (the user's words, or the default
    intent when attachments came alone), ``content_blocks`` (multimodal content
    list — text first, then OpenAI-style ``image_url`` blocks — or None for a
    plain-text steer), ``context_text`` (the ``[turn context]`` body for the
    attached documents, without the prefix, or None) and the transcript
    summaries ``files`` / ``images``.

    The summaries carry METADATA ONLY — deliberately no image payload. The bytes
    are already in the injected HumanMessage's ``image_url`` block, and every
    message the checkpointer stores is carried forward through the session's
    delta chain, so a second copy in ``additional_kwargs`` would double every
    steered message for good (the same reason the frontend downsizes images
    before sending them). A replay that wants a thumbnail takes it from the
    content block.
    """
    imgs = [i for i in (images or []) if isinstance(i, dict) and i.get("data")]
    wanted = [f for f in (files or []) if isinstance(f, dict)]
    text = (text or "").strip()
    if not text and (imgs or wanted):
        text = _attach_only_text()

    content_blocks: list[dict] | None = None
    if imgs:
        parts: list[dict] = [{"type": "text", "text": text}] if text else []
        for img in imgs:
            media = img.get("media_type") or "image/png"
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{media};base64,{img['data']}"},
                }
            )
        content_blocks = parts

    attached: list[dict] = []
    if wanted:
        # Off the receive loop: this touches the file registry, the artifact
        # store and (for spreadsheet/table kinds) the file itself for the schema
        # summary — enough to freeze a turn's worth of ping/stop handling.
        attached = await asyncio.to_thread(
            _resolve_attached_files, wanted, slug, session_id
        )
    context_text = build_turn_context(attached_files=attached) if attached else None
    return {
        "text": text,
        "content_blocks": content_blocks,
        "context_text": context_text,
        # Replay summaries, shaped to match the LIVE band the frontend builds
        # from its own queue item ({files: [{id,name,path,kind}], images:
        # [{name, url}]}) so one renderer serves both. ``kind`` comes from the
        # registry / kind classifier inside _resolve_attached_files, so it
        # agrees with the file chips the turn-start bubble renders.
        "files": [
            {
                "id": a.get("id"),
                "name": a.get("name"),
                "path": a.get("path"),
                "kind": a.get("kind"),
            }
            for a in attached
        ],
        "images": [
            {"name": i.get("name") or "", "media_type": i.get("media_type") or "image/png"}
            for i in imgs
        ],
    }


def _resolve_attached_files(
    files: list | None, slug: str, session_id: str
) -> list[dict]:
    """Turn invoke ``files`` items ({id} or {artifact_id} or {name, path})
    into registry-backed entries carrying a compact schema for table kinds."""
    from ...files import extractors as _ex

    reg = files_mod.get_registry(slug)
    out: list[dict] = []
    for f in files or []:
        if not isinstance(f, dict):
            continue
        entry = None
        if f.get("id"):
            entry = files_mod.get_by_id(f["id"])
        # @artifact mention: resolve the artifact's own file ref. Never call
        # add_artifact here — the artifact already exists, and re-adding under
        # a hardcoded kind would duplicate its right-panel row.
        if entry is None and f.get("artifact_id"):
            art = art_store.get_artifact(slug, f["artifact_id"])
            ref = (art.get("ref") or "").strip() if art else ""
            if art and ref:
                p = Path(ref).expanduser()
                if not p.is_file():
                    # Legacy relative ref (workspace-relative) — heal it
                    # before injection, same as the metadata endpoint does.
                    healed = _heal_workspace_ref(art, slug)
                    if healed:
                        ref, p = healed, Path(healed)
                if p.is_file():
                    entry = reg.find_by_path(str(p)) or reg.register(
                        art.get("name") or p.name,
                        p,
                        session_id=session_id,
                        artifact_id=art.get("id"),
                    )
        if entry is None and f.get("path"):
            p = Path(f["path"]).expanduser()
            if p.is_file():
                art = art_store.add_artifact(
                    slug, "file", f.get("name") or p.name, str(p), session_id
                )
                entry = reg.register(
                    f.get("name") or p.name, p, session_id=session_id, artifact_id=art.get("id")
                )
        if entry is None:
            continue
        item = {
            "id": entry["id"],
            "name": entry["name"],
            "path": entry["path"],
            "kind": entry.get("kind") or _ex.classify(entry["path"]),
        }
        # A user-corrected schema (set via the metadata inspector) wins over
        # the auto-computed one — that's the whole point of allowing edits.
        override = ""
        aid = entry.get("artifact_id")
        if aid:
            art = art_store.get_artifact(slug, aid)
            override = ((art.get("schema") or "") if art else "").strip()
        if override:
            item["schema"] = override
        elif item["kind"] in ("spreadsheet", "table"):
            item["schema"] = _compact_schema(entry["path"])
        out.append(item)
    return out




def _maybe_refresh_session_graph(session: dict, *, code_mode_enabled: bool | None = None) -> None:
    """Rebuild once for a Code Mode selection or MCP drift.

    The compiled graph binds its ToolNode + model toolset at construction;
    MCP servers that connect LATER (late startup connect, a DNS window that
    healed, a mid-session /api/mcp/reload) never reached existing sessions.
    2026-08-10 incident: the registry held 97 DingTalk tools while a
    research session still offered the single MCP tool it had frozen with,
    and the world diff kept announcing counts the agent could not call.

    Drift rule (2026-10-07): rebuild only on GAINS (new tools appeared) or on
    servers removed from the config. A pure LOSS (server configured but down —
    DNS blip, restart window) must NOT strip tools from the session: the model
    keeps seeing them, calls fail with a recoverable "not connected" message,
    and the wrappers re-route to the fresh connection on heal (call-time
    resolution in registry._wrap_tool) — no rebuild, no mid-conversation
    toolset churn that breaks the provider cache prefix and the model's
    narrative continuity.

    Fast path is cheap: ``list_wrapped_tools()`` reads graph-facing tool
    names without constructing langchain wrappers; the heavy rebuild only
    runs on real drift. Agent tools_allow needs no rebuild — agent_node
    re-resolves the agent and re-filters per step.
    """
    from ...mcp.naming import SESSION_TOOL_PREFIX
    from ...mcp.session import scope_of, session_tools
    from ...tool_policy import filter_mcp_tools

    sid = session.get("session_id", "")
    reg = shared._mcp
    scope = scope_of(sid)
    revision = scope.revision if scope else ""
    live = set(reg.list_wrapped_tools()) if reg else set()
    frozen = {name for name in session.get("mcp_tool_names") or [] if not name.startswith(SESSION_TOOL_PREFIX)}
    gained = live - frozen
    orphaned = reg.unconfigured_wrapped_names(frozen) if reg else set()
    from ...desktop_cua import revision as desktop_revision

    desktop_generation = desktop_revision(sid)
    previous_mode = session.get("code_mode_enabled") is True
    if code_mode_enabled is None:
        code_mode_enabled = previous_mode
    if (desktop_generation == session.get("desktop_generation", "")
            and not session.get("memory_mode_dirty") and code_mode_enabled == previous_mode and not gained and not orphaned
            and revision == session.get("session_mcp_revision", "")):
        return
    mcp_tools = filter_mcp_tools(session_tools(sid), session)
    slug = session.get("project_slug") or "default"
    workspace = str(session.get("workspace") or "")
    all_tools = build_all_tools(
        mcp_tools,
        workspace=workspace,
        project_slug=slug,
        session_id=session.get("session_id", ""),
        context_dirs=session.get("context_dirs") or [],
        primary_path=session.get("primary_path") or "",
        # Keep the structural spawn cap across rebuilds (subagent-design.md §4.2).
        subagent_depth=session.get("depth") if session.get("type") == "subagent" else None,
        # And the type-registry tightening (P3 contract 1) — an MCP-drift
        # rebuild must not hand a restricted child its tools back.
        restrict_tools=session.get("restrict_tools") or [],
        skill_dirs=session.get("skill_dirs") or [],
        memory_mode=session.get("memory_mode", "native"),
        # P12-06：专属技能层按固定在会话上的智能体寻址（不信工具入参自报）。
        agent_id=str(session.get("agent_id") or "") or None,
    )
    router, tool_selector = build_middlewares(session.get("session_id", ""))
    graph = build_graph(
        model=session["model"],
        project_slug=slug,
        workspace=workspace,
        mcp_tools=mcp_tools,
        hook_dispatcher=shared._hooks,
        all_tools=all_tools,
        # 模型热切（design §3.2）：MCP 漂移重建同样走 getter，不把模型烤死。
        model_getter=shared.make_session_model_getter(
            session.get("session_id", ""), session["model"]
        ),
        router=router,
        tool_selector=tool_selector,
        code_mode_enabled=code_mode_enabled,
    )
    session.update(graph=graph, code_mode_enabled=code_mode_enabled, desktop_generation=desktop_generation)
    session["all_tool_names"] = [t.name for t in all_tools]
    session["mcp_tool_names"] = [t.name for t in mcp_tools]
    session.pop("memory_mode_dirty", None)
    session["session_mcp_revision"] = revision
    _log.info(
        "graph_refreshed session=%s mcp_tools=%d all_tools=%d code_mode_before=%s code_mode_after=%s",
        session.get("session_id", ""),
        len(mcp_tools),
        len(all_tools),
        previous_mode,
        code_mode_enabled,
    )


def _bound_workflow_view(session: dict) -> dict | None:
    """Load the session-bound workflow definition for turn-context injection.

    Missing / unknown ids return None so an unbound session stays quiet.
    """
    wid = session.get("workflow_id")
    if not wid:
        return None
    try:
        wf = wf_store.get_def(wid)
    except Exception:
        _log.exception("bound_workflow_load_failed session=%s workflow=%s", session.get("session_id"), wid)
        return None
    return wf


def _slash_sticky(skill_name: str | None, project_slug: str,
                  skill_dirs: list[str] | None = None,
                  context: dict | None = None,
                  scope: SkillScope | None = None) -> list[str]:
    """[skill_name] when a slash-invoked skill declares `sticky: true`, else [].

    The sticky_skills channel has an append-only reducer, so this never
    disturbs entries accumulated from earlier turns. ``scope``（统一入口）给定
    时按同一份技能决策重验：被关闭的技能不进入 sticky 通道。"""
    if not skill_name:
        return []
    try:
        from ...skills.loader import SkillLoader, session_access_roots

        if scope is not None:
            sk = SkillLoader(scope=scope).get(skill_name)
        else:
            sk = SkillLoader(project_slug=project_slug,
                             extra_dirs=tuple(skill_dirs or []),
                             access_roots=session_access_roots(context or {})).get(skill_name)
        return [skill_name] if sk and sk.sticky else []
    except Exception:  # noqa: BLE001 — activation bookkeeping must never block a turn
        return []


def _slash_sticky_refs(skill_name: str | None, sticky: list[str],
                       scope: SkillScope | None) -> dict[str, str]:
    """sticky 激活记录的来源标识（scope␟source_id␟正文摘要），供读取时重验。"""
    if not sticky or scope is None:
        return {}
    try:
        from ...skills.loader import SkillLoader
        from ...skills.policy import sticky_ref_of

        sk = SkillLoader(scope=scope).get(skill_name or "")
        return {sk.name: sticky_ref_of(sk)} if sk else {}
    except Exception:  # noqa: BLE001
        return {}


def _skill_policy_snapshot(session: dict, agent_id: str | None) -> dict | None:
    """本轮技能策略快照（统一运行时入口）：按 actor、来源、子任务上限与会话
    策略一次解析，写进 AgentState 供图内 sticky 重验 / extra_allow / shell
    handoff 共用——展示（context breakdown）与运行读同一结果。"""
    try:
        from ...skills.loader import SkillLoader
        from ...skills.policy import SkillScope

        scope = SkillScope.for_session(
            agent_id=agent_id or None,
            session_id=session.get("session_id") or session.get("id"),
            project_slug=session.get("project_slug") or None,
            skill_dirs=session.get("skill_dirs") or [],
        )
        if scope.session is None:
            scope.session = session
        return SkillLoader(scope=scope).policy().to_snapshot()
    except Exception:  # noqa: BLE001 — 快照失败不挡 turn（图内回落角色层重验）
        _log.warning("skill policy snapshot failed sid=%s", session.get("session_id"), exc_info=True)
        return None


def _sync_rewrite_into_content(
    content: Any, rewritten: str, *, imgs: list, attach_only: bool
) -> Any:
    """Issue #6: prompt hook 改写必须进入最终 HumanMessage。``content`` 在
    hook dispatch 之前已按原始文本构建（纯文本 / 多模态 text part / 
    attachment-only 合成文案），这里把改写后的文本同步进这三条路径，否则
    入图的仍是旧 content（改写只反映在 user_text 派生的 query/摘要里）。"""
    if attach_only:
        # 无正文只带附件的合成意图不被空改写覆盖；hook 真给了文本则采纳。
        return _attach_only_text() if not (rewritten or "").strip() else rewritten
    if imgs:
        parts = content if isinstance(content, list) else []
        parts = [
            p for p in parts
            if not (isinstance(p, dict) and p.get("type") == "text")
        ]
        if (rewritten or "").strip():
            parts.insert(0, {"type": "text", "text": rewritten})
        return parts
    return rewritten


def _reset_mid_compact(config: dict) -> None:
    """turn 发起时归零 mid-turn 压缩节流（compaction._MID_STATE，审计 B）。

    ContextVar 版跨 langgraph superstep 丢状态后改为模块级 dict——计数
    会跨 turn 泄漏（上 turn 用满额度的会话，新 turn 永远放行兜底），
    每个真正发起 turn 的入口 best-effort 重置；失败绝不阻断 turn。
    """
    try:
        from ...compaction import reset_mid_compact_state

        reset_mid_compact_state(
            str(((config or {}).get("configurable") or {}).get("thread_id") or "")
        )
    except Exception:  # noqa: BLE001 — best-effort
        pass


async def _reject_identity(
    session_id: str, turn_id: str | None, code: str, session: dict, requested: str | None
) -> None:
    """身份冲突/失效的统一拒绝：notice(kind=error) + message.end，零写入。"""
    bound = session.get("agent_id") or ""
    if code == "SESSION_AGENT_UNBOUND":
        message = (
            "This conversation was created before agents existed and has no agent, so it is "
            "read-only. Start a new conversation under an agent to continue the work."
        )
        key, params = "stream.session_agent_unbound", {"requested": requested or ""}
    elif code == "SESSION_AGENT_LOCKED":
        message = (
            f"This conversation belongs to '{bound}'; its agent can't be switched "
            f"(requested '{requested or ''}'). Start a new conversation under that agent instead."
        )
        key, params = "stream.session_agent_locked", {"bound": bound, "requested": requested or ""}
    else:
        message = (
            f"Agent '{bound or requested or ''}' is unavailable, so this conversation is "
            "read-only. Restore the agent to continue."
        )
        key, params = "stream.agent_unavailable", {"agent": bound or requested or ""}
    _log.warning("turn_rejected_identity session=%s turn=%s code=%s bound=%s requested=%s",
                 session_id, turn_id, code, bound, requested)
    await _push_session_event(
        session_id, "notice",
        {"message": message, "i18n_key": key, "params": params, "kind": "error"},
        turn_id,
    )
    await _push_session_event(session_id, "message.end", {}, turn_id)


async def _run_stream(
    ws: WebSocket | None,
    graph,
    config: dict,
    user_text: str,
    session: dict,
    agent_id: str | None = None,
    images: list | None = None,
    files: list | None = None,
    mention_context: list | None = None,
    skill_name: str | None = None,
    user_extra_kwargs: dict | None = None,
    origin: str = "interactive",
    *,
    use_tool_disclosure: bool = False,
    # Only the interactive WS entry sets this. A handed-off conversation may be
    # typed into from the device that gave it up; every other caller (schedule,
    # subagent, inject, channels, the headless diagnostic…) is refused like any
    # read-only session. Off by default, so a new caller can't opt in by accident.
    allow_remote: bool = False,
) -> TurnOutcome:
    """Append a HumanMessage and stream the agent loop until end or interrupt.

    ``images`` carries ``{"data": <base64>, "media_type": "image/png"}`` items
    from the composer; when present the HumanMessage becomes a multimodal
    content list (OpenAI-style image_url data URLs, which both ChatOpenAI and
    ChatAnthropic accept). ``files`` carries uploaded file refs ({id} or
    {name, path}) resolved via the file registry and injected into the system
    prompt through ``state["attached_files"]``. ``mention_context`` carries
    resolved @mention sections (workflow/memory/non-file artifact) injected
    into the system prompt; ``skill_name`` marks an invoked slash-skill turn.

    ``user_extra_kwargs`` merges machine metadata into the entry HumanMessage's
    ``additional_kwargs`` — the subagent scheduler's result-injection wake turn
    tags its message with ``ginno_subagent_result`` (contract 3); user turns
    never set it.

    ``origin`` tags WHO started the turn: "interactive" (user in the
    composer), "schedule" (scheduler headless), "subagent" (subagent session
    turn). It rides the config into the message.end payload so the frontend
    can skip OS notifications for non-interactive turns — those completions
    are already reported by their own channels (schedule-run / workflow-run
    notices), avoiding double notifications (2026-11-05 盘点).
    """
    # ── 只读镜像（跨设备会话同步：执行权在另一台设备）──────────────────────
    # 本会话是别的设备发来的只读副本时，这里不跑图：发一条明确提示并补
    # message.end 解锁 composer（同下方远端附件拒绝的契约）。放在最顶部，
    # 让全部调用方自动生效——不只是界面发消息，定时任务、子代理、任务注入
    # 等后台入口同样拦住。普通会话是一次命中缓存的索引读，零副作用。
    _rsid = session.get("session_id") or session.get("id") or ""
    _rs_reason = _sync_authority.reason(_rsid) if _rsid else None
    if (_rs_reason == "sync_handoff" and allow_remote
            and (images or files or mention_context or skill_name)):
        # Fail loud rather than forward a stripped turn (same rule as the
        # remote-session path below): the user would believe the attachment
        # reached the other device when only the text did.
        _rtid = ((config or {}).get("configurable") or {}).get("turn_id")
        await _push_session_event(
            _rsid, "notice",
            {"message": t("Attachments, @mentions and skills can't be sent to the other device that "
                          "runs this conversation, so nothing was sent. Send plain text, or take the "
                          "conversation back first (ginno sync reclaim).",
                          "附件、@提及和技能带不到执行这段对话的对方设备，这一轮没有发出。只发纯文本，"
                          "或先把对话接回这台设备（ginno sync reclaim）。"),
             "i18n_key": "stream.sync_remote_attachments_rejected", "kind": "error"},
            _rtid,
        )
        await _push_session_event(_rsid, "message.end", {}, _rtid)
        return TurnOutcome.FAILED
    if _rs_reason == "sync_handoff" and allow_remote:
        # Handed off to another device, and the user is typing HERE. The turn
        # runs over there (the right to write is) and its events come back.
        # Only the interactive path opts in (``allow_remote``); background
        # origins are refused below like any read-only session. Attachments
        # are refused above — they are resolved into the turn by the LOCAL
        # runtime, so forwarding text alone would silently drop them.
        from .sync_remote_turn import run_sync_remote_turn

        return await run_sync_remote_turn(session, user_text, ((config or {}).get("configurable") or {}).get("turn_id"),
                                          agent_id=agent_id, origin=origin)
    if _rs_reason:
        _rtid = ((config or {}).get("configurable") or {}).get("turn_id")
        await _push_session_event(
            _rsid, "notice",
            {"message": t(_sync_authority.READONLY_EN, _sync_authority.READONLY_ZH),
             "i18n_key": "stream.sync_readonly_rejected", "kind": "error",
             # Who holds it, when it was handed off (the page can name them).
             "holder": _sync_holder_name(_rsid)},
            _rtid,
        )
        # notice 不解锁 composer，必须补 message.end（否则输入框锁死）。
        await _push_session_event(_rsid, "message.end", {}, _rtid)
        return TurnOutcome.FAILED

    # ── 归档角色只读（P04-05）────────────────────────────────────────────
    # 会话绑定的角色已归档 → 不跑图、不换人：发一条明确错误并补 message.end
    # 解锁 composer。放在顶部使全部调用方（界面 / 定时续跑 / 团队投递 / 注入）
    # 自动生效；graph._resolve_agent 对归档 id 仍返回配置（只读查看需要）。
    _arc = archived_session_agent(session, agent_id)
    if _arc:
        _rtid = ((config or {}).get("configurable") or {}).get("turn_id")
        await _push_session_event(
            _rsid, "notice",
            {"message": t(AGENT_ARCHIVED_EN, AGENT_ARCHIVED_ZH),
             "i18n_key": "stream.agent_archived_readonly", "kind": "error",
             "code": "AGENT_ARCHIVED", "agent_id": _arc},
            _rtid,
        )
        await _push_session_event(_rsid, "message.end", {}, _rtid)
        return TurnOutcome.FAILED

    # ── 远端会话路由（remote-session-design.md R1，定案 #2 单点收口）────────
    # 会话挂 remote_peer 时，本轮在远端 peer 执行，本地不跑图。放在函数最顶部，
    # 使全部 6 个调用方（ws 交互/deliver、subagent runner、tasks inject、
    # lastwords）自动生效，无需各自判断。
    # **对端离线 fail-fast，绝不静默回退本地**（定案 #7）——否则用户以为在
    # 远端跑、实际动了本机，是最危险的错觉。
    from .remote_turn import remote_peer_of, run_remote_turn

    if remote_peer_of(session):
        # 附件 fail-loud（2026-11-18 远程安全网 C1-P0）：远端路径只转发纯文本
        # user_text——images/files/mention_context/skill_name 都只在本地构图时
        # 注入（多模态 content blocks / [turn context] / sticky skills），转发
        # 等于**静默丢弃**（用户以为文件已带到对端，实际只发了文字）。
        # 安全优先：整轮拒绝 + 明确 notice，绝不剥离附件继续文本。
        _sid = session.get("session_id") or session.get("id") or ""
        _tid = ((config or {}).get("configurable") or {}).get("turn_id")
        _imgs = [i for i in (images or []) if isinstance(i, dict) and i.get("data")]
        _files = [f for f in (files or []) if isinstance(f, dict)]
        _extras = (
            (["附件"] if _imgs or _files else [])
            + (["@ 引用"] if mention_context else [])
            + ([f"skill /{skill_name}"] if skill_name else [])
        )
        if _extras:
            await _push_session_event(
                _sid, "notice",
                {"message": t(
                    "Remote sessions don't support attachments/@mentions/skills "
                    "yet — this turn was cancelled. Resend as plain text.",
                    "远端会话暂不支持附件/@引用/skill：已取消本轮，请重发纯文本。"),
                 "i18n_key": "stream.remote_attachments_rejected",
                 "kind": "error"},
                _tid,
            )
            # 终态帧解锁 composer（同 team 广场分支的契约：notice 不解锁，
            # 必须补 message.end，否则输入框锁死）。
            await _push_session_event(_sid, "message.end", {}, _tid)
            return TurnOutcome.FAILED
        result = await run_remote_turn(
            session, user_text,
            (config.get("configurable") or {}).get("turn_id"),
            agent_id=agent_id,
            origin=origin,
        )
        if not result:
            return TurnOutcome.FAILED
        if result.get("stopped"):
            return TurnOutcome.STOPPED
        if result.get("ok") and result.get("state") == "completed":
            return TurnOutcome.COMPLETED
        if result.get("ok") and result.get("state") in ("input-required", "auth-required"):
            return TurnOutcome.AWAITING_INPUT
        return TurnOutcome.FAILED

    content: Any = user_text
    # origin 标记进 config（engine 收口随 message.end 下发——见 docstring）
    _conf = config.get("configurable") or {}
    _conf["ginno_turn_origin"] = origin
    config["configurable"] = _conf
    imgs = [i for i in (images or []) if isinstance(i, dict) and i.get("data")]
    if imgs:
        parts: list[dict] = []
        if user_text:
            parts.append({"type": "text", "text": user_text})
        for img in imgs:
            media = img.get("media_type") or "image/png"
            parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{media};base64,{img['data']}"}}
            )
        content = parts
    attached = _resolve_attached_files(
        files, session["project_slug"], session.get("session_id", "")
    )
    if attached and not (user_text or "").strip():
        # Drop with no text: synthesize a default intent so the turn still runs.
        # Shared with the mid-turn steer path (_prepare_steer_payload) so an
        # attachment-only send reads the same either way.
        content = _attach_only_text()

    session_id = session.get("session_id", "")
    slug = session["project_slug"]
    turn_id = ((config or {}).get("configurable") or {}).get("turn_id")
    # 身份守卫（agent 技术方案 §4.3，P03-03）：全部入口（HTTP/WS/steer/续跑/
    # 重试/定时/渠道/工具执行）共用同一判定——冲突目标、失效身份与没有身份的
    # 旧会话在写入、入队、记忆注入和模型调用之前拒绝，默认人不得接管。
    effective_agent, _agent_err = guard_session_agent(session, agent_id)
    if _agent_err:
        await _reject_identity(session_id, turn_id, _agent_err, session, agent_id)
        return TurnOutcome.FAILED
    if not effective_agent:
        effective_agent = ""
    native_session = code_mode_contract.native_session_enabled(
        session.get("type"), remote_peer=session.get("remote_peer"), channel=session.get("channel"),
        restricted_exec=session.get(MOUNT_KEY) is not None,
    )
    recovering = origin == "lastwords"
    graph = session["graph"]
    saver = getattr(graph, "checkpointer", None)
    saved = await saver.aget_tuple(config) if isinstance(saver, FileCheckpointer) else None
    if isinstance(saver, FileCheckpointer) and turn_id:
        saver.fork_boundary = (session_id, turn_id, saved.checkpoint["id"] if saved else "")
    initial_mode = session.get("code_mode_initial", session.get("code_mode_enabled")) is True
    previous_mode = checkpoint_code_mode(saved, initial_mode)
    if (native_session and not recovering and saved is not None
            and await asyncio.to_thread(saver.get_pending_interrupt, config)):
        await _push_session_event(session_id, "notice", {
            "message": "A turn is already running; please wait for it to finish",
            "i18n_key": "stream.busy_wait",
        }, turn_id)
        return TurnOutcome.AWAITING_INPUT

    # Mods/classic prompt.submit tap (claude-code-mods-design.md §5.3/§15.6):
    # the classic UserPromptSubmit hooks run first (rewrite applies, block
    # drops), the mods broker after — {drop} ends the turn with a notice,
    # {text} rewrites the body, {context} is injected below as a steer-channel
    # companion message. All BEFORE user_text lands.
    _ps = None
    _prompt_ctx: str | None = None
    _prompt_mod: str | None = None
    _prompt_blocked = False
    try:
        from ...mods.events import dispatch_prompt_submit

        _orig_user_text = user_text
        _ps = await dispatch_prompt_submit(session_id, user_text)
        if _ps.text != user_text:
            # Issue #6: 改写落进最终 HumanMessage（content 与 user_text 同步）。
            content = _sync_rewrite_into_content(
                content,
                _ps.text,
                imgs=imgs,
                attach_only=bool(attached) and not (_orig_user_text or "").strip(),
            )
        user_text = _ps.text
        _prompt_ctx = _ps.context
        _prompt_mod = _ps.mod
        _prompt_blocked = _ps.blocked
    except Exception:
        _log.exception("mods_prompt_submit_failed session=%s", session_id)
    if _prompt_blocked:
        _blocked_by_hook = bool(_ps and _ps.source == "classic")
        await _push_session_event(
            session_id,
            "notice",
            {
                "message": (
                    "Prompt blocked by a hook."
                    if _blocked_by_hook
                    else "This prompt was blocked by a mod."
                ),
                "i18n_key": (
                    "chat.mods.promptBlockedHook"
                    if _blocked_by_hook
                    else "chat.mods.promptBlocked"
                ),
                "params": {},
            },
            turn_id,
        )
        # Terminate the turn frame: nothing downstream will emit message.end
        # (the graph never started), and a socket left busy on a dropped
        # prompt reads as a hung turn on every client.
        await _push_session_event(session_id, "message.end", {}, turn_id)
        return TurnOutcome.FAILED

    # Vibe Island notch:UserPromptSubmit(卡片进入 working,摘要=用户输入)。
    # 用 mods 重写后的文本——与实际进 graph 的一致。开关关闭时 no-op,绝不抛。
    _vibe_island.user_prompt(session_id, user_text)

    if (native_session or recovering) and saved is not None:
        values = saved.checkpoint.get("channel_values", {})
        if values.get("pending_tool_calls") or values.get("code_mode_batch"):
            if previous_mode != (session.get("code_mode_enabled") is True):
                _maybe_refresh_session_graph(session, code_mode_enabled=previous_mode)
            heal_config = {**config, "configurable": {**_conf, CODE_MODE_TURN_KEY: previous_mode}}
            if not await _heal_interrupted_turn(session["graph"], heal_config, parked=True, abandon_code_mode=True):
                raise RuntimeError("Could not close the previous tool batch")

    # Lazy MCP healing + graph refresh: a server that connects AFTER session
    # creation (late startup connect, recovered DNS, mid-session reload) must
    # still reach THIS turn's tool bindings. Retry is fire-and-forget with a
    # cooldown inside; a recovered server triggers the graph rebuild on the
    # NEXT turn (its tools only become live once connect_all finishes).
    from ...mcp.session import prepare_scope, session_tools
    from ...tool_policy import filter_mcp_tools

    await prepare_scope(session)
    selected_mode = native_session
    if recovering:
        # Lastwords starts a replacement turn for unfinished work. Prefer its
        # recorded mode, even if it predates the first input checkpoint.
        recovery_mode = _conf.get(CODE_MODE_TURN_KEY)
        selected_mode = recovery_mode if type(recovery_mode) is bool else previous_mode
    try:
        if shared._mcp and shared._mcp.has_pending_failures():
            spawn_bg(shared._mcp.retry_failed())
        _maybe_refresh_session_graph(session, code_mode_enabled=selected_mode)
    except Exception:
        if session.get("memory_mode_dirty") or (session.get("code_mode_enabled") is True) != selected_mode:
            raise
        _log.exception("graph_refresh_failed session=%s", session_id)
    graph = session["graph"]
    if selected_mode != previous_mode:
        _log.info("code_mode_switch session=%s turn=%s before=%s after=%s",
                  session_id, turn_id, previous_mode, selected_mode)
        _conf["_code_mode_switch"] = True
    _conf[CODE_MODE_TURN_KEY] = selected_mode

    _live_names: dict[str, list[str]] = {}

    def _world_ctx() -> SessionCtx:
        # Live tool/MCP name lists. The session dict freezes these at graph
        # build time — when MCP may still be connecting — which made the world
        # diff oscillate (24→64 / 0→40) and announce phantom changes on every
        # turn. Recompute from the live registries instead (cheap: object
        # construction only, memoized per invoke).
        if not _live_names:
            mcp_tools = filter_mcp_tools(session_tools(session_id), session)
            _live_names["mcp"] = [t.name for t in mcp_tools]
            _live_names["all"] = [
                t.name
                for t in build_all_tools(
                    mcp_tools,
                    workspace=str(session.get("workspace") or ""),
                    project_slug=slug,
                    session_id=session_id,
                    subagent_depth=(
                        session.get("depth") if session.get("type") == "subagent" else None
                    ),
                    # Keep the roster consistent with the BOUND toolset: a
                    # type-restricted subagent session (P3 contract 1) must
                    # not advertise tools its graph cannot call.
                    restrict_tools=session.get("restrict_tools") or [],
                    skill_dirs=list(session.get("skill_dirs") or []),
                    memory_mode=session.get("memory_mode", "native"),
                    agent_id=session.get("agent_id"),
                )
            ]
        return SessionCtx(
            session_id=session_id,
            project_slug=slug,
            agent_id=effective_agent or None,
            mcp_tool_names=list(_live_names["mcp"]),
            all_tool_names=list(_live_names["all"]),
            workspace=str(session.get("workspace") or ""),
            context_dirs=list(session.get("context_dirs") or []),
            primary_path=str(session.get("primary_path") or ""),
            skill_dirs=list(session.get("skill_dirs") or []),
            # 整个会话 dict 作为策略载体（角色上限 / 子任务上限 / 会话禁用同源）。
            tool_policy=session,
        )

    # Microcompact — clear stale tool outputs (rung below E3) BEFORE E3
    # measures tokens: if clearing frees enough, the full summary never fires.
    # Pure state rewrite, no LLM call. Same never-a-blocker contract.
    microcompact_stats = None
    try:
        from ...microcompact import maybe_microcompact_history

        microcompact_stats = await maybe_microcompact_history(session, config)
    except Exception:
        _log.exception("microcompact_failed session=%s", session_id)
    if microcompact_stats:
        notice_id = microcompact_stats.get("notice_id") or f"microcompact:{turn_id or uuid4().hex}"
        activity = await asyncio.to_thread(context_activity.record, slug, session_id, [
            {"id": notice_id, "kind": "tool_cleanup", "count": microcompact_stats["cleared_tool_outputs"]},
        ])
        await _push_session_event(
            session_id,
            "context.microcompacted",
            {
                "cleared_tool_outputs": microcompact_stats["cleared_tool_outputs"],
                "chars_freed": microcompact_stats["chars_freed"],
                "notice_id": notice_id,
                "activity": activity,
            },
            turn_id,
        )

    # E3 — history compaction, checked BEFORE this turn's messages land.
    # Never fires while an interrupt is pending (guarded inside). Failures are
    # logged and swallowed: compaction is an optimization, never a blocker.
    compaction_stats = None
    try:
        from ...compaction import maybe_compact_history
        from ...server_shared import _TURN_STOP

        # The summarizer races the same stop signal as the streaming turn.
        compaction_stats = await maybe_compact_history(
            session,
            config,
            ctx_factory=_world_ctx,
            abort_event=_TURN_STOP.setdefault(session_id, asyncio.Event()),
        )
    except Exception:
        _log.exception("compaction_failed session=%s", session_id)
    if compaction_stats:
        activity = await asyncio.to_thread(context_activity.record, slug, session_id, [
            {"id": f"compaction:{turn_id or uuid4().hex}", "kind": "compaction",
             "count": compaction_stats["compacted_messages"]},
        ])
        await _push_session_event(
            session_id,
            "context.compacted",
            {
                "compacted_messages": compaction_stats["compacted_messages"],
                "kept_messages": compaction_stats["kept_messages"],
                "activity": activity,
            },
            turn_id,
        )

    # C1/C2 — WorldState diff against the session baseline. First sync only
    # records the baseline (the initial system prompt already carries the
    # world); later syncs may yield ONE merged update message + chip event.
    update_text = None
    activity_turn = None
    if context_settings().get("world_state", True):
        try:
            update_text, chip_changes = sync_world_state(_world_ctx())
        except Exception:
            _log.exception("world_state_sync_failed session=%s", session_id)
            update_text, chip_changes = None, []
        if chip_changes:
            visible_changes = []
            activity_entries = []
            activity_turn = turn_id or uuid4().hex
            for change in chip_changes:
                summary, entries = context_activity.partition_update(change["summary"])
                if summary:
                    visible_changes.append({**change, "summary": summary})
                source = {"file": change["file"]} if change.get("file") else {}
                activity_entries.extend(
                    {"id": f"world:{activity_turn}:{entry['kind']}", **entry, **source} for entry in entries
                )
            activity = await asyncio.to_thread(context_activity.record, slug, session_id, activity_entries)
            await _push_session_event(
                session_id, "context.updated", {"changes": visible_changes, "activity": activity}, turn_id
            )
            # Rules and global memory are rebuilt in the stable system layer.
            # Tool roster deltas still tell the model what changed this turn.
            if activity_entries and update_text:
                body, _ = context_activity.partition_update(
                    update_text.removeprefix(UPDATE_MSG_PREFIX), keep_tool_changes=True,
                )
                update_text = f"{UPDATE_MSG_PREFIX}\n{body}" if body else None


    # plan-orchestration：父回合开头保活清单 watcher。server 启动的恢复扫描
    # 只覆盖重启场景；运行期 watcher 崩溃（plan_watcher_crashed）后清单会
    # 静默停摆——这里每回合兜底拉起（幂等，已有 watcher 时零开销）。
    try:
        from ...plans import watcher as _plan_watcher

        _plan_watcher.ensure_watcher(session_id)
    except Exception:  # noqa: BLE001 — 保活失败不带走回合
        _log.exception("plan_watcher_ensure_failed session=%s", session_id)

    # B1 — per-turn volatile context (wiki retrieval / attached files /
    # @mentions) rides a tail message instead of the stable system prompt.
    # Citation framework (citations-design.md): begin this turn's source list
    # so wiki injection (and later web tools) can register what the model
    # actually saw — the trailing citation block validates against it.
    # begin() resets the list, which is exactly the retry-with-same-turn-id
    # semantics; an interrupt-parked turn keeps its list until it completes.
    from ...knowledge import citations as _citations_mod

    _turn_sources = _citations_mod.begin_turn_sources(session_id)
    _src_token = _citations_mod.CURRENT_TURN_SOURCES.set(_turn_sources)
    try:
        # 团队记忆（agent-team-design §5.4）：TEAM.md + 实例 notes。非团队
        # 会话返回空串；memory 内部自兜异常，绝不带走 turn。
        from ...teams import memory as _team_memory

        turn_ctx_text = build_turn_context(
            query=user_text or "",
            attached_files=attached,
            mention_context=mention_context,
            bound_workflow=_bound_workflow_view(session),
            # Repos the file/shell tools reached by absolute path this session
            # (projects.py). Empty for a fresh session → zero-cost.
            projects=projects_mod.known(slug, session_id),
            team_context=_team_memory.turn_context(session_id),
            # instincts 注入按 project 隔离（docs/instincts-design.md §8）；
            # P12：再按绑定的智能体隔离，所有者取固定 session.agent_id。
            project_slug=slug,
            agent_id=effective_agent,
            session_id=session_id,
            turn_id=str(turn_id or ""),
        )
    finally:
        _citations_mod.CURRENT_TURN_SOURCES.reset(_src_token)

    if config.get("configurable", {}).get("delegated_chat_owner_turn"):
        from ...delegated_chat.references import feedback_context, referenced_context

        reports = feedback_context(slug, session_id)
        quotes = await referenced_context(user_text, slug, session_id) if "/delegated-view?" in (user_text or "") else ""
        turn_ctx_text = "\n\n".join(filter(None, (turn_ctx_text, reports, quotes)))

    messages: list = []
    if compaction_stats and compaction_stats.get("reinject"):
        messages.append(HumanMessage(content=compaction_stats["reinject"]))  # E4
    if update_text:
        messages.append(HumanMessage(
            content=update_text,
            additional_kwargs={context_activity.WORLD_ACTIVITY_TURN: activity_turn} if activity_turn else {},
        ))
    if turn_ctx_text:
        messages.append(HumanMessage(content=f"{TURN_CONTEXT_PREFIX}\n{turn_ctx_text}"))
    # The actual user message carries the turn id (origin/main retry chain
    # keys on it); the scaffolding messages above stay id-less.
    extra = dict(user_extra_kwargs or {})
    if imgs:
        extra["ginno_image_names"] = [str(img.get("name") or "") for img in imgs]
    user_kwargs = {"additional_kwargs": extra} if extra else {}
    messages.append(
        HumanMessage(content=content, **({"id": turn_id} if turn_id else {}), **user_kwargs)
    )
    if _prompt_ctx:
        # §15.6: mod-supplied context attaches AFTER the user's message, on
        # the steer channel — the STEER_CONTEXT_KEY marker makes it a
        # mid-turn injected message (graph.is_midturn_injected): it never
        # counts as a turn (ops._op_turns filters it) and never starts one.
        # Deterministic id: a same-turn retry replaces it instead of stacking.
        _ctx_kwargs: dict = {
            "additional_kwargs": {
                shared.STEER_CONTEXT_KEY: {"origin": "mod", "mod": _prompt_mod or ""}
            }
        }
        messages.append(
            HumanMessage(
                content=f'Message from the "{_prompt_mod or "mod"}" mod:\n{_prompt_ctx}',
                **({"id": f"modctx-{turn_id}"} if turn_id else {}),
                **_ctx_kwargs,
            )
        )

    # 斜杠技能的 sticky 激活按统一技能决策重验（被关闭的技能不进通道）。
    _skill_scope = SkillScope.from_session(session)
    _skill_scope.agent_id = effective_agent or _skill_scope.agent_id
    if _skill_scope.session is None:
        _skill_scope.session = session
    _sticky_now = _slash_sticky(skill_name, session["project_slug"],
                                session.get("skill_dirs"), session, _skill_scope)

    input_state = {
        "messages": messages,
        "workspace": session["workspace"],
        "project_slug": session["project_slug"],
        "agent_id": effective_agent,
        "active_skills": [skill_name] if skill_name else [],
        # Slash-invoked sticky skills (sticky: true in SKILL.md — browser,
        # todo) also enter the session-persistent sticky channel. Append-only
        # reducer: [] is a no-op, and prior entries from earlier turns are
        # never cleared. use_skill activations append from the tools node.
        "sticky_skills": _sticky_now,
        "sticky_skill_refs": _slash_sticky_refs(skill_name, _sticky_now, _skill_scope),
        # 本轮技能策略快照（每轮覆盖）：图内只读它，不再各自判断。
        "skill_policy": _skill_policy_snapshot(session, effective_agent),
        "pending_tool_calls": [],
        CODE_MODE_TURN_KEY: selected_mode,
        # Only the accepted interactive invoke carries a snapshot. Every new
        # turn clears the previous one. Resume and retry keep the checkpoint.
        "turn_service_tier": _conf.get("turn_service_tier"),
        # Loaded names stay in the session checkpoint for the shared cache prefix.
        # The interactive entry controls whether this turn may use them.
        "tool_disclosure_enabled": use_tool_disclosure and context_settings().get("tool_disclosure") == "auto",
        "attached_files": attached,
        # Always present (even []) so the channel resets per turn — mentions
        # must not leak into the next turn (same last-value-wins semantics as
        # attached_files; there is no reducer on this key).
        "mention_context": mention_context or [],
        # WorldState mcp section input (A7); persists across steps like the
        # other channels, refreshed on every invoke. Live value (not the
        # session-dict freeze) so the snapshot converges with reality.
        "mcp_tool_names": list(_world_ctx().mcp_tool_names),
        # Session-scoped skill dirs (skill-paths design): last-value-wins
        # channel, refreshed from session meta on every invoke.
        "skill_dirs": list(session.get("skill_dirs") or []),
        # Mounted context folders (context-folders-design.md): stable within a
        # mount set; a change goes through PUT /sessions/{id}/context (or
        # /mount), which rebuilds the graph and updates the session dict.
        "context_dirs": list(session.get("context_dirs") or []),
        "primary_path": str(session.get("primary_path") or ""),
    }
    # Pin the post-compaction, pre-input head by ID only. Retry and resume must not
    # advance it to a partial checkpoint, even when the human message is compacted away.
    active_saver = getattr(graph, "checkpointer", None)
    if (isinstance(active_saver, FileCheckpointer) and turn_id
            and (active_saver is not saver or microcompact_stats or compaction_stats)):
        prior = await active_saver.aget_tuple({"configurable": {"thread_id": session_id}})
        active_saver.fork_boundary = (session_id, turn_id, prior.checkpoint["id"] if prior else "")
    _reset_mid_compact(config)  # 审计 B：新 turn 归零 mid 压缩节流
    return await _stream_graph(graph, config, input_state=input_state)


def _sync_holder_name(session_id: str) -> str:
    try:
        return _sync_authority.holder_name(session_id)
    except Exception:  # noqa: BLE001
        return ""


def _sync_authority_readonly(session_id: str) -> bool:
    """Guarded lookup: the sync package must never be able to break a turn."""
    try:
        from ...session_sync import authority

        return authority.readonly_reason(session_id) is not None
    except Exception:  # noqa: BLE001 — fail open: an unreadable index is not a veto
        return False


async def _run_resume(ws: WebSocket | None, graph, config: dict, resume_value: dict) -> TurnOutcome:
    """Resume the graph from a pending interrupt (e.g. permission ask)."""
    _ro_sid = ((config or {}).get("configurable") or {}).get("thread_id", "")
    if _ro_sid and _sync_authority_readonly(_ro_sid):
        # Nothing can be pending on a read-only copy (no turn ever started
        # here); a resume that arrives anyway is refused like a turn would be.
        _ro_tid = ((config or {}).get("configurable") or {}).get("turn_id")
        await _push_session_event(
            _ro_sid, "notice",
            {"message": t(_sync_authority.READONLY_EN, _sync_authority.READONLY_ZH),
             "i18n_key": "stream.sync_readonly_rejected", "kind": "error"},
            _ro_tid,
        )
        await _push_session_event(_ro_sid, "message.end", {}, _ro_tid)
        return TurnOutcome.FAILED
    # 身份守卫同样覆盖恢复路径（P03-03 重连重放 / 回答待确认问题）：只读的
    # 会话不得经 resume 续跑；判定与回合入口同一函数。
    _id_conf = (config or {}).get("configurable") or {}
    _id_session = shared._SESSIONS.get(_id_conf.get("thread_id", ""))
    if _id_session is not None:
        _, _id_err = guard_session_agent(_id_session, _id_conf.get("agent_id"))
        if _id_err:
            await _reject_identity(
                _id_conf.get("thread_id", ""), _id_conf.get("turn_id"),
                _id_err, _id_session, _id_conf.get("agent_id"),
            )
            return TurnOutcome.FAILED
    # Vibe Island notch:用户已回答/批准,立刻清掉「待批准」提醒(后续 tool
    # 事件/Stop 也会清,这里只是清得更早)。开关关闭时 no-op,绝不抛。
    _sid = ((config or {}).get("configurable") or {}).get("thread_id", "")
    if _sid:
        _vibe_island.permission_result(_sid)
    _reset_mid_compact(config)  # 审计 B：resume 再入也按新 turn 归零节流
    from ... import lastwords

    snap = lastwords.awaiting_recovery_snapshot(_sid) if _sid else None
    if snap:
        from ...subagent_scheduler import revive_subagent_for_recovery

        await revive_subagent_for_recovery(_sid)
        if snap.get("resume_turn_id"):
            config["configurable"].setdefault("turn_id", snap["resume_turn_id"])
    outcome = await _stream_graph(graph, config, command=Command(resume=resume_value))
    if snap and outcome is not None:
        await lastwords.finish_awaiting_recovery(snap, outcome)
    return outcome
