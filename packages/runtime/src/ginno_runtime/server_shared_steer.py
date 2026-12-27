"""Steering stash — mid-turn user messages held for the next agent superstep.

Split out of :mod:`ginno_runtime.server_shared` (docs/steering-design.md §3.2);
every name is re-exported there so ``shared.steer_enqueue`` /
``server_shared._STEER_STASH`` call sites and test references stay valid.
"""

from __future__ import annotations

from .server_shared_log import _log

# Steering stash (docs/steering-design.md §3.2): messages the user sent while a
# turn was running, held here until the next `agent` superstep absorbs them.
# graph.agent_node drains this at its entry — that node sits immediately before
# every model request — so a stashed message reaches the model in the SAME turn,
# right after the tool results that were streaming when the user typed it. This
# is Claude Code's mid-turn "absorption" (interactive-mode.md §"When Claude Code
# sends what you queued").
#
# Lifetime = ONE turn segment (invoke or resume): that segment's finally clears
# it, so an entry which missed its absorption window can never leak into a later
# turn. Dropping it is safe because the CLIENT owns the queue: it re-sends any
# entry it never saw acknowledged (as a normal `invoke` when the turn ended, or
# as `steer` again when it is about to resume a turn parked at an interrupt).
# steer_enqueue REPLACES by steer_id, so such a re-send can never duplicate the
# message.
_STEER_STASH: dict[str, list[dict]] = {}
# interactive（用户 composer 插话）条目在段末清场时的去所（2026-11-22
# 巡检 P1）：清场后从排水路径移除（不会被下个 turn 误吸收），等前端
# ⏹/turn-end 发来的 steer.recall 领回。只进不出会话删除时一并清。
_STEER_RECALL_BUFFER: dict[str, list[dict]] = {}


# Key marking the companion message that carries a steered message's attached
# documents (the ``[turn context]`` body prepared at enqueue time). It is what
# lets the image-retention window (graph.strip_old_images) tell such a message
# apart from a real turn start without also matching the ``ginno_steer`` key —
# which the replay builder renders as a band, so the context message must NOT
# carry it.
STEER_CONTEXT_KEY = "ginno_steer_context"


def steer_recall(session_id: str, steer_ids: list[str]) -> list[str]:
    """↑ 取回编辑（2026-11-05 用户反馈「按了 uparrow 还是注入进去了」）：
    从服务端 stash 删除尚未吸收的 steer——只删还在的（已被工具边界吸收的
    无从撤回，返回列表即真实删除集，前端据此决定哪些能弹回 composer）。"""
    ids = set(steer_ids)
    if not ids:
        return []
    stash = _STEER_STASH.get(session_id) or []
    removed = [e.get("steer_id") for e in stash if e.get("steer_id") in ids]
    kept = [e for e in stash if e.get("steer_id") not in ids]
    if kept:
        _STEER_STASH[session_id] = kept
    else:
        _STEER_STASH.pop(session_id, None)
    # recall buffer（2026-11-22 巡检 P1）：段末清场挪进来的 interactive
    # 条目也允许领回——⏹ 打断带未吸收插播时，条目在 buffer 不在 stash。
    buf = _STEER_RECALL_BUFFER.get(session_id) or []
    removed_buf = [e.get("steer_id") for e in buf if e.get("steer_id") in ids]
    if removed_buf:
        kept_buf = [e for e in buf if e.get("steer_id") not in ids]
        if kept_buf:
            _STEER_RECALL_BUFFER[session_id] = kept_buf
        else:
            _STEER_RECALL_BUFFER.pop(session_id, None)
        removed.extend(removed_buf)
    if removed:
        _log.info("steer_recalled session=%s count=%d", session_id, len(removed))
    return removed


def steer_has_queued(session_id: str, steer_id: str) -> bool:
    """该 steer_id 是否已经在 stash / 取回缓冲 / 未提交排水里（同会话）。

    用来识别「已在队条的 steer 重发」——客户端恢复 parked turn 前会
    ``requeueSteersOnResume`` 把所有排队条目原样重发一遍（幂等设计）。
    这类重发**不是**用户在问题卡上输入的新答案，不能走 steer→answer 转换
    （否则排队注入会顶替真实 user_answer，且真实答案因守卫已被消费被丢弃
    ——2026-12-27 实录）。"""
    if not session_id or not steer_id:
        return False
    for bucket in (_STEER_STASH, _STEER_RECALL_BUFFER, _STEER_INFLIGHT):
        for e in bucket.get(session_id) or []:
            if e.get("steer_id") == steer_id:
                return True
    return False


def steer_enqueue(session_id: str, entry: dict) -> None:
    """Stash one steered message, keyed by steer_id (idempotent re-send)."""
    if not session_id:
        return
    lst = [
        e
        for e in _STEER_STASH.get(session_id, [])
        if e.get("steer_id") != entry.get("steer_id")
    ]
    lst.append(entry)
    _STEER_STASH[session_id] = lst


