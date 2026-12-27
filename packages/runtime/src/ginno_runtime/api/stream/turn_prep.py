"""Turn-preparation helpers extracted from ``api/stream/turn.py``.

Pure structural move (no behavior change): the steer-payload builder, the
attached-file resolver, the sticky-skill / skill-policy bookkeeping, the
prompt-hook rewrite sync, the mid-turn compaction throttle reset and the
session-sync authority lookups that ``_run_stream`` / ``_run_resume`` need.

The turn module re-exports every name below, so the historical import and
monkeypatch surface (``api.stream.turn.X`` and ``api.stream.X``) is unchanged.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from ... import artifacts as art_store
from ... import files as files_mod
from ... import workflows as wf_store
from ...graph import build_turn_context
from ...lang import t
from ...server_shared import _log
from ...session_sync import authority as _sync_authority
from ...skills.policy import SkillScope
from ..files import _compact_schema, _heal_workspace_ref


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
