"""Per-turn side effects: file/preview touches, code.changed, auto-distill,
and citation accounting.

Verbatim move out of ``engine.py`` (pure structural split — no behavior
change). ``engine`` re-imports these names so ``engine.X`` and the package
re-export surface keep working, including the monkeypatch mirror.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from ginno_runtime import jsonx as json

from ... import agents as agents_reg
from ... import artifacts as art_store
from ... import files as files_mod
from ... import paths, usage_store
from ... import server_shared as shared
from ... import vibe_island as _vibe_island
from ... import workflows as wf_store
from ...checkpointer import ABANDONED_TURNS
from ...graph import BLOCK_PREFIX
from ...knowledge import citations as cit
from ...lang import t
from ...server_shared import (
    _PENDING_KIND,
    _PENDING_RESUME,
    _RUNNING_TURNS,
    _SESSION_WS,
    _SESSIONS,
    _TURN_STOP,
    _USAGE_BY_SESSION,
    _WF_RUN_TASKS,
    _ensure_turn_log,
    _ev,
    _log,
    _push_global_event,
    _push_session_event,
    _try_send,
    _turn_lock,
    spawn_bg,
)
from ...session_meta import _find_meta, _session_meta_patch
from ...session_unread import note_turn_finished
from ...tools.artifact_tools import ARTIFACT_TOOL_NAMES
from ...tools.ask_tools import begin_ask_budget
from ...tools.render_tools import (
    RENDER_TOOL_NAMES,
    AttachTagStreamFilter,
    widget_event,
)
from ...tools.workflow_tools import RUN_CACHE, WORKFLOW_TOOL_NAMES
from ...usage import add_usage, cache_hit_ratio, empty_usage, extract_usage
from ...workflows import store as wf_storemod
from .. import server_tools
from ..files import _normalize_file_ref, _register_artifact_file, _session_workspace
from ..messages_ui import _tool_args_preview, _tool_content_str, _truncate_for_ws


async def _tool_file_effects(
    safe_send, emit, slug: str, session_id: str, name_args: tuple[str, dict] | None, content: str,
    ctx=None,
) -> None:
    """After a tool finishes, keep file previews live (docs §7.5):

    1. Structured tools declare their path arg → ``registry.touch`` → the UI
       gets ``preview.invalidate`` for that file.
    2. Opaque tools (bash / MCP) → best-effort: any registered path appearing
       in the tool args is touched.
    3. Registered images → ``image.emit`` so the chat renders them inline.

    With ``ctx`` (the staged pipeline's StreamTurnCtx), image surfacing is
    UNIFORM (image-emit-universal design): the bash-marker branch keeps its
    exact legacy behavior, and a generic fallback at the tail diffs the file
    registry against the turn-start baseline — so pictures registered by ANY
    tool (browser screenshots / MCP image writes / write-then-register) also
    broadcast, not just bash markers.
    """
    if not slug or not name_args:
        return
    name, args = name_args
    from ...files.images import is_bundled_image, parse_images_marker

    turn_id = getattr(ctx, "ui_turn_id", "") or getattr(ctx, "turn_id", "")
    reg = files_mod.get_registry(slug)
    touched: list[str] = []

    def _flatten_emitted(entry: dict) -> None:
        """Post-emit bookkeeping shared by both image branches: record the id
        and flatten the baseline mtime so the generic fallback (and a later
        diff in this turn) never re-broadcasts the same bytes. Uses the
        REGISTRY's float mtime — that is what the fallback compares against."""
        if ctx is not None:
            ctx.emitted_image_ids.add(entry["id"])
            ctx.baseline_image_mtimes[entry["id"]] = float(entry.get("mtime") or 0)

    if name in ("write_file", "edit_file", "read_file", "parse_document"):
        p = (args or {}).get("path")
        if p:
            pp = Path(p).expanduser()
            if not pp.is_absolute():
                # The builtin tools bind relative paths to the session
                # workspace (path_policy._ws), not the sidecar cwd — resolve
                # identically, or touch never matches the registered entry.
                pp = Path(str(_session_workspace(slug, session_id) / p)).expanduser()
            touched.append(files_mod.norm_path(str(pp)))
    elif args:
        try:
            blob = json.dumps(args, ensure_ascii=False, default=str)
        except Exception:
            blob = str(args)
        for e in reg.list_session(session_id) or reg.list_all():
            if e.get("path") and e["path"] in blob:
                touched.append(e["path"])

    # Code-generated images (inline-images design): the bash tool appends a
    # machine marker listing pictures the command wrote into the workspace.
    # Register each one (kind="image"), surface it as an artifact, and
    # broadcast ``image.emit`` so the chat renders it inline. The frontend
    # builds the URL from file_id (BASE-aware); mtime busts the browser cache
    # when a same-named image is regenerated.
    if name == "bash" and content:
        for p in dict.fromkeys(parse_images_marker(content)):
            pp = Path(p).expanduser()
            if not pp.is_file():
                continue
            norm_ref = files_mod.norm_path(str(pp))
            old = reg.find_by_path(norm_ref)
            old_id = old.get("artifact_id") if old else None
            art = art_store.add_artifact(
                slug, "image", pp.name, norm_ref, session_id, automatic=True, turn_id=turn_id,
            )
            entry = reg.register(
                pp.name, str(pp), kind="image", session_id=session_id,
                artifact_id=art.get("id"),
            )
            if old_id != art["id"]:
                await safe_send(emit("artifacts.changed", {}))
            if is_bundled_image(norm_ref):
                _flatten_emitted(entry)
                continue
            try:
                mtime = int(pp.stat().st_mtime)
            except OSError:
                mtime = 0
            await safe_send(
                emit("image.emit", {"file_id": entry["id"], "name": entry["name"], "mtime": mtime})
            )
            _flatten_emitted(entry)
            touched.append(norm_ref)

    # ── Generic image fallback (image-emit-universal) ──────────────────────
    # Non-bash producers (browser screenshots landing on disk, MCP image
    # writes, any tool that writes a picture then registers it) carry no
    # marker, so the branch above never fires for them. Diff the session's
    # registered images against the turn-start baseline instead: an id that
    # is new — or whose mtime moved past the snapshot (regenerated picture)
    # — broadcasts exactly like the bash path. Bash-emitted ids were
    # flattened into the baseline above, so they never double-fire.
    if ctx is not None:
        for e in reg.list_session(session_id):
            fid = e.get("id")
            if not fid or e.get("kind") != "image" or fid in ctx.emitted_image_ids:
                continue
            mtime = float(e.get("mtime") or 0.0)
            if ctx.baseline_image_mtimes.get(fid) == mtime:
                continue
            try:
                pp = Path(str(e.get("path") or ""))
                mtime_i = int(pp.stat().st_mtime) if pp.is_file() else int(mtime)
            except OSError:
                mtime_i = int(mtime)
            # Also record revisions of previously registered images.
            art = art_store.add_artifact(
                slug, "image", e.get("name") or pp.name, str(pp), session_id,
                automatic=True, turn_id=turn_id,
            )
            if e.get("artifact_id") != art["id"]:
                reg.register(
                    e.get("name") or pp.name, str(e.get("path") or ""),
                    kind="image", session_id=session_id,
                    artifact_id=art.get("id"),
                )
                await safe_send(emit("artifacts.changed", {}))
            if is_bundled_image(str(pp)):
                _flatten_emitted(e)
                continue
            await safe_send(
                emit(
                    "image.emit",
                    {"file_id": fid, "name": e.get("name") or pp.name, "mtime": mtime_i},
                )
            )
            _flatten_emitted(e)
            if e.get("path"):
                touched.append(e["path"])

    seen: set[str] = set()
    for p in touched:
        if p in seen:
            continue
        seen.add(p)
        for e in files_mod.touch(p, reason=f"tool:{name}"):
            await safe_send(
                emit("preview.invalidate", {"file_id": e["id"], "reason": f"tool:{name}"})
            )


async def _emit_code_changes(safe_send, emit, slug: str, session_id: str, content, turn_id: str = "") -> None:
    """Broadcast ``code.changed`` for every file a tool result just wrote.

    ``write_file`` / ``edit_file`` append a
    ``<!--ginno-code:[{path,op,version}]-->`` trailer (``files/code_changes.py``,
    code-panel S3 design §4.2-3). One event per file: the tree marks it, an open
    CLEAN tab reloads, an open DIRTY tab fills S2's conflict bar (never
    auto-overwritten, brief §1-5) — which is why the event carries the
    post-write ``version`` (brief §0).

    ``root_id`` is best-effort: longest prefix against the session's roots, or
    ``null`` when the file sits outside every root (the panel then has nowhere
    to place it). Decoration must never break a turn, so the lookup is guarded.
    """
    from ...files.code_changes import match_root_id, parse_code_marker
    from ...files.baselines import base_version_of

    changes = parse_code_marker(content)
    if not changes:
        return

    roots: list[dict] = []
    try:
        # Read-only reuse of the code panel's own session context — the exact
        # root list the panel serves to the frontend, so both sides agree on
        # what "the roots" are. Imported lazily like the other feature-local
        # imports in this module: a module-level import would couple the WS
        # layer to the router module for one best-effort lookup.
        from .. import code as code_panel

        ctx = code_panel._session_ctx(slug, session_id) if slug and session_id else None
        if ctx is not None:
            roots = code_panel._list_roots(ctx)
    except Exception as e:  # noqa: BLE001 — decoration only: never fail the turn
        _log.warning("code_changed_root_lookup session=%s err=%s", session_id, e)
        roots = []

    for ch in changes:
        # Live-diff contract (code-panel-diff-design.md §6.3): the event carries
        # the pre-write baseline version (files/baselines.py) so the frontend
        # knows which anchor to diff against. ``None`` when the agent never
        # wrote this file in this session — old field set is untouched.
        try:
            base_version = base_version_of(session_id, Path(ch["path"]))
        except Exception:  # noqa: BLE001 — decoration only
            base_version = None
        await safe_send(
            emit(
                "code.changed",
                {
                    "session_id": session_id,
                    "path": ch["path"],
                    "op": ch["op"],
                    "version": ch.get("version") or "",
                    "root_id": match_root_id(ch["path"], roots),
                    "base_version": base_version,
                    # P1 (2026-11-04): per-turn grouping for the ChangesPanel's
                    # Per-Turn view (design §6.3). Client-facing ui turn id; null
                    # keeps the payload shape stable when the engine can't see one.
                    "turn_id": turn_id or None,
                },
            )
        )


async def _tool_code_mode_effects(ctx, payload: dict) -> None:
    """Dispatch native file markers for a completed child at most once per segment."""
    effect = payload.get("effect")
    if not isinstance(effect, dict):
        return
    args, content = effect.get("args"), effect.get("content")
    if not isinstance(args, dict) or not isinstance(content, str):
        return
    key = (payload["runId"], payload["innerCallId"])
    if key in ctx.code_mode_effects:
        return
    ctx.code_mode_effects.add(key)
    await _tool_file_effects(
        ctx.safe_send, ctx.emit, ctx.slug, ctx.session_id,
        (payload["name"], args), content, ctx=ctx,
    )
    await _emit_code_changes(ctx.safe_send, ctx.emit, ctx.slug, ctx.session_id, content, ctx.ui_turn_id)


# Auto-distill (world-state-plan A5b, revived dead config): when the pool
# reaches pool_flush_threshold, distill a DRAFT in the background. Draft mode
# guarantees even the automatic path never silently overwrites MEMORY.md — the
# user reviews the diff. Failures are throttled so a broken provider can't
# burn tokens on every turn.
_AUTO_DISTILL_FAIL_AT: float = 0.0
_AUTO_DISTILL_THROTTLE_S = 600.0
# Draft expiry sweep (docs/dream-mode-design.md §4.5): checked at most every
# 10 minutes, so a stale draft stops blocking the pipeline without a per-turn
# stat/list on the drafts directory.
_DRAFT_SWEEP_AT: float = 0.0
_DRAFT_SWEEP_EVERY_S = 600.0


def _maybe_auto_distill(cfg) -> None:
    global _AUTO_DISTILL_FAIL_AT, _DRAFT_SWEEP_AT
    if not cfg.auto_summarize:
        return
    now = time.time()
    if now >= _DRAFT_SWEEP_AT:
        _DRAFT_SWEEP_AT = now + _DRAFT_SWEEP_EVERY_S
        try:
            from ...memory import expire_stale_drafts

            expire_stale_drafts()
        except Exception:  # noqa: BLE001 — hygiene must never break a turn
            pass
    if time.time() < _AUTO_DISTILL_FAIL_AT:
        return
    try:
        from ...memory import has_draft, pool_count

        if has_draft():
            return  # a draft is already awaiting review
        if pool_count() < int(cfg.pool_flush_threshold or 30):
            return
    except Exception:
        return

    async def _auto_distill_task() -> None:
        global _AUTO_DISTILL_FAIL_AT
        try:
            from ...memory import create_draft

            result = await create_draft(trigger="auto")
            if result.get("ok") and result.get("draft"):
                await _push_global_event("memory.changed", {"draft": True})
            elif not result.get("ok") and not result.get("skipped"):
                _AUTO_DISTILL_FAIL_AT = time.time() + _AUTO_DISTILL_THROTTLE_S
                _log.warning("auto_distill_failed error=%s", result.get("error"))
        except Exception:
            _AUTO_DISTILL_FAIL_AT = time.time() + _AUTO_DISTILL_THROTTLE_S
            _log.exception("auto_distill_failed")

    spawn_bg(_auto_distill_task())


async def _process_turn_citations(session_id: str, turn_id: str, text: str) -> list[dict]:
    """Parse the trailing ``<ginno_citations>`` block, validate it against the
    turn's registered sources, and record the wiki usage ledger
    (docs/citations-design.md §2-3). Telemetry-only: never raises outward.

    The same resolved sources drive usage, live display and history replay.
    """
    from ...knowledge import usage as kb_usage
    from ...knowledge import web_usage
    from ...knowledge.config import load_knowledge_config

    sources = cit.end_turn_sources(session_id)
    if not text:
        return []
    cfg = load_knowledge_config()
    if not cfg.citations:
        return []
    entries = cit.parse_citation_block(text)
    if not entries:
        return []

    resolve_wiki = None
    if cfg.usable and any(entry["kind"] == "wiki" for entry in entries):
        from ...knowledge.documents import vault_id
        from ...knowledge.indexer import get_indexer

        corpus = vault_id(cfg.vault_path)
        supplied_vaults = {s.get("vault_id") for s in sources if s.get("kind") == "wiki"}
        # A vault change while the model is answering must never bind an old
        # title/path to the newly configured vault.
        if not supplied_vaults or supplied_vaults == {corpus}:
            try:
                idx = await asyncio.to_thread(get_indexer, cfg.vault_path, cfg.rescan_interval_s,
                                              exclude_dirs=[cfg.raw_dir] if cfg.raw_dir else None)
                indexed = idx.get_entries()
                resolve_wiki = lambda ref: cit.wiki_matches(indexed, ref, corpus)
            except Exception:
                _log.exception("wiki_citation_index_failed session=%s", session_id)

    validated = cit.validate_citations(entries, sources, resolve_wiki=resolve_wiki)
    wiki_checksums = {
        (source.get("vault_id"), source.get("identity")): source.get("checksum") or ""
        for source in sources or [] if source.get("kind") == "wiki"
    }
    invalid: list[str] = []
    web_cited = 0
    for item in validated:
        kind = item.get("kind")
        status = item.get("status")
        ref = item.get("identity") or item.get("ref") or ""
        if kind == "wiki":
            if status == "verified":
                vault = item.get("vault_id") or ""
                kb_usage.record_cited(ref, session_id, turn_id, vault=vault,
                                      checksum=wiki_checksums.get((vault, ref), ""))
            elif status == "index_only":
                kb_usage.record_cited(ref, session_id, turn_id, index_only=True)
            elif status == "unverified":
                invalid.append(item.get("ref") or "")
        elif kind == "web" and status == "verified":
            # Web ledger (citations-design.md §4.6): credit domain + engine.
            # NOTE: no `fetched` flag here — web_fetch already called
            # record_fetched at fetch time; passing it again would double-count
            # the domain's fetched counter.
            try:
                web_usage.record_cited(ref, engine=item.get("engine") or "")
                web_cited += 1
            except Exception:
                _log.exception("web_usage_cited_failed session=%s", session_id)
    if invalid:
        kb_usage.record_invalid(invalid)
    verified = sum(1 for i in validated if i.get("status") == "verified")
    _log.info(
        "turn_citations session=%s turn=%s entries=%d verified=%d invalid=%d",
        session_id,
        turn_id,
        len(validated),
        verified,
        len(invalid),
    )
    return validated
