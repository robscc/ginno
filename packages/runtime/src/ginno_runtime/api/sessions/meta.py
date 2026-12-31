"""sessions 元数据域：tags / 已读未读 / PATCH / 运行状态 / 工具策略 /
上下文账本 / 建议 / 历史。

patch_session 覆盖标题、置顶、agent/workflow 换绑与 provider/model/思考
档位热切（原地换模，运行中 turn 下一 superstep 生效）。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Header, HTTPException, Query, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from ... import context_activity
from ... import history_images, history_index
from ... import providers as prov_mod
from ... import server_shared as shared
from ...checkpointer import FileCheckpointer
from ..messages_ui import _code_mode_child_details, _code_mode_header, _code_mode_result_for_ui, _messages_to_ui
from ...exec_access import MOUNT_KEY
from ...model_tags import inherit_model_effort, resolve_model_effort
from ...models import build_model
from ...server_shared import _SESSIONS, _log
from ...memory.hindsight import MemoryMode
from ...reasoning_mode import ReasoningMode, check_persistent, session_mode
from ...service_tier import ServiceTier, local_chat, model_service_tiers, normalize_session_tier
from ...session_meta import (
    _IDX_LOCK,
    _find_meta,
    _session_meta_list,
    _session_meta_patch,
    _session_meta_set_tags,
    _session_slug,
    _tags_fields,
    public_session_meta,
)
from ...session_unread import mark_session_seen as _mark_session_seen
from ...session_unread import mark_session_unread as _session_unread_mark
from . import find_revision
from ._base import router
from .history import address_rows, checkpoint_version, history_revision, paginate, tool_records


# ── Session label/icon（session-label-icon-design.md §1/§2）──────────────────
# icon 受控枚举 8 个；labels ≤3 个、strip 后非空且 ≤20 字符、去重。
SESSION_TAG_ICONS = frozenset(
    {"wrench", "bug", "doc", "release", "research", "chat", "warn", "star"}
)


@router.put("/api/sessions/{session_id}/tags")
async def set_session_tags(session_id: str, req: dict) -> dict:
    """全量覆盖会话的 icon/labels（null/[] 即清除）。纯视觉操作：touch=False
    不改变侧栏排序。非法值 422（带 message）。"""
    icon = req.get("icon")
    if icon is not None and icon not in SESSION_TAG_ICONS:
        raise HTTPException(
            status_code=422,
            detail={
                "ok": False,
                "error": f"invalid icon '{icon}'; must be one of {sorted(SESSION_TAG_ICONS)} or null",
            },
        )
    raw_labels = req.get("labels")
    if raw_labels is None:
        raw_labels = []
    if not isinstance(raw_labels, list) or not all(isinstance(x, str) for x in raw_labels):
        raise HTTPException(
            status_code=422,
            detail={"ok": False, "error": "labels must be an array of strings"},
        )
    labels: list[str] = []
    for raw in raw_labels:
        label = raw.strip()
        if not label:
            raise HTTPException(
                status_code=422,
                detail={"ok": False, "error": "labels must be non-empty after trimming whitespace"},
            )
        if len(label) > 20:
            raise HTTPException(
                status_code=422,
                detail={"ok": False, "error": f"label too long (max 20 chars): '{label}'"},
            )
        if label not in labels:  # 去重（strip 后比较）
            labels.append(label)
    if len(labels) > 3:
        raise HTTPException(
            status_code=422,
            detail={"ok": False, "error": f"too many labels (max 3): got {len(raw_labels)}"},
        )
    slug = _session_slug(session_id)
    if slug is None:
        raise HTTPException(
            status_code=404, detail={"ok": False, "error": "unknown session"}
        )
    updated = _session_meta_set_tags(slug, session_id, icon, labels)
    if updated is None:
        raise HTTPException(
            status_code=404, detail={"ok": False, "error": "unknown session"}
        )
    # 内存条目同步（免得 list 内存兜底分支透出旧值）
    s = _SESSIONS.get(session_id)
    if s is not None:
        if icon is None:
            s.pop("tag_icon", None)
        else:
            s["tag_icon"] = icon
        s["labels"] = list(labels)
    return {"ok": True, "session": {**public_session_meta(updated), **_tags_fields(updated)}}


@router.post("/api/sessions/{session_id}/seen")
async def mark_session_seen_endpoint(session_id: str) -> dict:
    """会话已读上报（前端「正在看」成立时调用，幂等）。写入 touch=False：
    读取不改变侧栏排序。"""
    slug = _session_slug(session_id)
    if slug is None:
        return {"ok": False, "error": "not_found"}
    _mark_session_seen(slug, session_id)
    return {"ok": True}


@router.post("/api/sessions/{session_id}/unread")
async def mark_session_unread_endpoint(session_id: str) -> dict:
    """手动「标为未读」（2026-11-16，session 行右键/扇形菜单）：置
    forced_unread（session_unread），打开会话即随 seen 清除——与 IM 同
    语义。touch=False 不重排侧栏；未找到会话返回 not_found。"""
    slug = _session_slug(session_id)
    if slug is None:
        return {"ok": False, "error": "not_found"}
    ok = _session_unread_mark(slug, session_id)
    return {"ok": ok, **({} if ok else {"error": "not_found"})}


class PatchSessionRequest(BaseModel):
    memory_mode: MemoryMode | None = None
    title: str | None = None
    icon: str | None = None
    agent_id: str | None = None
    provider: str | None = None
    model: str | None = None
    workflow_id: str | None = None
    # 侧栏置顶（sidebar pin）。False 是合法值——_session_meta_patch 只过滤
    # None，所以取消置顶也能落盘。
    pinned: bool | None = None
    # 「接活」标注（worker 协议，扇形菜单入口）：main 会话是否接受派活。
    # 缺省 = 接活（main 本身也是 worker）；False = 用户显式关闭。只对 main
    # 生效，task-typed 天生 worker。
    worker: bool | None = None
    # 思考档位换档(设计 §2):非 None 即换,走与 provider/model 同一条热切
    # 路径(重建 model 对象原地换入,运行中 turn 下一 superstep 生效)。
    thinking_effort: str | None = None
    reasoning_mode: ReasoningMode | None = None
    service_tier: ServiceTier | None = None
    expected_provider: str | None = None
    expected_model: str | None = None


async def _patch_service_tier(session_id: str, req: PatchSessionRequest, tier: ServiceTier) -> dict:
    if any(req.model_dump(exclude={"service_tier", "expected_provider", "expected_model"}, exclude_none=True)):
        raise HTTPException(422, detail={"ok": False, "code": "service_tier_requires_separate_patch"})
    providers = prov_mod.load_providers()
    with _IDX_LOCK:
        found = _find_meta(session_id)
        if not found:
            raise HTTPException(404, detail={"ok": False, "code": "session_not_found"})
        meta, slug = found
        provider = meta.get("provider") or prov_mod.get_default_provider()
        model = meta.get("model") or prov_mod.model_for_provider(providers, provider)
        if (provider, model) != (req.expected_provider, req.expected_model):
            raise HTTPException(409, detail={"ok": False, "code": "session_model_changed"})
        if not local_chat(meta) or tier not in model_service_tiers(providers.get(provider), model):
            raise HTTPException(422, detail={"ok": False, "code": "service_tier_not_supported"})
        updated = _session_meta_patch(slug, session_id, {"service_tier": tier}, touch=False)
        if session := _SESSIONS.get(session_id):
            session["service_tier"] = tier
    await shared._push_session_event(session_id, "session.model_changed", {
        "session_id": session_id, "provider": provider, "model": model,
        "reasoning_mode": meta.get("reasoning_mode", "standard"),
        "service_tier": tier, "effective": "next_turn",
    })
    return {"ok": True, "session": public_session_meta(updated)}


def _reject_agent_rebind(session_id: str, session: dict, patch: dict) -> None:
    """个人会话身份锁（agent 技术方案 §3，P03-02）：``agent_id`` 只在创建时落定。

    携带与绑定不同的目标、或清空（``""``）→ 409 ``SESSION_AGENT_LOCKED``；升级前
    没有身份的旧会话（v1.3 只读）收到任何目标 → 409 ``SESSION_AGENT_UNBOUND``。
    两种拒绝都是整次变更不落盘（附带改的标题/模型一并不写）。回传原值 / 对未
    绑定会话清空是幂等写入，忽略该字段后继续处理其余补丁。团队空间会话走成员
    路由，不受此锁约束。
    """
    from ...agents.identity import LOCKED_CODE, UNBOUND_CODE, has_subject

    if not has_subject(session) or "agent_id" not in patch or patch["agent_id"] is None:
        return
    bound = session.get("agent_id")
    incoming = patch["agent_id"]
    if (bound and incoming == bound) or (not bound and incoming == ""):
        # 回传原值 / 旧会话本就没有身份：对身份无影响，忽略该字段。
        del patch["agent_id"]
        return
    if not bound:
        raise HTTPException(
            status_code=409,
            detail={
                "ok": False,
                "code": UNBOUND_CODE,
                "error": f"session {session_id} has no bound agent (created before agent binding) "
                         "and is read-only; start a new conversation under an agent instead",
            },
        )
    raise HTTPException(
        status_code=409,
        detail={
            "ok": False,
            "code": LOCKED_CODE,
            "error": f"session {session_id} is bound to agent '{bound}'; the agent of a session cannot be changed",
        },
    )


@router.patch("/api/sessions/{session_id}", responses={409: {"description": "Session model changed"}})
async def patch_session(session_id: str, req: PatchSessionRequest) -> dict:
    if req.memory_mode is not None and session_id in shared._RUNNING_TURNS:
        raise HTTPException(409, detail={"code": "memory_mode_turn_running"})
    if req.service_tier is not None:
        return await _patch_service_tier(session_id, req, req.service_tier)
    s = _SESSIONS.get(session_id)
    stored = _find_meta(session_id) if s is None else None
    slug = s["project_slug"] if s else stored[1] if stored else "default"
    patch = req.model_dump(exclude={"expected_provider", "expected_model"})
    _reject_agent_rebind(session_id, (s or (stored[0] if stored else {})) or {}, patch)

    # Per-session model switch (composer model chip): validate before touching
    # meta. NON-structural switches are IN-PLACE (model-assignment-design.md
    # §3.2): the live graph resolves its model through
    # server_shared.make_session_model_getter at every LLM call, so swapping
    # the entry's model takes effect at the next superstep — a running turn
    # keeps streaming its current call on the OLD model, no reconnect needed.
    # Structural patches (agent/workflow rebinding) still pop the entry so the
    # next WS connect rebuilds the graph, same heal path as PUT /api/providers.
    # 思考档位换档(thinking-effort-design §2):非 None 即换("auto" 显式回
    # 缺省),归一成落盘值;与 provider/model 共用同一条热切路径。
    eff_raw = patch.get("thinking_effort")
    eff_changed = eff_raw is not None
    switched = (
        patch.get("provider") is not None
        or patch.get("model") is not None
        or eff_changed
        or req.reasoning_mode is not None
    )
    new_model = None
    if switched:
        cur_meta = next(
            (m for m in _session_meta_list(slug) if m.get("id") == session_id), None
        ) or {}
        providers = prov_mod.load_providers()
        cur_provider = (
            (s or {}).get("model_provider") or cur_meta.get("provider")
            or prov_mod.get_default_provider()
        )
        cur_model = (
            (s or {}).get("model_name") or cur_meta.get("model")
            or prov_mod.model_for_provider(providers, cur_provider)
        )
        if req.reasoning_mode is not None and not cur_meta:
            raise HTTPException(404, detail={"ok": False, "code": "session_not_found"})
        if req.reasoning_mode is not None and (
            (req.expected_provider is not None and req.expected_provider != cur_provider)
            or (req.expected_model is not None and req.expected_model != cur_model)
        ):
            raise HTTPException(409, detail={"ok": False, "code": "session_model_changed"})
        provider = patch.get("provider") or cur_provider
        model = patch.get("model")
        if model == "" or (model is None and patch.get("provider") is not None):
            model = prov_mod.model_for_provider(providers, provider)
        elif model is None:
            model = cur_model
        patch["model"] = model
        target_cfg = providers.get(provider)
        patch["service_tier"] = (
            normalize_session_tier(cur_meta, target_cfg, model)
            if (provider, model) == (cur_provider, cur_model) else "follow"
        )
        mode = req.reasoning_mode
        if mode == "persistent":
            check_persistent(target_cfg, model, eff_raw, eligible=(
                local_chat(cur_meta) and not cur_meta.get("parent_session_id") and MOUNT_KEY not in cur_meta
            ))
            eff_raw = "auto"
            eff_changed = True
        elif mode is None:
            same_binding = (provider, model) == (cur_provider, cur_model)
            keep_mode = same_binding and (eff_raw is None or eff_raw.strip().lower() == "auto")
            mode = session_mode(cur_meta, target_cfg, model) if keep_mode else "standard"
        patch["reasoning_mode"] = mode
        saved_effort = (s or {}).get("thinking_effort") or cur_meta.get("thinking_effort")
        try:
            if eff_changed:
                eff = resolve_model_effort(target_cfg, model, eff_raw, strict=True)
            else:
                eff = inherit_model_effort(
                    providers.get(cur_provider), cur_model, target_cfg, model, saved_effort,
                )
            effort_reset = not eff_changed and not eff and saved_effort not in (None, "", "auto")
            patch["thinking_effort"] = eff or "auto"
            new_model = build_model(
                provider,
                patch.get("model"),
                session_id=session_id,
                thinking_effort=eff,
            )
        except ValueError as e:
            return {"ok": False, "error": str(e)}

    # Inspect the stored meta to honour the title_auto flag. Auto titles come
    # from the first user message (stream._touch_session_title); an explicit
    # rename sticks and an agent switch no longer renames.
    cur = next((m for m in _session_meta_list(slug) if m.get("id") == session_id), None)
    title_auto = (cur or {}).get("title_auto", True)
    if patch.get("title") is not None:
        title_auto = False
        # manual rename wins over a pending LLM subject title (title_gen)
        patch["title_llm_pending"] = False
    patch["title_auto"] = title_auto

    updated = _session_meta_patch(slug, session_id, patch)
    structural = patch.get("agent_id") is not None or patch.get("workflow_id") is not None
    if switched and structural:
        # agent/workflow 换绑是结构变更（persona/toolset/turn context 都变），
        # graph 必须重建：维持既有 pop → 下次连接 _ensure_session 重建。
        _SESSIONS.pop(session_id, None)
        s = None
    elif s is not None:
        if new_model is not None:
            # 模型热切原地更新（design §3.2）：内存条目换模型对象 + 绑定字段。
            # 运行中的 turn 不受打断——graph 的 getter 下一个 superstep 生效；
            # compaction 等读 session["model"] 的路径自动跟随。
            s["model"] = new_model
            s["model_provider"] = provider
            s["model_name"] = patch.get("model")
        for k, v in patch.items():
            # provider/model 走 meta 键名，条目里对应 model_provider/model_name，
            # 已在上面显式更新——跳过，避免写进错误键。
            if v is not None and k not in ("provider", "model"):
                s[k] = v
        s["title_auto"] = title_auto
        if req.memory_mode is not None:
            s["memory_mode_dirty"] = True
    if new_model is not None:
        _log.info(
            "session_model_switched session=%s provider=%s model=%s effort=%s running=%s",
            session_id,
            provider,
            patch.get("model"),
            (s or {}).get("thinking_effort") if s else None,
            session_id in shared._RUNNING_TURNS,
        )
        await shared._push_session_event(
            session_id,
            "session.model_changed",
            {
                "session_id": session_id,
                "provider": provider,
                "model": patch.get("model"),
                # 思考档位随事件同步(设计 §6):其它已打开同会话的客户端据此
                # 更新 chip 角标;auto 也显式给,缺字段时前端保持旧值。
                "thinking_effort": patch["thinking_effort"],
                "reasoning_mode": patch["reasoning_mode"],
                "service_tier": patch["service_tier"],
                "effective": "next_step",
                "effort_reset": effort_reset,
            },
        )
    return {
        "ok": True,
        "session": public_session_meta(updated) if updated else (s and {k: v for k, v in s.items() if k != "graph"}),
    }


@router.get("/api/sessions/{session_id}/state")
async def get_session_state(session_id: str) -> dict:
    """运行时状态机快照（重连 reconcile 用；不持久化，重启回落 idle）。"""
    from ... import session_state

    snap = session_state.get_state(session_id)
    # 派生层：compacting/swapping 以显式写入为准，其余从注册表推导
    snap = {**snap, "state": session_state.derive_state(session_id)}
    return {"ok": True, **snap}


class ToolPolicyBody(BaseModel):
    mode: str = "all"          # all | minimal | custom
    mcp_disabled: list[str] = []
    # server -> graph-facing full names (mcp_<server>_<tool>). Tool-level
    # blacklist layered on top of the server-level one (2026-11-13 拍板).
    mcp_tools_disabled: dict[str, list[str]] = {}
    skills_disabled: list[str] = []


@router.get("/api/sessions/{session_id}/context_breakdown")
async def get_context_breakdown(session_id: str) -> dict:
    """上下文管理面板的账本：工具/技能/系统/历史的 token 组成 + 窗口阈值。

    只读、本地估算（tiktoken o200k_base），不调用模型；数字全标 ≈。
    口径与 TopBar 圆环/压缩阈值共用同一条解析链（usage.context_state /
    compaction._effective_compact_threshold）。
    """
    from ...context_breakdown import build as _build
    from ...session_meta import _resolve_session_meta

    snap = _resolve_session_meta(session_id)
    if not snap:
        return {"ok": False, "error": "session not found"}
    found = _find_meta(session_id)
    info = {**(found[0] if found else {}), **snap}
    if found:
        info["project_slug"] = found[1]
    try:
        return _build(session_id, info)
    except Exception as exc:  # noqa: BLE001 — 面板是辅助视图，不能拖垮会话
        _log.warning("context_breakdown failed session=%s: %s", session_id, exc)
        return {"ok": False, "error": str(exc)}


@router.put("/api/sessions/{session_id}/tool_policy")
async def set_tool_policy(session_id: str, body: ToolPolicyBody) -> dict:
    """Session Tool Policy（2026-11-12 P0）：黑名单制，下一 turn 生效。

    写 meta（真源）+ 运行时 dict；清空 mcp_tool_names 让下一轮的漂移
    检查触发 graph 重建（重建时按 policy 过滤）。运行中 turn 不热插拔。
    """
    from ...mcp.naming import is_mcp_tool_name
    from ...tool_policy import VALID_MODES

    if body.mode not in VALID_MODES:
        return {"ok": False, "error": "bad mode"}
    _m, _slug_dir = _find_meta(session_id) or (None, None)
    if _m is None:
        return {"ok": False, "error": "session not found"}
    # 工具级黑名单只接受 MCP 工具的 graph 全名——builtin 工具永远不可
    # 通过会话策略隐藏（2026-11-12 拍板 ②）。
    tools_disabled: dict[str, list[str]] = {}
    for server, names in (body.mcp_tools_disabled or {}).items():
        clean = sorted(
            {
                str(n)
                for n in (names or [])
                if isinstance(n, str) and is_mcp_tool_name(n)
            }
        )
        if clean:
            tools_disabled[str(server)] = clean
    patch = {
        "tool_policy": {
            "mode": body.mode,
            "mcp_disabled": sorted(set(body.mcp_disabled)),
            "mcp_tools_disabled": tools_disabled,
            "skills_disabled": sorted(set(body.skills_disabled)),
        }
    }
    _session_meta_patch(_slug_dir, session_id, patch)
    s = _SESSIONS.get(session_id)
    if s is not None:
        s["tool_policy"] = patch["tool_policy"]
        s["mcp_tool_names"] = []  # 触发漂移重建（refresh 应用过滤）
        s.pop("session_mcp_revision", None)
    return {"ok": True, **patch["tool_policy"]}


# ---- session history (rebuild the chat UI's block layout from checkpoints) ----


@router.get("/api/sessions/{session_id}/suggestions")
async def session_suggestions(session_id: str) -> dict:
    """V2 P2-1: actionable, execution-derived tips (never for automation)."""
    from ...suggestions import suggestions_for

    return suggestions_for(session_id)


async def _history_snapshot(session_id: str):
    slug = _session_slug(session_id)
    if not slug:
        raise HTTPException(status_code=404, detail={"ok": False, "error": "unknown session"})
    tup = await FileCheckpointer(slug).aget_tuple({"configurable": {"thread_id": session_id}})
    return slug, tup.checkpoint if tup else None


@router.get("/api/sessions/{session_id}/history")
async def get_session_history(
    session_id: str,
    response: Response,
    turns: Annotated[int | None, Query(ge=1, le=80)] = None,
    before: str | None = None,
    refresh: str | None = None,
    coverage: str | None = None,
    revision: str | None = None,
    target: str | None = None,
    index: bool = False,
    x_ginno_image_refs: Annotated[str | None, Header()] = None,
) -> dict:
    """Replay full history, or request a complete-turn page with tool summaries.

    A before cursor navigates backward. A refresh cursor lets readers keep the
    verified prefix while replacing the tail. The optional coverage row is used
    to rebuild that range when the checkpoint rewrites a retained prefix.
    The search index shares the page revision. A matching revision returns
    an unchanged response without rows.
    """
    from ...worker_bus.question_sync import reconcile_on_read

    refs = x_ginno_image_refs == "1" and (index or turns is not None)
    response.headers["Vary"] = "X-Ginno-Image-Refs, X-Ginno-Language"
    has_resolutions = await reconcile_on_read(session_id)
    version_before = None
    if index and turns is None and not has_resolutions:
        project = _session_slug(session_id)
        if project:
            version_before = await run_in_threadpool(find_revision.stamp, project, session_id)
            if version_before and revision and find_revision.matches(project, session_id, version_before, revision):
                return {"ok": True, "revision": revision, "unchanged": True}
    # Sample before reading so a concurrent append can never be acknowledged
    # by an older snapshot. Both indexed and fallback reads use this token.
    if turns is not None:
        slug = _session_slug(session_id)
        if slug and not index and not before and not target:
            version = await run_in_threadpool(checkpoint_version, slug, session_id)
            if version:
                response.headers["X-Ginno-Checkpoint"] = version
                response.headers["Access-Control-Expose-Headers"] = "X-Ginno-Checkpoint"
        if slug and not has_resolutions:
            fast = await run_in_threadpool(
                history_index.serve_history, slug, session_id,
                turns=turns, before=before, refresh=refresh, coverage=coverage,
                revision=revision, target=target, index=index,
            )
            if fast is not None:
                if refs:
                    return await run_in_threadpool(history_images.project, fast, session_id, index)
                return fast
    slug, checkpoint = await _history_snapshot(session_id)
    if not checkpoint and turns is None and not index:
        activity = await run_in_threadpool(context_activity.history, slug, session_id, [])
        return {"ok": True, "messages": [], **({"context_activity": activity} if activity else {})}
    channel = (checkpoint or {}).get("channel_values") or {}
    meta, _ = (_find_meta(session_id) or ({}, None))
    agent_id = meta.get("agent_id") if isinstance(meta, dict) else None
    last_error = meta.get("last_error") if isinstance(meta, dict) and checkpoint else None

    def project() -> dict:
        args = (channel.get("messages") or [], agent_id, channel.get("attached_files") or [])
        records = [] if index else context_activity.history(slug, session_id, args[0])
        activity = {"context_activity": records} if records else {}
        if not index and (summary := (channel.get("tool_disclosure") or {}).get("summary")):
            activity["tool_disclosure"] = summary
        scope = {"project_slug": slug, "session_id": session_id}
        if turns is None:
            # Even unresolved workflow runs and absent image files can appear
            # later without a checkpoint write. Detect them during projection.
            context = {} if version_before else None
            rows = _messages_to_ui(*args, **scope, context_out=context)
            result = {"ok": True, "messages": rows, "last_error": last_error or None, **activity}
            if index:
                address_rows(rows)
                current, _ = history_revision(rows, set(), last_error)
                if version_before and checkpoint and context is not None and not context.get("external_state"):
                    find_revision.remember(slug, session_id, version_before, current)
                if revision == current:
                    return {"ok": True, "revision": current, "unchanged": True}
                result["revision"] = current
            return result
        starts: set[int] = set()
        aliases: dict[str, tuple[int, int | None]] = {}
        rows = _messages_to_ui(*args, **scope, turn_starts=starts, message_aliases=aliases)
        rows, page = paginate(
            rows, starts, aliases, session_id=session_id, turns=turns,
            before=before, refresh=refresh, coverage=coverage, revision=revision, target=target,
            last_error=last_error,
        )
        return {"ok": True, "messages": rows, "last_error": last_error or None, "page": page, **activity}

    def transport():
        result = project()
        return history_images.project(result, session_id, index) if refs else result

    return await run_in_threadpool(transport)


@router.get("/api/sessions/{session_id}/history/images/{key}", response_class=Response)
async def history_image(session_id: str, key: str, edge: int = 0) -> Response:
    import re

    if not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", key) or edge not in (0, 256, 640):
        raise HTTPException(404)
    slug = _session_slug(session_id)
    if not slug:
        raise HTTPException(404)
    async with history_images.limiter():
        result = await run_in_threadpool(history_images.load, slug, session_id, key, edge)
    if not result:
        raise HTTPException(404)
    body, mime = result
    return Response(body, media_type=mime, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })


@router.get("/api/sessions/{session_id}/history/tools/{key}")
async def get_history_tool(session_id: str, key: str) -> dict:
    """Fetch a tool body and diff from the requested session's current history."""
    known_slug = _session_slug(session_id)
    if known_slug:
        fast = await run_in_threadpool(history_index.serve_tool, known_slug, session_id, key)
        if fast is not None:
            return fast
    slug, checkpoint = await _history_snapshot(session_id)
    channel = (checkpoint or {}).get("channel_values") or {}

    def find_tool() -> dict:
        rows = _messages_to_ui(channel.get("messages") or [], None,
                               channel.get("attached_files") or [], project_slug=slug, session_id=session_id)
        address_rows(rows)
        for _, _, block, record_key in tool_records(rows):
            if key == record_key:
                return {"ok": True, "content": block["content"], "diff": block.get("diff")}
        raise HTTPException(status_code=404, detail={"ok": False, "error": "unknown tool output"})

    return await run_in_threadpool(find_tool)


@router.get("/api/sessions/{session_id}/code-mode/runs/{run_id}")
async def get_code_mode_run(session_id: str, run_id: str) -> dict:
    """Read the display projection of a run owned by this local session."""
    from ...code_mode.store import run_details
    from ...workflows.secret_redact import redact_text

    slug = _session_slug(session_id)
    detail = await run_in_threadpool(run_details, slug, session_id, run_id) if slug else None
    if (
        not detail or detail.get("runId") != run_id
        or not (header := _code_mode_header(detail))
        or _session_slug(session_id) != slug
    ):
        raise HTTPException(status_code=404, detail={"ok": False, "error": "unknown code mode run"})
    return {
        **header,
        **{key: redact_text(detail[key]) for key in ("parentToolCallId", "code", "effectiveCode", "status")
           if isinstance(detail.get(key), str)},
        **{key: _code_mode_result_for_ui(detail[key]) for key in ("result", "error")
           if isinstance(detail.get(key), str)},
        "innerCalls": [_code_mode_child_details(child) for child in detail.get("innerCalls", [])
                       if isinstance(child, dict)],
    }
