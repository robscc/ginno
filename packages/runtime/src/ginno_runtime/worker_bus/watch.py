"""订阅（worker-protocol-design.md §6.2）：meta ``subscribers[]`` 注册 +
终态钩子回传 + digest（P2）+ 重启对账。

回传复用 ``_inject_result`` 的双路管道（steer 忙 / coalesce wake 闲），
天然继承：订阅者侧合并窗、终态订阅者拒绝、全部竞态防护。一次性语义
（want=terminal 触发即移除订阅）同时就是"已通知"的簿记——崩溃在翻转
与回传之间时订阅还在，启动对账据此补发。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any
from weakref import WeakValueDictionary

from .. import paths
from ..lang import t
from ..server_shared import _SESSIONS, _log, _push_session_event, spawn_bg
from ..session_meta import (
    _IDX_LOCK,
    _find_meta,
    _session_meta_list,
    _session_meta_patch,
    _write_index,
)
from ..session_relations import IndexEdit, RelationError, sync_readonly, unlink
from ..subagent_scheduler import _inject_result
from ..subagent_scheduler.brief import _xml_attr, _xml_text
from .registry import (
    TASK_TYPES,
    TERMINAL_PROJECTED,
    _mtype,
    project_status,
    resolve_target,
)

SUBSCRIBER_CAP = 8
DIGEST_MIN_INTERVAL_S = 300  # 同一订阅者两次 digest 的最小间隔
# digest 节选上限：超过则改文件传递（全文写入会话 digests/ 目录，信封带
# via_file/file 属性，前端展示完整内容 + 「通过文件传递」tip 标明文件位置）。
DIGEST_CAP = 300
_ERROR_PREVIEW_CHARS = 600


def _digest_file_path(session_id: str, now: int):
    """digest 全文落盘路径——共享 tmp 目录（``<tmp>/ginno-digests/``）。

    2026-11-16 用户定规：digest 投给**订阅者**会话，若落在 target 会话私有
    目录（session_files_dir），订阅者跨会话读取不到。改落共享 tmp，任何会话
    都能读。0o700 限属主（单用户桌面，避免世界可读）。内容同时随信封正文
    完整展示，tmp 重启即清也不丢信息。
    """
    import os
    import tempfile
    from pathlib import Path

    d = Path(tempfile.gettempdir()) / "ginno-digests"
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d / f"digest-{session_id[:8]}-{now}.md"

# 进程内"被订阅的 session id"快查表：on_turn_settled 每回合都过一遍
# hook，不能为无订阅的会话付磁盘扫描。watch_worker 是唯一写者，
# reconcile_subscriptions 启动时重建。
_WATCHED: set[str] = set()
# A receipt is sent before releasing the target's delivery lock. Once a cancel
# returns, no earlier fan-out can republish a stale subscription or enqueue it.
_delivery_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _delivery_lock(target_id: str) -> asyncio.Lock:
    lock = _delivery_locks.get(target_id)
    if lock is None:
        lock = asyncio.Lock()
        _delivery_locks[target_id] = lock
    return lock


def _same_watch(entry: dict) -> tuple:
    # Old installations have since but no subscription ID.
    return entry.get("session_id"), entry.get("watch_id", entry.get("since"))


async def cancel_subscription(subscriber_id: str, target_id: str, *, desktop: bool = True) -> dict:
    """Remove precisely this directed subscription, including its digest and terminal modes."""
    try:
        result = await unlink(subscriber_id, target_id, "watching", desktop=desktop)
    except RelationError as exc:
        return {"ok": False, "error": exc.reason}
    return {"ok": True, "watched": False, "target": target_id, "removed": result["removed"]}


def recall_subscription(subscriber_id: str, target_id: str) -> None:
    """Only unconsumed worker notifications. Structural results have no worker tag."""
    from .. import server_shared, subagent_scheduler
    from ..subagent_scheduler.runner import _WAKING_BATCHES
    from . import relay

    def from_watch(extra: dict) -> bool:
        msg = extra.get("ginno_worker_msg") or {}
        return msg.get("from") == target_id and msg.get("kind") in ("digest", "result", "error", "question")

    for store in (server_shared._STEER_STASH, server_shared._STEER_RECALL_BUFFER):
        stash = store.get(subscriber_id, [])
        server_shared.steer_recall(subscriber_id, [e["steer_id"] for e in stash
                                   if e.get("steer_id") and from_watch(e.get("extra_kwargs") or {})])
    batch = _WAKING_BATCHES.get(subscriber_id)
    for queued in (subagent_scheduler._PENDING_INJECTIONS.get(subscriber_id), batch and batch[1]):
        if queued:
            queued[:] = [e for e in queued if not from_watch(e.get("extra") or {})]
    relay.unsubscribe_pending(target_id, subscriber_id)


def _patch_subscribers(slug: str, sid: str, subs: list, *, touch: bool = True) -> None:
    with _IDX_LOCK:
        if _session_meta_patch(slug, sid, {"subscribers": subs}, touch=touch) and sid in _SESSIONS:
            _SESSIONS[sid]["subscribers"] = subs


def _ancestors_of(meta: dict) -> set[str]:
    """沿 parent_session_id 上溯的祖先集（结构性回传已覆盖他们——订阅
    与血缘去重，防同一条结果注入两次）。"""
    out: set[str] = set()
    pid = meta.get("parent_session_id")
    seen: set[str] = set()
    while pid and pid not in seen:
        seen.add(pid)
        out.add(pid)
        found = _find_meta(pid)
        pid = found[0].get("parent_session_id") if found else None
    return out


async def watch_worker(
    subscriber_id: str, target: str, want: str = "terminal", *, exact: bool = False
) -> dict[str, Any]:
    """订阅注册。目标已终态且 want=terminal 时不注册，直接把结果带回
    （工具返回值即回执，省一回合注入）。"""
    if want not in ("terminal", "digest", "cancel"):
        return {"ok": False, "error": "want must be 'terminal', 'digest', or 'cancel'"}
    if want == "cancel" and (exact or _find_meta(target)):
        return await cancel_subscription(subscriber_id, target, desktop=exact)
    if exact:
        tid = target
    else:
        tid, meta, err = resolve_target(target)
        if err or not meta:
            return {"ok": False, "error": err or "unknown target"}
    if want == "cancel":
        return await cancel_subscription(subscriber_id, tid, desktop=exact)
    if subscriber_id == tid:
        return {"ok": False, "error": "invalid target"}
    async with _delivery_lock(tid):
        try:
            with _IDX_LOCK:
                edit = IndexEdit(desktop=exact)
                meta = edit.get(tid)
                owner = edit.get(subscriber_id, optional=not exact)
                result = _register_watch(edit, owner, subscriber_id, tid, meta, want)
        except RelationError as exc:
            if exact:
                raise
            return {"ok": False, "error": exc.reason}
        if result.get("watched"):
            try:
                await _push_session_event(
                    subscriber_id, "worker.waiting",
                    {"target": tid, "want": want, "target_title": str(meta.get("title") or tid[:8])}, "",
                )
            except Exception:
                pass
        return result


def _register_watch(edit: IndexEdit, owner: dict | None, subscriber_id: str, tid: str, meta: dict, want: str) -> dict:
    from ..session_links import stamped
    from .registry import _assignable

    if not _assignable(meta):
        return {"ok": False, "error": "target is not assignable"}
    # main 会话无终态（不会 done/failed/stopped），terminal 订阅永远不触发
    # ——只收 digest（每回合 settle 都过 on_turn_settled_hook，节流推送）。
    if want == "terminal" and _mtype(meta) not in TASK_TYPES:
        return {
            "ok": False,
            "error": t(
                "this session has no terminal state (it is an ongoing "
                "conversation); use want='digest' to follow its progress",
                "该会话是持续对话、没有终态；用 want='digest' 订阅它的进度",
            ),
        }
    st = project_status(tid, meta)
    if want == "terminal" and st in TERMINAL_PROJECTED:
        summary = str((meta.get("subagent") or {}).get("result_summary") or "")[:400]
        return {"ok": True, "already_settled": True, "status": st,
                "result_summary": summary}
    subs = [s for s in (meta.get("subscribers") or []) if isinstance(s, dict)]
    now = int(time.time())
    entry = {"session_id": subscriber_id, "want": want, "since": now, "watch_id": uuid.uuid4().hex}
    # 幂等：重复 watch 刷新（digest 的 last_digest 保留——不因重新订阅
    # 绕过节流）
    kept = []
    for s in subs:
        if s.get("session_id") == subscriber_id and s.get("want") == want:
            entry["watch_id"] = s.get("watch_id", s.get("since", entry["watch_id"]))
            entry["last_digest"] = s.get("last_digest") or 0
            if s.get("last_failed_digest"):
                entry["last_failed_digest"] = s["last_failed_digest"]
        else:
            kept.append(s)
    if len(kept) + 1 > SUBSCRIBER_CAP:
        return {"ok": False,
                "error": f"subscriber cap reached ({SUBSCRIBER_CAP})"}
    edit.set(meta, "subscribers", [*kept, entry])
    if owner:
        edit.set(owner, "linked_auto", stamped(owner, tid, "watching"))
    edit.commit()
    _WATCHED.add(tid)
    _log.info("worker_watch sub=%s target=%s want=%s", subscriber_id, tid, want)
    return {"ok": True, "watched": True, "status": st, "want": want}


def _failure_reason(meta: dict) -> str:
    from ..workflows.secret_redact import redact_text

    error = meta.get("last_error")
    message = error.get("message") if isinstance(error, dict) else ""
    if not message and _mtype(meta) == "delegation":
        message = meta.get("stop_reason")
    reason = redact_text(str(message or "").strip())
    if len(reason) > _ERROR_PREVIEW_CHARS:
        reason = reason[:_ERROR_PREVIEW_CHARS] + "…"
    return reason or t("Open the worker conversation for details.", "请打开员工对话查看详情。")


def _worker_result_text(
    target_id: str, meta: dict, status: str, digest: str = "", msg_id: str = "",
    via_file: bool = False, file_path: str = "", error: str = "",
) -> str:
    """``<ginno_worker_result>`` 信封（前端折员工回传卡）。digest 带标识
    属性；终态回传正文 = result_summary（done）/错误信息。超 cap 的 digest
    带 via_file/file 属性（全文落盘，前端显「通过文件传递」tip + 文件位置）。"""
    title = str(meta.get("title") or target_id[:8])
    goal = str((meta.get("subagent") or {}).get("goal") or meta.get("title") or "")
    if digest:
        body = _xml_text(digest)
        kind = f' kind="digest"'
    elif error:
        body = _xml_text(error)
        kind = ""
    elif status == "done":
        body = _xml_text(str((meta.get("subagent") or {}).get("result_summary") or ""))
        kind = ""
    else:
        body = _xml_text(
            str(meta.get("stop_reason") or status)
            if meta.get("type") == "delegation"
            else status
        )
        kind = ""
    return (
        f'<ginno_worker_result session="{_xml_attr(target_id)}"'
        + (f' msg_id="{_xml_attr(msg_id)}"' if msg_id else "")
        + f' from="{_xml_attr(title)}" status="{_xml_attr(status)}"'
        f' goal="{_xml_attr(goal[:120])}"{kind}'
        + (f' via_file="1" file="{_xml_attr(file_path)}"' if via_file else "")
        + f">\n{body}\n</ginno_worker_result>"
    )


async def notify_settled(target_id: str) -> None:
    """终态通知（幂等：先取走订阅者再投递，重入无害）。

    调用点：subagent gate 的 finalize（done/failed/stopped）、delegation
    的 finalize、启动对账。血缘祖先与目标自身不投（结构性回传已覆盖）。
    """
    async with _delivery_lock(target_id):
        await _notify_terminal(target_id)


async def _notify_terminal(target_id: str) -> None:
    found = _find_meta(target_id)
    if not found or sync_readonly(found[0]):
        return
    meta, slug = found
    subs = [s for s in (meta.get("subscribers") or []) if isinstance(s, dict)]
    if not subs:
        _WATCHED.discard(target_id)
        return
    st = project_status(target_id, meta)
    ancestors = _ancestors_of(meta)
    fire: list[str] = []
    for s in subs:
        if s.get("want") != "terminal":
            continue  # digest 订阅不因终态消耗（keep 统一收）
        sid = str(s.get("session_id") or "")
        if not sid or sid == target_id or sid in ancestors:
            continue  # 血缘/自身：结构性回传已覆盖，不投——但订阅照样消耗
        fire.append(sid)
    # 终态 = 所有 terminal 订阅一次性消耗（触发的投递、被血缘覆盖的、
    # 订阅者已删除的——否则血缘条目永远留在表里泄漏）。只留 digest。
    keep = [s for s in subs if s.get("want") != "terminal"]
    if keep:
        _WATCHED.add(target_id)
    else:
        _WATCHED.discard(target_id)
    if keep != subs:
        _patch_subscribers(slug, target_id, keep)
        # 订阅全部消耗掉的订阅方，其 watching 戳一并去掉（还留 digest 的不动）：
        # 否则面板把它显示成「订阅已失效」要用户手动清理。崩溃在两步之间时戳
        # 残留，仍可由面板「清理失效订阅」收口。
        from ..session_links import unstamp_link

        still = {str(s.get("session_id") or "") for s in keep}
        for consumed in {str(s.get("session_id") or "") for s in subs} - still:
            if consumed:
                unstamp_link(consumed, target_id, "watching")
    if not fire:
        return
    msg_id = f"result-{uuid.uuid4().hex}"
    error = _failure_reason(meta) if st == "failed" else ""
    text = _worker_result_text(target_id, meta, st, msg_id=msg_id, error=error)
    _log.info("worker_notify_settled target=%s status=%s subs=%s",
              target_id, st, ",".join(fire))
    for sid in fire:
        # The result card and toast share the same failure reason and id.
        try:
            await _push_session_event(
                sid, "worker.resumed",
                {"target": target_id, "want": "terminal", "status": st,
                 "target_title": str(meta.get("title") or target_id[:8]),
                 **({"error": error, "msg_id": msg_id} if error else {})}, "",
            )
        except Exception:
            pass
        # 复用注入管道：订阅者忙 → steer；闲 → coalesce wake。回执层级
        # 不追踪（协议 §11-2 一段式决策）。
        try:
            await _inject_result(
                sid, text, target_id,
                extra_kwargs={"ginno_worker_msg": {
                    "from": target_id, "kind": "result", "sent_at": int(time.time()),
                }},
            )
        except Exception:
            _log.exception("worker_notify_failed target=%s sub=%s", target_id, sid)


async def on_turn_settled_hook(session_id: str, turn_id: str = "") -> None:
    """Send progress or the recorded failure for the turn that just settled."""
    if session_id not in _WATCHED:
        # 诊断（2026-11-06 digest 丢失排查）：_WATCHED 是进程内存表，sidecar
        # 重启后靠 reconcile_subscriptions 重建——若此处持续缺席且日志无
        # worker_watch/worker_reconcile，说明对账遗漏了该订阅。
        _log.info("worker_digest_skip_watched_absent session=%s", session_id)
        return
    found = _find_meta(session_id)
    if not found or sync_readonly(found[0]):
        return
    meta, slug = found
    original = {
        _same_watch(s) for s in (meta.get("subscribers") or [])
        if isinstance(s, dict) and s.get("want") == "digest"
        and s.get("session_id") and s["session_id"] != session_id
    }
    if not original:
        return

    error = meta.get("last_error")
    # A manual retry can reuse the UI turn id. Its failure timestamp marks a new attempt.
    failure_key = (
        f"{turn_id}:{error.get('at', '')}"
        if turn_id and isinstance(error, dict) and error.get("turn_id") == turn_id
        else ""
    )
    # Successful turns deliver whenever there is content, regardless of the
    # time since the last update. Failures use the recorded error for this turn.
    excerpt = _failure_reason(meta) if failure_key else await _last_assistant_excerpt(slug, session_id, limit=None)
    if not excerpt:
        _log.info("digest suppressed (no new summarize content) session=%s", session_id)
        return

    # Check the current watch generation and claim the failure under the same
    # lock that removes subscriptions. A replacement watch must not inherit
    # a delivery prepared for the previous watch.
    async with _delivery_lock(session_id):
        found = _find_meta(session_id)
        if not found or sync_readonly(found[0]):
            return
        meta, slug = found
        subs = [s for s in (meta.get("subscribers") or []) if isinstance(s, dict)]
        due = [
            s for s in subs
            if s.get("want") == "digest" and _same_watch(s) in original
            and (not failure_key or s.get("last_failed_digest") != failure_key)
        ]
        if due:
            await _deliver_digest(session_id, meta, slug, subs, due, excerpt, failure_key=failure_key)


async def _deliver_digest(
    session_id: str, meta: dict, slug: str, subs: list[dict], due: list[dict], excerpt: str,
    *, failure_key: str,
) -> None:
    now = int(time.time())
    st = "failed" if failure_key else project_status(session_id, meta)
    _digest_msg_id = f"digest-{uuid.uuid4().hex}"
    via_file = False
    file_path = ""
    if not failure_key and len(excerpt) > DIGEST_CAP:
        try:
            fp = _digest_file_path(session_id, now)
            fp.write_text(excerpt, encoding="utf-8")
            file_path = str(fp)
            via_file = True
        except Exception:
            # 落盘失败不阻断 digest：降级为 inline 全文（仍不截断）。
            _log.exception("worker_digest_file_write_failed session=%s", session_id)
    body = excerpt if failure_key else f"[{st}] {excerpt}"
    # relay-question ②：该 worker 若停在待代答问题上（pending_relay 有
    # 登记条目），digest 附 pending_questions 摘要行——订阅方在看进度的
    # 同时知道「它在等你转达问题」（worker 侧直扫登记表，digest 推给
    # 该 worker 的全部订阅者）。
    try:
        from .relay import _PENDING_RELAY as _PR

        pend = [e for e in _PR.values() if e.get("worker_sid") == session_id]
        if pend and not failure_key:
            qids = ", ".join(str(e.get("qid") or "") for e in pend)
            body += (
                f"\n[relay] {len(pend)} question(s) awaiting relay "
                f"(qid: {qids}) — relay via relay_answer."
            )
    except Exception:
        pass
    text = _worker_result_text(
        session_id, meta, st, digest=body, msg_id=_digest_msg_id,
        via_file=via_file, file_path=file_path,
    )
    updated = {
        "last_digest": now,
        **({"last_failed_digest": failure_key} if failure_key else {}),
    }
    _patch_subscribers(slug, session_id, [{**s, **updated} if s in due else s for s in subs])
    _log.info("worker_digest target=%s status=%s subs=%d", session_id, st, len(due))
    for s in due:
        sid = str(s["session_id"])
        try:
            await _push_session_event(
                sid, "worker.progress",
                {"target": session_id, "want": "digest",
                 "target_title": str(meta.get("title") or session_id[:8]),
                 **({"status": st, "error": excerpt, "msg_id": _digest_msg_id} if failure_key else {})}, "",
            )
        except Exception:
            pass
        try:
            await _inject_result(
                sid, text, session_id,
                extra_kwargs={"ginno_worker_msg": {
                    "from": session_id, "kind": "digest", "sent_at": now,
                }},
            )
        except Exception:
            _log.exception("worker_digest_failed target=%s sub=%s", session_id, sid)


async def _last_assistant_excerpt(slug: str, session_id: str, limit: int | None = 300) -> str:
    """最近一条 assistant 文本。``limit`` 为 None 时返回全文（文件传递模式用），
    否则取前 ``limit`` 字（digest 节选）。"""
    try:
        from langchain_core.messages import AIMessage

        from ..checkpointer import FileCheckpointer
        from ..graph import text_of_content

        tup = await FileCheckpointer(slug).aget_tuple(
            {"configurable": {"thread_id": session_id}}
        )
        messages = (
            ((tup.checkpoint.get("channel_values") or {}).get("messages") or [])
            if tup
            else []
        )
        for m in reversed(messages):
            if isinstance(m, AIMessage):
                text = text_of_content(getattr(m, "content", "")).strip()
                if text:
                    return text[:limit] if limit is not None else text
    except Exception:
        _log.info("worker_digest_excerpt_failed session=%s", session_id)
    return ""


def reconcile_subscriptions() -> None:
    """启动对账（server lifespan 调用）：扫描全部 meta——

    * terminal + 仍有 terminal 订阅 → 补发（崩溃在翻转与回传之间错过的）；
    * 重建 _WATCHED 快查表。
    派发为后台任务：lifespan 里不能 await 网络性回传（可能开 wake turn）。
    """
    from ..session_relations import reconcile_deleted

    reconcile_deleted()
    _WATCHED.clear()
    targets: list[str] = []
    for p in paths.home().glob("projects/*/sessions/_index.json"):
        for m in _session_meta_list(p.parent.parent.name):
            subs = [s for s in (m.get("subscribers") or []) if isinstance(s, dict)]
            if not subs or sync_readonly(m):
                continue
            sid = str(m.get("id") or "")
            _WATCHED.add(sid)
            if project_status(sid, m) in TERMINAL_PROJECTED:
                targets.append(sid)
    if not targets:
        return
    _log.info("worker_reconcile pending=%d", len(targets))

    async def _run() -> None:
        for sid in targets:
            await notify_settled(sid)

    spawn_bg(_run())


def migrate_mounted_links() -> int:
    with _IDX_LOCK:
        return _migrate_mounted_links()


def _migrate_mounted_links() -> int:
    """一次性迁移(2026-12-04 面板改纯订阅):存量手动挂载 ``linked_user``
    → 「回传进度」订阅;``linked_hidden`` 随挂载一起作废(整键移除)。

    - 已有订阅的目标不重复登记(幂等);目标达 SUBSCRIBER_CAP 的跳过并记日志;
    - 目标已删/自链:只清字段;
    - 收敛后(索引里再无这两个键)每次启动零写入。返回迁移的订阅数。
    """
    from ..session_links import stamp_link

    indexed: dict[str, tuple[dict, str]] = {}
    metas: list[tuple[dict, str]] = []
    for p in paths.home().glob("projects/*/sessions/_index.json"):
        slug = p.parent.parent.name
        for m in _session_meta_list(slug):
            metas.append((m, slug))
            if m.get("id"):
                indexed[str(m["id"])] = (m, slug)
    moved = 0
    for m, slug in metas:
        if sync_readonly(m) or ("linked_user" not in m and "linked_hidden" not in m):
            continue
        sid = str(m.get("id") or "")
        for tid in [str(x) for x in (m.get("linked_user") or []) if x]:
            target = indexed.get(tid)
            if not target or tid == sid or sync_readonly(target[0]):
                continue
            tmeta, tslug = target
            subs = [s for s in (tmeta.get("subscribers") or []) if isinstance(s, dict)]
            if any(s.get("session_id") == sid for s in subs):
                continue
            if len(subs) >= SUBSCRIBER_CAP:
                _log.warning("linked_migrate_skip_cap owner=%s target=%s", sid, tid)
                continue
            entry = {"session_id": sid, "want": "digest", "since": int(time.time()),
                     "watch_id": uuid.uuid4().hex}
            _patch_subscribers(tslug, tid, [*subs, entry], touch=False)
            tmeta["subscribers"] = [*subs, entry]
            _WATCHED.add(tid)
            stamp_link(sid, tid, "watching")
            moved += 1
        # _session_meta_patch 跳过 None 值,删键只能走索引直写(锁内)。
        with _IDX_LOCK:
            items = _session_meta_list(slug)
            entry = next((x for x in items if x.get("id") == sid), None)
            if entry is not None:
                entry.pop("linked_user", None)
                entry.pop("linked_hidden", None)
                _write_index(slug, items)
        mem = _SESSIONS.get(sid)
        if mem is not None:
            mem.pop("linked_user", None)
            mem.pop("linked_hidden", None)
    return moved