def steer_merge_pending(
    session_id: str, text: str, turn_id: str, steer_id: str = ""
) -> str | None:
    """把新注入文本并入同 turn 尚未吸收的上一条用户注入（2026-11-05）。

    用户连发修正型注入（如先 issue 后 pr）会弹两条「运行中注入」带、落两条
    消息；意图实为一条。这里在入队前合并：命中「同 turn + 纯文本 + 用户来
    源 + 无附件 + 非系统 recursion-warn」的最新一条，文本以空行拼接、
    content_blocks 追加文本块，返回被并入条目的 steer_id——调用方对新
    steer_id 照常 ack（前端队列条目要收），但不再入队，因此只产生一条带、
    一条消息。带附件的注入不合并（payload 语义不清，宁多勿错）。

    同 steer_id 重发（断线重连 exactly-once，2026-11-20）：直接认领已有
    条目并返回其 steer_id——不拼文本、不追加 blocks。否则相似度自比恒为
    1.0，同一条注入会被拼成两份（"X\\n\\nX"）且模型收到双份。"""
    if not session_id or not text:
        return None
    from difflib import SequenceMatcher

    lst = _STEER_STASH.get(session_id) or []
    if not lst:
        return None
    e = lst[-1]  # 只看最后一条：合并的是"刚才那条的修正"，不是历史批次
    if (
        steer_id
        and e.get("steer_id") == steer_id
        and e.get("turn_id") == turn_id
    ):
        # 同 id 同 turn 的重发：幂等认领，队列条目原样。
        return str(e.get("steer_id"))
    prev = e.get("text") or ""
    a, b = prev.strip(), text.strip()
    # 短文本公共子串比例天然虚高（"第一件事"/"第二件事"=0.75）：长度门槛 +
    # 0.8 阈值双保险，修正型注入通常整句复述（~0.95）。
    similar = min(len(a), len(b)) >= 6 and SequenceMatcher(None, a, b).ratio() >= 0.7
    if (
        e.get("turn_id") == turn_id
        and e.get("injected_at")
        and not e.get("origin")
        and not e.get("files")
        and not e.get("images")
        and not e.get("context_text")
        and not str(e.get("steer_id", "")).startswith("recursion-warn-")
        and similar
    ):
        e["text"] = prev + "\n\n" + text
        cb = e.get("content_blocks")
        if isinstance(cb, list):
            cb.append({"type": "text", "text": text})
        return str(e.get("steer_id"))
    return None


def steer_drain(session_id: str) -> list[dict]:
    """Pop every steered message awaiting absorption (graph.agent_node entry)."""
    from .worker_bus.relay import active_delivery

    return [e for e in _STEER_STASH.pop(session_id, None) or []
            if active_delivery(session_id, e.get("extra_kwargs") or {})]


def steer_clear(session_id: str) -> None:
    """Drop the stash at the end of a turn segment (see the lifetime note above)."""
    _STEER_STASH.pop(session_id, None)


def steer_keep_channel(session_id: str) -> None:
    """段末清场变体（engine/heal 收尾用）：丢弃非渠道来源的未吸收条目
    （原 ``steer_clear`` 语义），保留渠道来源（``origin="channel"``）——
    turn 已结束、注入无下家，``run_channel_turn`` 尾部会排水交给 adapter
    补投为后续 turn（channels/base.py）。后台任务注入（origin="task"）
    同待遇：tasks/inject 的补投 watcher 会在 turn 收尾后捞回重投。worker
    协议注入（origin="worker"，2026-10-29）同待遇：未吸收的派活/回传
    留在 stash，等目标的下一个 turn（用户消息/另一次 wake）排水——
    eventual delivery，不静默丢。AgentTeam 投递（origin="team"）同待遇：
    团队投递没有「客户端会重发」这个兜底方（广场发完就 continue），
    清场即永久丢失，而回执已报 delivered——正是本函数要防的空头支票。"""
    buf = _STEER_RECALL_BUFFER.setdefault(session_id, [])
    for _e in steer_drain(session_id):
        if _e.get("origin") in ("channel", "task", "worker", "team"):
            steer_enqueue(session_id, _e)
        else:
            # interactive（用户 composer 插话，无 origin）：design §4.1
            # 「queued for absorption is handed back to the composer」——
            # 挪进 recall buffer 等前端 steer.recall 领回，而不是静默丢
            # 弃；也不留在 stash（避免被下一个 turn 的排水误吸收——那会
            # 变成用户没同意的注入）。会话删除时随 buffer 一并清理。
            buf.append(_e)


# Drained by an agent superstep but not yet COMMITTED with its update
# (session_id -> entries). The window is the model call that is reading them:
# the ack is sent at drain time so the client can place the transcript band at
# the injection point (§3.2) — which means an ack no longer implies "durably in
# state" on its own, and this list is what makes it true again:
#   * the superstep's commit clears it (stream.py, updates/agent branch);
#   * a turn stopped inside that window commits them from _heal_interrupted_turn,
#     so the band the user already saw stays in the transcript;
#   * a parked exit puts them back in the stash for the resumed segment.
_STEER_INFLIGHT: dict[str, list[dict]] = {}


