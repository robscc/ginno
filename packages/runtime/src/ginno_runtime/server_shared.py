"""Process-wide mutable state + event-push helpers shared by all API modules.

server.py used to hold these globals inline; they live here so the per-domain
router modules (api/*.py) can share one registry without importing server.py
(which would create an import cycle — server.py includes the routers).

Everything in this module is mutated in place (dicts/sets/locks) or is a
plain function, so re-exporting the names from server.py keeps existing
call sites and test references valid.
"""

from __future__ import annotations

import asyncio
import time
import logging
from collections import OrderedDict
from contextvars import copy_context
from typing import Any

from ginno_runtime import jsonx as json

from . import paths
from . import vibe_island as _vibe_island

_log = logging.getLogger("ginno.turn")
_log.setLevel(logging.INFO)
_log.propagate = False

# The one rotating handler every ginno-side writer shares (see
# _ensure_turn_log). Kept as a module global so home-move swaps can unwire it
# from the uvicorn loggers it was attached to (below).
_SIDECAR_FH: Any = None

# uvicorn loggers routed through the same sidecar.log handler. Only these two:
# "uvicorn" also serves "uvicorn.error" via propagation (uvicorn.access has
# propagate=False and its own handler, so it needs the direct attach).
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.access")

# 2xx/3xx GET polls that would otherwise flood sidecar.log — the Dock badge
# watcher hits /api/badge every 5s (26.8k lines / 3 days, 39% of the whole
# log) and the web dashboards poll tasks/schedule/connectors/workflow_runs.
# Non-GET and every >=400 status still get through (that is how the
# file-preview 500s were traced), as do GETs on all other paths.
_ACCESS_QUIET_GET_PREFIXES = (
    "/api/badge",
    "/api/health",
    "/api/tasks",
    "/api/schedule",
    "/api/connectors",
    "/api/workflow_runs",
)


def _access_poll_filter(record: logging.LogRecord) -> bool:
    """Keep a uvicorn access record? Drops only quiet-path 2xx/3xx GETs.

    Uvicorn logs ``logger.info('%s - "%s %s HTTP/%s" %d', client_addr,
    method, full_path, http_version, status_code)`` — a 5-tuple in args.
    Anything unexpected (shape change across uvicorn versions, non-access
    record) is KEPT: a filter must never silently eat what it can't parse.
    """
    try:
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        _addr, method, path, _ver, status = args
        if str(method).upper() != "GET" or int(status) >= 400:
            return True
        p = str(path)
        if p.startswith(_ACCESS_QUIET_GET_PREFIXES):
            return False
        return not (p.startswith("/api/sessions/") and p.endswith("/linked"))
    except Exception:
        return True


def _wire_uvicorn_logging(fh: logging.Handler) -> None:
    """Route uvicorn's loggers through the same rotating sidecar.log handler.

    Why: the desktop shell used to pipe the sidecar's stdout/stderr into
    sidecar.log with a never-rotating fd while Python rotated the same path —
    after the first rotation the shell kept appending into the renamed
    archive (sidecar.log.3 measured 12MB against the 5MB cap, timestamps out
    of order). Now Python's handler is the ONLY writer to sidecar.log and the
    shell redirects stdio to sidecar-stdio.log; uvicorn's own stream handlers
    stay in place as that safety net's feed, so nothing is lost if our file
    handler ever fails.

    Called from _ensure_turn_log (lifespan + per turn). Lifespan startup runs
    AFTER uvicorn's dictConfig — attaching earlier would be wiped, since
    dictConfig replaces handlers of the loggers it configures.

    Also stamps every handler here with asctime (uvicorn access lines
    historically carried no timestamp, so they were uncorrelatable with the
    app lines they interleaved) and installs the polling filter above on the
    uvicorn.access logger — logger-level, so it applies to both handlers.
    """
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for name in _UVICORN_LOGGERS:
        lg = logging.getLogger(name)
        # Same values uvicorn's own dictConfig uses — restated so the wiring
        # is self-consistent even when that config never ran (engine import
        # paths in tests; without this, uvicorn.access propagates into
        # "uvicorn" and fh (attached to both) writes every record twice).
        lg.propagate = False
        if not any(h is fh for h in lg.handlers):
            lg.addHandler(fh)
        for h in lg.handlers:
            try:
                h.setFormatter(fmt)
            except Exception:
                pass
        if lg.level == logging.NOTSET or lg.level > logging.INFO:
            lg.setLevel(logging.INFO)
    acc = logging.getLogger("uvicorn.access")
    if not any(f is _access_poll_filter for f in acc.filters):
        acc.addFilter(_access_poll_filter)


def _unwire_uvicorn_logging(fh: logging.Handler) -> None:
    for name in _UVICORN_LOGGERS:
        try:
            logging.getLogger(name).removeHandler(fh)
        except Exception:
            pass