def steer_mark_inflight(session_id: str, entries: list[dict]) -> None:
    if session_id and entries:
        _STEER_INFLIGHT[session_id] = [*(_STEER_INFLIGHT.get(session_id) or []), *entries]


def steer_take_inflight(session_id: str) -> list[dict]:
    """Pop the uncommitted drain (heal path: commit these)."""
    return _STEER_INFLIGHT.pop(session_id, None) or []


def steer_clear_inflight(session_id: str) -> None:
    """Committed (or otherwise resolved): drop the uncommitted-drain record."""
    _STEER_INFLIGHT.pop(session_id, None)


def steer_restash_inflight(session_id: str) -> None:
    """Put an uncommitted drain back for the resumed segment to absorb again."""
    for entry in _STEER_INFLIGHT.pop(session_id, None) or []:
        steer_enqueue(session_id, entry)


def steer_messages(entries: list[dict]) -> list:
    """Persisted HumanMessages for drained steered entries (one or two each).

    ONE builder for the two places that turn a stash entry into state — the
    absorbing ``graph.agent_node`` and the stop-path repair
    ``stream._heal_interrupted_turn``. They must agree byte for byte (a message
    committed by the heal has to look exactly like the one the drain would have
    produced) and the attachment payloads make the mapping fiddly enough that
    two copies would drift.

    Per entry:

    * the steered message itself — ``content_blocks`` (text + ``image_url``
      blocks, converted at enqueue time by ``stream._prepare_steer_payload``)
      when the user attached images, else the raw text. Its id is the
      ``steer_id`` and NEVER a reused turn id: the file checkpointer's delta
      compares ids only, so an id that already exists with different content
      makes the delta store nothing and leaves the OLD content in rebuilt
      history, silently (checkpointer.py ``_try_messages_delta``).
    * when ``context_text`` is present, a SECOND message holding the attached
      documents' ``[turn context]`` body — the same shape ``_run_stream``
      appends at a turn's start — under a derived ``{steer_id}:ctx`` id (new,
      same reason) and the ``STEER_CONTEXT_KEY`` marker.

    Attachment chips for the transcript ride ``additional_kwargs["ginno_steer"]``
    as the METADATA-ONLY summaries ``files`` (``{id, name, path, kind}``) and
    ``images`` (``{name, media_type}``) — the same shape the LIVE band is built
    from, so one renderer serves both. No image payload is stored here: the
    bytes are already in the injected content's ``image_url`` block, and the
    checkpointer rewrites the whole session file per step, so a second copy
    would double every steered message. They are NOT written to the state's
    ``attached_files`` channel either: that one is last-value-wins with no
    reducer and the replay builder hangs its chips on the first user bubble it
    emits, so writing it for a mid-turn message would silently move the
    session's chips onto the wrong bubble.
    """
    # Local imports: this module is imported very early (graph / api.* / server)
    # and must stay cycle-free, while world_state pulls in the skills/memory
    # stack. Both are sys.modules hits after the first drain.
    from langchain_core.messages import HumanMessage

    from .world_state import TURN_CONTEXT_PREFIX

    out: list = []
    for entry in entries or []:
        steer_id = entry.get("steer_id")
        text = (entry.get("text") or "").strip()
        if not steer_id or not text:
            continue  # malformed entry — the client re-sends it as a turn
        kwargs: dict = {
            "steer_id": steer_id,
            "turn_id": entry.get("turn_id") or "",
            "injected_at": entry.get("injected_at") or 0,
        }
        files = entry.get("files")
        if files:
            kwargs["files"] = files
        images = entry.get("images")
        if images:
            kwargs["images"] = images
        blocks = entry.get("content_blocks")
        # ``extra_kwargs``: machine metadata from SYSTEM-side injections (the
        # subagent scheduler's result injection rides the same stash; contract:
        # the persisted HumanMessage carries
        # additional_kwargs["ginno_subagent_result"] = child_id next to
        # ``ginno_steer``). User steers never set it, so the shape is unchanged.
        extra = entry.get("extra_kwargs") or {}
        out.append(
            HumanMessage(
                content=blocks if isinstance(blocks, list) and blocks else text,
                id=steer_id,
                additional_kwargs={"ginno_steer": kwargs, **extra},
            )
        )
        context_text = (entry.get("context_text") or "").strip()
        if context_text:
            out.append(
                HumanMessage(
                    content=f"{TURN_CONTEXT_PREFIX}\n{context_text}",
                    id=f"{steer_id}:ctx",
                    additional_kwargs={STEER_CONTEXT_KEY: {"steer_id": steer_id}},
                )
            )
    return out