_FRAME_JOURNAL_MAX = 2 * 1024 * 1024  # 单会话 2MB 截断重写（追加式事件账本）
_FRAME_JOURNAL_EVENTS = frozenset({
    "turn.start", "turn.end", "message.start", "message.end", "message.delta_end",
    "turn.error", "error", "interrupt",
})


def _journal_frame(session_id: str, event: str, data: dict) -> None:
    """控制帧事件账本（2026-11-18 fe0d06e 排障沉淀）。

    turn 事件的**收尾帧丢失**（message.end / user.question 等）事后无法定责：
    ws 未断、sidecar.log 只记生命周期不记每帧。这里把低频控制帧（token/thinking
    delta 除外）追加到 ``logs/frames/<session_id>.jsonl``，超 2MB 原地截断重写。
    只写 emit() 出口的帧（客户端可见面），足够回答「服务端到底发没发」。
    任何异常静默——账本绝不能影响 turn 主流程。
    """
    if event not in _FRAME_JOURNAL_EVENTS and not event.startswith(("tool.", "user.", "llm.")):
        return
    try:
        import json as _json
        import time as _time

        d = paths.home() / "logs" / "frames"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{session_id}.jsonl"
        if f.exists() and f.stat().st_size > _FRAME_JOURNAL_MAX:
            f.write_text("")  # 截断重开：旧账价值低，保磁盘
        line = _json.dumps(
            {"t": round(_time.time(), 3), "event": event,
             "id": data.get("id"), "turn_id": data.get("turn_id")},
            ensure_ascii=False,
        )
        with f.open("a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _ensure_turn_log() -> None:
    """Attach a rotating file handler under the *current* paths.home()/logs.

    Done lazily (called per turn) because paths.home() may not be final at import
    time — e.g. tests redirect GINNO_HOME after importing this module. If the home
    moves, the stale handler is swapped so traces always land in the active home
    (the real ~/.ginno in production, the isolated tmp dir in tests)."""
    global _SIDECAR_FH
    try:
        from logging.handlers import RotatingFileHandler
        from pathlib import Path as _Path

        target = (paths.home() / "logs" / "sidecar.log").resolve()
        for h in list(_log.handlers):
            if isinstance(h, RotatingFileHandler):
                if _Path(getattr(h, "baseFilename", "")).resolve() == target:
                    _wire_uvicorn_logging(h)  # idempotent; may run pre-lifespan
                    return  # already pointing at the right file
                _unwire_uvicorn_logging(h)
                _log.removeHandler(h)
                h.close()
        target.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(target, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        _log.addHandler(fh)
        _SIDECAR_FH = fh
        _wire_uvicorn_logging(fh)
    except Exception:  # never let logging setup break a turn
        pass


# Process-wide MCP registry — spawned at startup (lifespan) and swapped by
# /api/mcp/reload. Typed Any to keep this module import-light (the registry
# pulls in the mcp client stack).
_mcp: Any = None
# Hook dispatcher rebuilt from settings at startup.
_hooks: Any = None

# Session registry: holds the compiled graph + metadata (in-memory; the
# on-disk source of truth for the list is the per-slug session index).
# 2026-11-15 内存基线治理：OrderedDict + LRU 帽——旧版每打开会话常驻
# graph+model+全量 tools 且仅删除时 pop，长开进程线性膨胀。逐出跳过活跃
# 会话（running turn / parked resume / live WS）；被逐出会话下次请求经
# _ensure_session 懒重建，语义不变。
_SESSIONS: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
SESSION_REGISTRY_CAP = 16


def session_registry_touch(session_id: str) -> None:
    """LRU 命中刷新（_ensure_session 热带）。"""
    if session_id in _SESSIONS:
        _SESSIONS.move_to_end(session_id)


def session_registry_put(session_id: str, entry: dict[str, Any]) -> None:
    """写入 + LRU 逐出最旧 idle 会话（活跃者跳过）。"""
    _SESSIONS[session_id] = entry
    _SESSIONS.move_to_end(session_id)
    while len(_SESSIONS) > SESSION_REGISTRY_CAP:
        for old_sid in list(_SESSIONS.keys()):
            if old_sid == session_id:
                continue
            if (
                old_sid in _RUNNING_TURNS
                or old_sid in _PENDING_RESUME
                or old_sid in _SESSION_WS
                or ((task := _TURN_TASKS.get(old_sid)) is not None and not task.done())
            ):
                continue
            evicted = _SESSIONS.pop(old_sid)
            if evicted.get("session_mcp"):
                from .mcp.session import detach_scope

                scope = detach_scope(old_sid)
                if scope:
                    spawn_bg(scope.close())
            break
        else:
            break  # 全活跃，不逐出
# Per-session cumulative model usage (plan D2/D4). In-memory only — resets on
# runtime restart, matching the "this app session" meaning users expect.
_USAGE_BY_SESSION: dict[str, dict[str, int]] = {}

# Background workflow-run tasks (run_id -> asyncio.Task); kept alive + awaitable
# so the run trigger can be fire-and-forget in prod yet deterministic in tests.
_WF_RUN_TASKS: dict[str, Any] = {}

# Live session WebSockets (session_id -> [WebSocket]); used to push run.* events
# into the conversation that a run is bound to (design A: run 回到对话). Self-cleans
# on send failure (disconnected sockets are dropped). Since 2026-08-05 the
# per-turn stream also broadcasts through this registry (see _stream_graph):
# turn events are no longer tied to the one socket that sent the invoke, so a
# mid-turn reconnect keeps receiving the running stream.
_SESSION_WS: dict[str, list[Any]] = {}

# Sessions with a turn currently streaming (session_id -> turn_id). Answers the
# client's `turn_state` query after a reconnect so the UI can distinguish
# "stream will resume" from "turn is gone — reconcile from history".
_RUNNING_TURNS: dict[str, str] = {}

# Task executing a background wake, keyed by (session_id, turn_id). A wake can
# run inline in the assigning session's task, so keep this liveness signal
# separate from _TURN_TASKS, whose entries the WS stop watchdog can cancel.
_WAKE_TURN_TASKS: dict[tuple[str, str], asyncio.Task[Any]] = {}

# Task executing a turn, keyed by (session_id, ui_turn_id) — stamped by the
# engine at the same chokepoint as _RUNNING_TURNS_AT (stages/run.py
# _setup_identity), so EVERY entry point that runs a real turn (background
# task wake, goal continuation, schedule, channel, cli, a2a inbound…) has a
# live-task signal, not only the WS invoke path (_TURN_TASKS) and the
# scheduler's wake turns (_WAKE_TURN_TASKS).
#
# Why a table of its own (2026-12-12 log audit): headless entries only armed
# _RUNNING_TURNS, so `running_turn_alive` saw "no live task" and healed a
# turn that was still running once it passed RUNNING_TURN_STALE_S — 13 times
# in a week (side bar went idle, a follow-up was rejected as "a turn is
# already running", a goal continuation raced its still-running predecessor).
# Cleared with the registration in stages/finalize.py; a parked turn's task
# is already done, so a leftover entry never reads as live.
_EXEC_TURN_TASKS: dict[tuple[str, str], asyncio.Task[Any]] = {}

# When each _RUNNING_TURNS entry was (re)armed — stamped by engine._stream_graph,
# the chokepoint every real turn execution passes through (WS/channel/goal/cli
# all re-register there). Feeds turn_gate_busy's staleness self-heal: a turn
# registered long ago with no live task is a leaked entry, not a busy session.
_RUNNING_TURNS_AT: dict[str, float] = {}

# The ctx of the turn registered in `_RUNNING_TURNS` (written at the same
# chokepoint as `_RUNNING_TURNS_AT`, cleared with it). Feeds the `turn_state`
# reconnect probe with the in-flight turn's authoritative stats (start time +
# accumulated usage) so a client attaching mid-turn — force-refresh, or opening
# a subagent's session late — no longer counts the turn from zero (2026-12-19:
# a subagent 37 tool ops deep showed "1m42s · 3 calls"). No stored start
# timestamp: `ctx._mods_t0` survives internal retries while
# `_RUNNING_TURNS_AT` is re-armed, so the wall-clock origin is derived from
# `_mods_t0` at read time (same basis as the finalized `elapsed_s`).
_LIVE_TURN_CTX: dict[str, Any] = {}


def live_turn_meta(session_id: str) -> dict | None:
    """In-flight turn stats snapshot for the ``turn_state`` probe.

    ``None`` when no turn is running for the session or its ctx is unknown
    (entries armed outside the engine — remote/lastwords). Best-effort and
    pure memory: a torn read only means the client keeps its own tally.
    """
    ctx = _LIVE_TURN_CTX.get(session_id)
    if ctx is None or session_id not in _RUNNING_TURNS:
        return None
    elapsed = max(0.0, time.monotonic() - getattr(ctx, "_mods_t0", time.monotonic()))
    u = getattr(ctx, "_turn_usage", None) or {}
    meta: dict = {
        "started_at": time.time() - elapsed,
        "input_tokens": int(u.get("input_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0),
        "calls": int(u.get("calls") or 0),
        "cache_read_tokens": int(u.get("cache_read_tokens") or 0),
        "reasoning_tokens": int(u.get("reasoning_tokens") or 0),
    }
    # Optional keys mirror finalize's turns.jsonl record: absent when unset.
    if u.get("last_input_tokens"):
        meta["context_tokens"] = int(u["last_input_tokens"])
    if u.get("cache_creation_tokens"):
        meta["cache_creation_tokens"] = int(u["cache_creation_tokens"])
    return meta
# A registered turn with no live task and no update for this long is treated as
# stale and healed away. Generous on purpose: the longest legitimate turns are
# hour-scale tool runs (bench/workflow); false healing re-arms on the next turn
# anyway, while a leaked flag blocks /fork & /clear forever (2026-10-31 真机：
# turn 16:41 完成、16:43 /fork 仍报「AI 正在回复」).
RUNNING_TURN_STALE_S = 20 * 60.0

# Which reader healed a stale entry away — appended to the warning so the
# leak can be traced from the log without knowing which poll happened to
# trip first (gate = /fork /clear 命令；badge = Dock 轮询；report =
# /api/running 退出确认；registry = worker 花名册定期检查）。
_STALE_HEAL_VIA = {
    "gate": "/fork /clear unblocked",
    "badge": "badge running recount",
    "report": "running report recount",
    "registry": "worker registry sweep",
}

# ---- Worker registry liveness (worker_bus.registry / worker_bus.liveness) ----
# The worker registry used to project ``working`` from raw membership in
# _RUNNING_TURNS / _MANAGED_TURNS. A leaked registration (the executor task
# exited, the entry stayed) therefore showed a dead worker as working forever,
# while every other reader (badge, /api/running, busy gates) verified liveness
# via running_turn_alive and healed it (2026-12-20). The registry now needs
# an executor that is alive NOW, or a heartbeat fresher than WORKER_STALE_S.
#
# Why its own window instead of RUNNING_TURN_STALE_S: that 20-minute grace
# protects /fork /clear against false healing on hour-scale tool turns with
# no task signal. The registry has had a task signal for every entry point
# since _EXEC_TURN_TASKS (2026-12-12), so "registered, no live task" is a
# dead executor — 90s is a display grace against task-table races, not a
# judgement that the turn might still be streaming.
WORKER_STALE_S = 90.0

# Last heartbeat (wall clock) at which a worker's executor was CONFIRMED
# alive: stamped by notify_turn_started (registration) and by the registry
# sweep (every confirmed-alive pass). Survives nothing — the persisted twin
# for the restart scan is the meta field ``last_hb`` (worker_bus.liveness).
_WORKER_HB: dict[str, float] = {}


def worker_hb_touch(session_id: str, at: float | None = None) -> None:
    _WORKER_HB[session_id] = time.time() if at is None else float(at)


def forget_worker_hb(session_id: str) -> None:
    _WORKER_HB.pop(session_id, None)


def worker_hb_stamp(session_id: str) -> float | None:
    """Newest heartbeat stamp known for the session (sweep stamp or the
    engine's per-segment stamp), or ``None``. Rows surface it as ``last_hb``
    when the persisted meta field has not been written yet."""
    stamps = [_WORKER_HB.get(session_id), _RUNNING_TURNS_AT.get(session_id)]
    stamps = [s for s in stamps if s is not None]
    return max(stamps) if stamps else None


def worker_hb_age(session_id: str, now: float | None = None) -> float | None:
    """Seconds since the newest heartbeat known for the session — the sweep
    stamp or the engine's per-segment stamp — or ``None`` when neither
    exists (never armed in this process)."""
    stamp = worker_hb_stamp(session_id)
    if stamp is None:
        return None
    return max(0.0, (time.time() if now is None else now) - stamp)


def worker_executor_alive(session_id: str) -> bool:
    """Is anything driving this session RIGHT NOW? The same task tables
    running_turn_alive trusts, minus the time grace: a live WS task, a live
    wake/exec task keyed by the registered turn, or a registration the engine
    has not armed yet (preamble — cannot be dated, so kept). Pure memory,
    O(1), never heals."""
    task = _TURN_TASKS.get(session_id)
    if task is not None and not task.done():
        return True
    turn_id = _RUNNING_TURNS.get(session_id)
    if turn_id is not None:
        if session_id not in _RUNNING_TURNS_AT:
            return True  # armed outside the engine / preamble: can't date it
        wake_task = _WAKE_TURN_TASKS.get((session_id, turn_id))
        if wake_task is not None and not wake_task.done():
            return True
        exec_task = _EXEC_TURN_TASKS.get((session_id, turn_id))
        if exec_task is not None and not exec_task.done():
            return True
    return False


def worker_live(session_id: str, now: float | None = None) -> bool:
    """Registry liveness verdict: parked-at-interrupt, a live executor, or a
    heartbeat inside WORKER_STALE_S. False means the registration is a
    leftover — the registry projects ``stale`` instead of ``working``."""
    if session_id in _PENDING_RESUME:
        return True
    if worker_executor_alive(session_id):
        return True
    age = worker_hb_age(session_id, now)
    return age is not None and age <= WORKER_STALE_S


def heal_stale_running_turn(session_id: str, age: float, via: str = "gate") -> None:
    """Drop a leaked ``_RUNNING_TURNS`` entry + warn loudly (shared by every
    liveness reader). Pure in-memory: O(1), no disk IO — safe on the badge
    hot path."""
    import logging

    logging.getLogger("ginno.turn").warning(
        "running_turn_stale_healed session=%s turn=%s age=%.0fs "
        "(no live task — leaked flag, %s)",
        session_id,
        _RUNNING_TURNS.get(session_id),
        age,
        _STALE_HEAL_VIA.get(via, via),
    )
    _RUNNING_TURNS.pop(session_id, None)
    _RUNNING_TURNS_AT.pop(session_id, None)
    _LIVE_TURN_CTX.pop(session_id, None)


def running_turn_alive(
    session_id: str, *, _heal: bool = True, via: str = "gate"
) -> bool:
    """Check turn liveness for busy gates, the badge and /api/running.

    A live desktop task, a pending interrupt, or a live task matching the
    registered turn (wake turn or the executing task of any entry point)
    keeps the session busy. For a registration alone,
    keep an untimestamped preamble or a recent entry. Heal a timestamped
    entry once it passes RUNNING_TURN_STALE_S without any live task.

    O(1) lookups and no disk IO. ``_heal=False`` leaves the registries intact.
    """
    import time as _time

    task = _TURN_TASKS.get(session_id)
    if task is not None and not task.done():
        return True
    if session_id in _PENDING_RESUME:
        return True
    try:
        turn_id = _RUNNING_TURNS[session_id]
    except KeyError:
        return False
    wake_task = _WAKE_TURN_TASKS.get((session_id, turn_id))
    if wake_task is not None and not wake_task.done():
        return True
    # Signal ①b: the task executing this turn (any entry point). Keyed by
    # the registered turn id, so a finished predecessor's leftover entry
    # cannot keep a successor's registration busy.
    exec_task = _EXEC_TURN_TASKS.get((session_id, turn_id))
    if exec_task is not None:
        if not exec_task.done():
            return True
        _EXEC_TURN_TASKS.pop((session_id, turn_id), None)  # finished: prune
    since = _RUNNING_TURNS_AT.get(session_id)
    if since is None:
        return True  # armed but not yet in the engine — can't date it
    age = _time.time() - since
    if age > RUNNING_TURN_STALE_S:
        if _heal:
            heal_stale_running_turn(session_id, age, via)
        return False
    return True


def turn_gate_busy(session_id: str, *, _heal: bool = True) -> bool:
    """Busy judgement for user commands (/fork /clear …) — thin wrapper over
    :func:`running_turn_alive` (same semantics since the 2026-10-31 leak
    self-heal; the core was extracted so the READ paths (badge, /api/running)
    verify liveness too instead of trusting a leaked registration forever
    (2026-11-22 真机：僵死 subagent turn 挂「运行中」4 小时，侧栏永久
    running，读路径无自愈)."""
    return running_turn_alive(session_id, _heal=_heal, via="gate")


def live_running_turns(*, via: str = "report") -> dict[str, str]:
    """Snapshot of the LIVE running turns (``{session_id: turn_id}``) — the
    liveness-verified read entry for badge ``running`` and
    ``/api/running``. Leaked entries (past RUNNING_TURN_STALE_S, no live
    task, not parked) are healed away in place as a side effect, so a zombie
    registration can no longer outlive its turn on any read path.

    O(n) in the registered turn count (个位数), pure memory — no disk IO.
    Iterate over the SNAPSHOT keys (``list(_RUNNING_TURNS)``): healing pops
    from the live dict mid-iteration.
    """
    live: dict[str, str] = {}
    for sid in list(_RUNNING_TURNS):
        if running_turn_alive(sid, via=via):
            live[sid] = _RUNNING_TURNS.get(sid, "")
    return live

# Sessions whose CURRENTLY streaming turn was started by the subagent scheduler
# (_run_managed_turn: child brief / result-injection wake), not by a socket
# invoke — they sit in _RUNNING_TURNS but have NO _TURN_TASKS entry. The invoke
# busy check reads this to reject (instead of silently lock-queueing) a message
# aimed at a running subagent (2026-10-10: 用户在子会话里的消息在 turn lock 上
# 悬了几分钟，turn 一结束突然变成新 turn).
_MANAGED_TURNS: dict[str, str] = {}

# dev-swap 热切换进度快照（api/devswap.py 落库，GET /api/devswap/progress 与
# runtime.devswap_progress 广播的单一来源）。进程级单例 dict。
_DEVSWAP_PROGRESS: dict[str, Any] = {}

# Live RUN-scoped WebSockets (run_id -> [WebSocket]); design B P2. The Studio
# observer (and any headless-run watcher) subscribes by run_id — independent of
# which session the run is presented in, unlike _SESSION_WS. Self-cleans on send
# failure, same as the session registry. Every push that goes to the presenting
# session also goes here (the driver calls both), so a run always has a live
# channel even when present_in_session_id is None (todo-sync / headless).
_RUN_WS: dict[str, list[Any]] = {}


async def _push_run_event(run_id: str | None, event: str, data: dict) -> None:
    """Best-effort push of a WS event to every live run-scoped socket.

    Mirror of :func:`_push_session_event` for the run channel: broadcast to all
    sockets of the run, prune the ones that fail. A run with no subscribers is
    a no-op (the events.jsonl + run JSON remain the source of truth)."""
    if not run_id:
        return
    socks = _RUN_WS.get(run_id) or []
    alive: list[Any] = []
    for w in socks:
        if await _try_send(w, _ev(event, data)):
            alive.append(w)
    _RUN_WS[run_id] = alive

# Sessions paused at a permission/version-propose interrupt awaiting a resume.
# Turn events broadcast to EVERY socket, so two open tabs both show the prompt;
# this flag lets the second permission_response be ignored instead of resuming
# an already-resumed graph.
_PENDING_RESUME: set[str] = set()

# WHICH interrupt kind is parked for the session. The resume payload shape is
# kind-specific (permission/version-propose → {"decision": ...}, ask_user →
# {"kind": "user_answer", ...}), so a stale or duplicated client message must
# not resume with the wrong shape. NOT a replacement for _PENDING_RESUME —
# that set stays the single "a resume is in flight" guard; this only labels it.
_PENDING_KIND: dict[str, str] = {}

# Live turn tasks (session_id -> asyncio.Task for the invoke/resume job). The
# WS receive loop no longer awaits turns inline (it must stay free to accept a
# `stop` message mid-turn), so this registry answers "is a turn running here?"
# for the busy check and the stop handler. Identity-checked done callbacks pop.
_TURN_TASKS: dict[str, Any] = {}

# Cooperative stop signals (session_id -> asyncio.Event). Created by the WS
# loop BEFORE the turn task spawns (so the stop handler never races a task
# that exists but hasn't registered in _RUNNING_TURNS yet), consumed by
# _stream_graph's chunked_stream, popped in the turn's finally. NEVER left
# set for an idle session — a stale set event would kill the next turn.
_TURN_STOP: dict[str, Any] = {}

# Turn-start snapshot of the session's registered image entries —
# ``{file_id: mtime}`` (image-emit-universal design). Two consumers diff
# against it to surface code-generated pictures WITHOUT a bash marker
# (browser screenshots / MCP image writes / any tool that writes then
# registers a picture):
#
# * the stream layer's generic post-tool fallback emits ``image.emit`` for
#   every entry that is new or has a NEWER mtime than the snapshot;
# * ``graph.agent_node`` merges the same diff into the next AIMessage's
#   ``additional_kwargs["ginno_images"]`` durable anchor (the bash-marker
#   lift path), so history replay re-emits the image blocks too.
#
# Lifetime = ONE turn (set at turn start with setdefault semantics — a parked
# turn's resume segment reuses the original snapshot; cleared at the terminal
# release in stages/finalize._release_turn_registration). The stream layer
# works on its own COPY (ctx.baseline_image_mtimes) so flattening an id after
# an emit never hides the picture from the agent-node lift.
_TURN_IMAGE_BASELINE: dict[str, dict[str, float]] = {}

# Active compaction phases, including the history write, for turn.state probes.
# Compaction owns registration and removes its entry when it settles.
_COMPACTING: dict[str, dict[str, str | float]] = {}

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
    return _STEER_STASH.pop(session_id, None) or []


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


# Fire-and-forget background tasks (MCP lazy retry etc.). asyncio keeps only
# WEAK references to tasks, so an unreferenced create_task() can be garbage
# collected mid-flight; hold strong refs until done.
_BG_TASKS: set[Any] = set()

# Subagent parent -> children reverse index (subagent-design.md §4/§5.8). An
# in-memory mirror of the ``parent_session_id`` links on the session metas
# (the disk index stays the source of truth — it is what survives restarts);
# maintained by the session create/delete paths for O(1) child lookups.
_SESSION_CHILDREN: dict[str, list[str]] = {}


def subagent_link_child(parent_id: str, child_id: str) -> None:
    if parent_id and child_id:
        lst = _SESSION_CHILDREN.setdefault(parent_id, [])
        if child_id not in lst:
            lst.append(child_id)


def subagent_unlink_child(parent_id: str | None, child_id: str) -> None:
    if parent_id and child_id:
        lst = [c for c in _SESSION_CHILDREN.get(parent_id, []) if c != child_id]
        if lst:
            _SESSION_CHILDREN[parent_id] = lst
        else:
            _SESSION_CHILDREN.pop(parent_id, None)


def subagent_unlink_any(child_id: str) -> None:
    """Remove a child id from every parent list (the parent id may be unknown
    at delete time — the meta row is already gone)."""
    for pid in list(_SESSION_CHILDREN):
        lst = [c for c in _SESSION_CHILDREN[pid] if c != child_id]
        if lst:
            _SESSION_CHILDREN[pid] = lst
        else:
            _SESSION_CHILDREN.pop(pid, None)


def subagent_children(parent_id: str) -> list[str]:
    return list(_SESSION_CHILDREN.get(parent_id, []))

# Main event loop, recorded in server.lifespan so sync (threadpool) handlers can
# still schedule coroutines (WS broadcasts) onto it.
_MAIN_LOOP: asyncio.AbstractEventLoop | None = None


def set_main_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _MAIN_LOOP
    _MAIN_LOOP = loop


def clear_inherited_llm_context() -> None:
    """Drop the caller's LangChain run config from the current context.

    ``asyncio.create_task`` copies the calling context's contextvars, so a
    background task spawned INSIDE a running turn (a subagent's turn started by
    the ``spawn_subagent`` tool, a wake turn) inherits that turn's
    ``var_child_runnable_config``. The parent's ``astream(stream_mode="messages")``
    then surfaces the CHILD's LLM tokens as the parent's own stream — the child's
    thinking and tool calls rendered inside the parent conversation's bubble
    (2026-10-01 串线事故，父会话日志里同一思考片段同时挂在父子两个 session 上）。

    Every background task must start from a clean run context; the task's own
    ``astream`` installs its own callbacks."""
    try:
        from langchain_core.runnables.config import var_child_runnable_config

        var_child_runnable_config.set(None)
    except Exception:  # never let context hygiene break scheduling
        pass


def spawn_bg(coro: Any) -> Any:
    """Schedule a coroutine, keeping a strong reference until completion.

    Works both from the event loop (create_task) and from threadpool workers
    (run_coroutine_threadsafe onto the recorded main loop) — sync REST handlers
    call this via _broadcast and must not raise "no running event loop".

    The task runs with a CLEARED LLM run context (see
    :func:`clear_inherited_llm_context`): background work must never be streamed
    into the turn that happened to spawn it."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    main_loop = _MAIN_LOOP
    if loop is None and (main_loop is None or main_loop.is_closed()):
        coro.close()
        return None

    # Let the task own the original coroutine, including cancellation before
    # its first step. A wrapper would leave an unstarted inner coroutine open.
    context = copy_context()
    context.run(clear_inherited_llm_context)
    if loop is not None:
        task = loop.create_task(coro, context=context)
    else:
        try:
            task = context.run(asyncio.run_coroutine_threadsafe, coro, main_loop)
        except RuntimeError:
            if not main_loop.is_closed():
                raise
            coro.close()
            return None
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


# One frame may sit in a stuck/suspended client's buffer; never let it stall
# delivery to the session's OTHER sockets (or the turn loop itself). A client
# that can't keep up is pruned here and recovers via its reconnect path.
_WS_SEND_TIMEOUT_S = 5.0

# One asyncio lock per session serializing turn starts (goal continuation
# driver vs. user turns); one driver task per session with an active goal.
_TURN_LOCKS: dict[str, asyncio.Lock] = {}
_GOAL_DRIVERS: dict[str, asyncio.Task] = {}


def _ev(event: str, data: dict, turn_id: str | None = None) -> str:
    if turn_id:
        data = {"turn_id": turn_id, **data}
    return json.dumps({"event": event, **data}, ensure_ascii=False, default=str)


async def _try_send(w: Any, data: str) -> bool:
    try:
        await asyncio.wait_for(w.send_text(data), timeout=_WS_SEND_TIMEOUT_S)
        return True
    except Exception:
        return False


# Lightweight global activity subscribers (/api/ws/activity). Hints only —
# never message bodies — so dormant sessions can be woken selectively.
_ACTIVITY_WS: set[Any] = set()
_ACTIVITY_HINT_EVENTS = {
    "message.end", "turn.stopped", "error", "user.question", "permission.request",
    "version.propose", "subagent.status", "linked.done", "worker.waiting",
    "worker.progress", "worker.resumed", "worker.pending_questions",
    "task.updated", "task.finished", "task.event",
}


async def push_activity_hint(
    session_id: str | None, event: str, data: dict | None = None,
    turn_id: str | None = None,
) -> None:
    """Broadcast a tiny activity hint to every global activity subscriber."""
    if not session_id or not _ACTIVITY_WS:
        return
    payload: dict[str, Any] = {"frame_session": session_id, "activity_event": event}
    if data:
        for key in ("status", "kind", "origin"):
            if key in data:
                payload[key] = data[key]
    payload["hint_id"] = f"{time.time_ns()}"
    frame = _ev("session.activity.hint", payload, turn_id)
    alive: list[Any] = []
    for sock in list(_ACTIVITY_WS):
        if await _try_send(sock, frame):
            alive.append(sock)
        else:
            _ACTIVITY_WS.discard(sock)
    _ = alive


async def _push_session_event(
    session_id: str | None, event: str, data: dict, turn_id: str | None = None
) -> None:
    """Best-effort push of a WS event to every live socket of ``session_id``.

    Broadcast (not single-socket) by design: headless turns (goal
    continuation) have no invoking socket, and user turns must survive
    reconnects mid-stream."""
    if not session_id:
        return
    # Vibe Island notch 状态收口之一(另一处是 engine 的 emit()):连接器
    # 开关关闭时 no-op,映射在 vibe_island.on_turn_event,绝不抛。
    _vibe_island.on_turn_event(session_id, event, data)
    # ask_relay 镜像（2026-11-21 企微异步人审）：user.question 事件 → 非
    # wecom turn 补推企微卡片；与 vibe_island 同型，绝不抛。
    try:
        from .channels.ask_relay import on_turn_event as _ask_relay_on_event

        _ask_relay_on_event(session_id, event, data)
    except Exception:  # noqa: BLE001
        pass
    socks = _SESSION_WS.get(session_id) or []
    alive: list[Any] = []
    for w in socks:
        # frame_session rides every session-scoped frame so the client can
        # assert frame ownership (a cross-session frame must never render in
        # another conversation — 2026-10-01 rendering-leak report). A SEPARATE
        # key on purpose: subagent.* payloads use "session_id" for the CHILD
        # the event is about, and broadcasting to ancestors is by design.
        if await _try_send(
            w, _ev(event, {"frame_session": session_id, **data}, turn_id)
        ):
            alive.append(w)
    _SESSION_WS[session_id] = alive
    if event in _ACTIVITY_HINT_EVENTS or event.startswith("task."):
        await push_activity_hint(session_id, event, data, turn_id)


async def _push_global_event(event: str, data: dict) -> None:
    """Push an event to every live socket of EVERY session.

    For global state changes (skills live in ~/.ginno/skills, shared by all
    sessions) — e.g. ``skills.changed`` so each open chat's slash menu and
    the WorldState-aware UI reload without a manual refresh.
    """
    for sid in list(_SESSION_WS.keys()):
        await _push_session_event(sid, event, data)


def make_session_model_getter(session_id: str, initial: Any) -> Any:
    """模型热切解析器（model-assignment-design.md §3.2）：graph 的 agent 节点
    在每次 LLM 调用前调用它取当前模型对象。PATCH 原地更新
    ``_SESSIONS[sid]["model"]`` 后，运行中的 turn 下一个 superstep 自然换
    模型。条目缺失（清表重建窗口等时序空档）时回落最近一次成功解析的
    实例，绝不返回 None。"""
    memo: list[Any] = [initial]

    def _resolve() -> Any:
        entry = _SESSIONS.get(session_id)
        if entry is not None and entry.get("model") is not None:
            memo[0] = entry["model"]
        return memo[0]

    return _resolve


def _turn_lock(session_id: str) -> asyncio.Lock:
    lk = _TURN_LOCKS.get(session_id)
    if lk is None:
        lk = asyncio.Lock()
        _TURN_LOCKS[session_id] = lk
    return lk


def notify_turn_settled(session_id: str) -> None:
    """Invalidate the shell's activity snapshot after the turn releases its lock."""
    # Automatic session sync hooks in BEFORE the "anybody watching?" check
    # below: a turn run headless (CLI, or for another device) has no socket,
    # and it is exactly the turn whose result another device is waiting for.
    # No-op for a session nobody asked to keep in sync; never raises.
    try:
        from .session_sync import auto

        auto.on_turn_settled(session_id)
    except Exception:  # noqa: BLE001
        _log.exception("auto_sync_schedule_failed session=%s", session_id)
    # Dormant sessions have no session socket: always emit the lightweight
    # global hint so the client can wake and reconcile them.
    spawn_bg(push_activity_hint(session_id, "session.settled", {}))
    if not _SESSION_WS.get(session_id):
        return

    async def publish() -> None:
        # Headless turns may still hold the lock after engine cleanup.
        # If a successor wins it first, clients still read the current state.
        lock = _TURN_LOCKS.get(session_id)
        if lock is not None and lock.locked():
            async with lock:
                pass
        await _push_session_event(session_id, "session.activity.changed", {})

    task = _TURN_TASKS.get(session_id)
    if task is not None and task is asyncio.current_task():
        # Let the job finish its outer cleanup and release its invoke slot.
        task.add_done_callback(lambda _: spawn_bg(publish()))
    else:
        spawn_bg(publish())


# ---- 投递 ack 通道（teams/deliver 方案②，2026-11-18 待决策项 b）-----------
# deliver 投递后注册 future 等待「turn 已登记」的推式通知，替代 50ms 盲轮询
# （前置慢的 turn 会被 5s 轮询窗口误报 stalled）。runner 登记
# ``_RUNNING_TURNS`` 后调 ``notify_turn_started``——无等待者时 no-op，
# 对 subagent/wake-parent 路径零行为变化。放在 server_shared 是为破
# deliver → runner 的 import 环（双方都只依赖本模块）。
_TURN_START_ACKS: dict[str, asyncio.Future] = {}


def notify_turn_started(session_id: str) -> None:
    """managed turn 登记进 _RUNNING_TURNS 后的推式 ack。

    set（不 await）注册中的 future；投递方若已超时离开则无人接住，
    future 由 GC 回收——一次性语义，不重放。

    同时打 worker 心跳（2026-12-20 注册表状态回收）：登记即「执行器已
    确认存活」的时刻——前导窗口（引擎尚未 arm ``_RUNNING_TURNS_AT``）
    之后的活性判定凭它计时。
    """
    worker_hb_touch(session_id)
    spawn_bg(push_activity_hint(session_id, "turn.started", {}))
    fut = _TURN_START_ACKS.pop(session_id, None)
    if fut is not None and not fut.done():
        fut.set_result(time.time())
