"""TaskRegistry：后台任务进程管理（background-tasks-design.md §2 D1/D4）。

每个任务 = Popen + 一个 reader 线程（spool 落盘 + watch 行匹配）+ reaper
轮询（退出/超时/detached 认领/watch 事件投递）。进程语义：

- 热更新：有会话归属的本地 shell 用 FIFO 交接，保留原进程和日志（tasks/swap.py）。
- 普通退出：清理 shell 进程组，重启对账标 interrupted（D4）。
- detached（P2）：start_new_session 独立进程组 + wrapper 把退出码落盘到
  exit_code 文件；sidecar 死后进程继续跑，重启按 exit 文件/pid 存活认领。

注入（完成/healthy/watch）由 inject 模块在 reaper 的 asyncio 上下文里触发
——registry 只管进程与状态机，消息怎么进 session 是 inject 的事。
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import select
import signal
import subprocess
import threading
import time
import uuid
from typing import Any

from ..held_resources import Lease
from . import origin as task_origin
from . import store, swap

_log = logging.getLogger("ginno.tasks")

# watch 事件节流（P2 pattern watch）：同任务两次注入最小间隔 + 总量上限，
# 超限自动静音（一次终局通知）——防 firehose（Monitor 同款教训）。
WATCH_MIN_INTERVAL_S = 15.0
WATCH_MAX_EVENTS = 50
STOP_GRACE_S = 2.0

# 反孤儿化看守 wrapper（非 detached 专用，2026-11-04）：sidecar 被 SIGKILL
# 时没有 stop_all 的机会，不读 stdin 的命令连 EOF 自愈都没有——wrapper 在
# 命令 shell 里起一个后台 subshell 轮询 GINNO_SIDECAR_PID（_popen 注入的
# 本进程 pid），sidecar 消失即 killpg 自杀整组。要点：
# - $$ 在 subshell 里仍是本 shell 的 pid（POSIX），start_new_session 下它
#   就是进程组长 → kill -"$_ginno_pgid" = 整棵命令树（含孙进程）。
# - subshell 先 exec 重定向到 /dev/null：不持有 stdout 管道（reader 线程
#   等 EOF，看守活多久管道就开多久）。
# - 主命令结束 shell 退出后 $$ 失活——看守随之撤岗，不残留常驻轮询。
# - env 缺失静默退出绝不误杀；GINNO_BG_WATCH_INTERVAL_S 供测试调快。
_WATCHDOG_PREFIX = (
    "_ginno_pgid=$$\n"
    "( exec >/dev/null 2>&1\n"
    '  [ -n "${GINNO_SIDECAR_PID:-}" ] || exit 0\n'
    '  while kill -0 "$GINNO_SIDECAR_PID" 2>/dev/null; do\n'
    '    kill -0 "$$" 2>/dev/null || exit 0\n'
    '    sleep "${GINNO_BG_WATCH_INTERVAL_S:-2}"\n'
    "  done\n"
    '  kill -TERM -"$_ginno_pgid" 2>/dev/null\n'
    "  sleep 1\n"
    '  kill -KILL -"$_ginno_pgid" 2>/dev/null ) &\n'
)


def _sidecar_pid_env() -> dict[str, str]:
    """看守 wrapper 的注入 env（GINNO_SIDECAR_PID=本进程 pid）。独立成函数
    纯粹为了单测 monkeypatch——测试指向短命进程验证孤儿回收。"""
    return {"GINNO_SIDECAR_PID": str(os.getpid())}


def _fmt_dur(secs: float) -> str:
    s = max(0, int(secs))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


def _user_shell() -> str:
    # 与 tools/builtin.bash 同口径：GUI sidecar 没有 login env，优先用户
    # shell 的 -lc，让 zshrc 的 PATH/exports 可见。
    return os.environ.get("SHELL") or "/bin/sh"


class _WatchState:
    """一个 watch 条目的运行时状态（持久化只存定义，不存计数）。"""

    __slots__ = ("pattern", "label", "every", "fired", "count")

    def __init__(self, pattern: str, label: str, every: bool) -> None:
        self.pattern = pattern
        self.label = label
        self.every = every
        self.fired = False
        self.count = 0

    def to_record(self) -> dict:
        return {"pattern": self.pattern, "label": self.label, "every": self.every}


class Task:
    """运行时任务对象：持久化 record + 进程/线程把手 + watch 状态。"""

    def __init__(self, record: dict) -> None:
        self.record = record
        self.lease: Lease | None = None
        self.proc: subprocess.Popen | None = None
        self.reader: threading.Thread | None = None
        self.transfer = threading.Event()
        self.watches: list[_WatchState] = []
        if record.get("healthy_pattern"):
            self.watches.append(_WatchState(record["healthy_pattern"], "healthy", False))
        for w in record.get("watches") or []:
            if isinstance(w, dict) and w.get("pattern"):
                self.watches.append(
                    _WatchState(str(w["pattern"]), str(w.get("label") or ""), bool(w.get("every")))
                )
        # reader → reaper 的匹配行队列（线程安全；注入只在 asyncio 侧发生）
        self.watch_q: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self.last_watch_at = 0.0
        self.watch_events = 0
        self.watch_muted = record.get("watch_muted") or False
        self.pending_stop = False
        # detached 认领：非子进程，只能轮询 exit 文件 + pid 存活
        self.adopted = False
        self.stopping = False
        # remove() 置位：reader 见此旗即停，避免给已删目录重建 spool
        self.removed = False


class TaskRegistry:
    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._shell_handoffs: dict[str, tuple[threading.Event, asyncio.Task]] = {}
        self._lock = threading.Lock()
        self._external_stops: dict[str, asyncio.Event] = {}
        self._external: dict[str, Any] = {}  # asyncio tasks owned by the registry
        self._reaper: Any = None  # asyncio.Task
        self._running_loop: Any = None
        self.started = False

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #

    def start(self) -> None:
        """lifespan 启动：载入索引 + detached 认领 + 起 reaper。"""
        records = store.read_index()
        changed = store.startup_migrate(records)
        streams = {}
        for tid, _ in changed:
            rec = records[tid]
            handoff = rec.pop("swap_pending", False)
            if not rec.get("swap_token") or not (handoff or rec.get("detached")):
                continue
            rec["adoptable"] = False
            try:
                stream = swap.attach(rec)
                if stream is not None:
                    streams[tid] = stream
                    rec.update(status=store.STATUS_RUNNING, ended_at=None, interrupted_note="")
            except OSError:
                _log.exception("task_reattach_failed task=%s", tid)
            if tid not in streams:
                # A very short command can finish before its owner changes.
                try:
                    rec.update(status=store.STATUS_FINISHED, exit_code=int(store.exit_code_path(tid).read_text()))
                except (ValueError, OSError):
                    rec["interrupted_note"] = "task handoff unavailable"
            store.write_meta(tid, rec)
        self._adopt_detached(records)
        if changed:
            try:
                from ..lastwords import REASON_RUNNING, record_background_tasks

                record_background_tasks({tid: records[tid] for tid, _ in changed}, REASON_RUNNING)
            except Exception:
                _log.exception("tasks_lastwords_failed")
        with self._lock:
            self._tasks.clear()
            for tid, rec in records.items():
                if rec.get("status") == store.STATUS_RUNNING:
                    t = Task(rec)
                    t.adopted = bool(rec.get("detached")) or tid in streams
                    if tid in streams:
                        for watch, fired in zip(t.watches, rec.get("watch_fired", [])):
                            watch.fired = fired
                        t.watch_events = rec.get("watch_events", 0)
                        t.last_watch_at = rec.get("last_watch_at", 0.0)
                        self._start_reader(t, streams[tid])
                    self._tasks[tid] = t
                    if t.adopted:
                        self._track_shell(t)
        self._running_loop = asyncio.get_running_loop()
        self._reaper = asyncio.get_running_loop().create_task(self._reap_loop())
        self.started = True
        from ..mcp.background import resume_remote_tasks

        resume_remote_tasks(self, records.values())
        _log.info("tasks_registry_started live=%d", len(self._tasks))

    def _adopt_detached(self, records: dict[str, dict]) -> None:
        """P2 认领：adoptable（detached 且重启前 running）按事实翻状态。"""
        now = time.time()
        for tid, rec in list(records.items()):
            if not rec.get("adoptable"):
                continue
            exit_code: int | None = None
            try:
                raw = store.exit_code_path(tid).read_text().strip()
                exit_code = int(raw)
            except (OSError, ValueError):
                pass
            pid = rec.get("pid")
            alive = False
            if pid:
                try:
                    os.kill(int(pid), 0)
                    alive = True
                except (ProcessLookupError, PermissionError, ValueError, TypeError):
                    alive = False
            if exit_code is not None:
                rec["status"] = store.STATUS_FINISHED
                rec["exit_code"] = exit_code
                rec["ended_at"] = rec.get("ended_at") or now
                rec["dur"] = _fmt_dur((rec["ended_at"] or now) - (rec.get("started_at") or now))
                rec["adoptable"] = False
            elif alive:
                # 进程还在跑：翻回 running，reaper 轮询 exit 文件收尾。
                rec["status"] = store.STATUS_RUNNING
                rec["interrupted_note"] = ""
                _log.info("task_adopted task=%s pid=%s", tid, pid)
            else:
                # 进程没了且没留退出码（被 SIGKILL / 机器重启）：保持
                # interrupted，但注明不是本次 app quit 杀的。
                rec["adoptable"] = False
                rec["interrupted_note"] = "process gone (no exit code recorded)"
            store.write_meta(tid, rec)
        store.write_index(records)

    def _handoff(self, tasks: list[Task]) -> list[Task]:
        """Stop old readers before publishing the handoff to a new runtime."""
        leaving = []
        for task in tasks:
            rec = task.record
            if not rec.get("swap_token") or rec["status"] != store.STATUS_RUNNING or task.pending_stop:
                continue
            try:
                swap.set_owner(store.task_dir(rec["id"]), "swap")
                task.transfer.set()
                leaving.append(task)
            except OSError:
                _log.exception("task_handoff_failed task=%s", rec["id"])
        if not leaving:
            return tasks
        with self._lock:
            records = store.read_index()
            for task in leaving:
                if task.reader:
                    task.reader.join(timeout=0.5)
                    if task.reader.is_alive():
                        continue
                rec = task.record
                rec.update(swap_pending=True, watch_fired=[w.fired for w in task.watches],
                           watch_events=task.watch_events, last_watch_at=task.last_watch_at)
                records[rec["id"]] = rec
            store.write_index(records)
        return [t for t in tasks if not t.record.get("swap_pending")]

    async def stop_all(self) -> None:
        """热切换交接本地 shell，其余任务和常规退出仍走进程组清理。"""
        with self._lock:
            tasks = list(self._tasks.values())
        if self._reaper:
            self._reaper.cancel()
            self._reaper = None
        if swap.requested():
            try:
                tasks = self._handoff(tasks)
            except OSError:
                _log.exception("tasks_handoff_failed")
        workers = list(self._external.values())
        handoffs = list(self._shell_handoffs.values())
        for worker in workers:
            worker.cancel()
        for stop, _ in handoffs:
            stop.set()
        for t in tasks:
            if t.record["status"] != store.STATUS_RUNNING or t.record.get("source") in {"mcp", "shell_handoff"}:
                continue
            self._signal(t, signal.SIGTERM)
        await asyncio.gather(*workers, *(worker for _, worker in handoffs), return_exceptions=True)
        deadline = time.time() + STOP_GRACE_S
        for t in tasks:
            remaining = max(0.0, deadline - time.time())
            if t.adopted and t.record.get("swap_token") and t.reader and t.record["status"] == store.STATUS_RUNNING:
                t.reader.join(timeout=remaining)
                if t.reader.is_alive():
                    self._signal(t, signal.SIGKILL)
            if t.proc is not None:
                try:
                    t.proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    self._signal(t, signal.SIGKILL)
        self.started = False
        _log.info("tasks_registry_stopped")

    # ------------------------------------------------------------------ #
    # spawn / query
    # ------------------------------------------------------------------ #

    def register_external(self, record: dict) -> dict:
        """Persist a task whose lifetime is owned by an adapter, not a PID."""
        now = time.time()
        entry = {
            **record, "id": f"t_{uuid.uuid4().hex[:8]}", "source": "mcp",
            "status": store.STATUS_RUNNING, "started_at": now, "notify": True,
            "exit_code": None, "command": "", "detached": False, "pid": None,
            "created_at": now, "cwd": "", "mode": "run", "timeout_s": None, "ended_at": None,
        }
        task_origin.stamp(entry)
        with self._lock:
            records = store.read_index()
            records[entry["id"]] = entry
            store.write_index(records)
            self._tasks[entry["id"]] = Task(entry)
        return dict(entry)

    def own_external(self, task_id: str, worker: asyncio.Task) -> None:
        self._external[task_id] = worker

        def release(finished):
            self._external.pop(task_id, None)
            self._external_stops.pop(task_id, None)
            if not finished.cancelled() and (error := finished.exception()) is not None:
                _log.error("external_task_failed task=%s", task_id, exc_info=error)

        worker.add_done_callback(release)

    def external_stop_event(self, task_id: str) -> asyncio.Event:
        return self._external_stops.setdefault(task_id, asyncio.Event())

    def update_external(self, task_id: str, **fields: Any) -> None:
        task = self._get(task_id)
        with self._lock:
            records = store.read_index()
            updated = {**task.record, **fields}
            records[task_id] = updated
            store.write_index(records)
            task.record = updated

    def finish_external(self, task_id: str, status: str, result: str, *, failed: bool = False) -> None:
        task = self._get(task_id)
        if task.removed or task.record["status"] != store.STATUS_RUNNING:
            return
        if result:
            store.append_log(task_id, result + "\n")
        now = time.time()
        self.update_external(task_id, status=status, result_summary=result[:12000],
                             exit_code=1 if failed else 0 if status == store.STATUS_FINISHED else None,
                             ended_at=now, dur=_fmt_dur(now - task.record["started_at"]))
        self._emit_event(task, status)

    def external_stop_requested(self, task_id: str) -> bool:
        return bool(self._get(task_id).record.get("cancel_requested"))

    def _track_shell(self, task: Task) -> None:
        record = task.record
        owner = record.get("origin_session")
        if not owner:
            return
        tid = record["id"]

        async def stop_owned() -> None:
            if self._get(tid) is not task or record.get("origin_session") != owner:
                raise RuntimeError("task replaced")
            if record["status"] != store.STATUS_RUNNING:
                return
            if record.get("source") == "shell_handoff":
                self._shell_handoffs[tid][0].set()
            elif (task.proc is not None and task.proc.poll() is None) or (task.adopted and record.get("swap_token")):
                task.pending_stop = "user"
                self._signal_stop(task)
            # A signal/event is a request. Only the collector or reaper confirms exit.
            try:
                async with asyncio.timeout(STOP_GRACE_S + 3):
                    while record["status"] == store.STATUS_RUNNING:
                        await asyncio.sleep(0.05)
            except TimeoutError:
                task.stopping = False
                raise

        task.lease = Lease(owner, "shell", tid, stop_owned)
        if task.adopted and not record.get("swap_token"):
            task.lease.fail("重启后只剩进程号，无法核实所有权。请在任务面板核对进程。", retry=False)

    def adopt_shell(self, record: dict, stop: threading.Event, worker: asyncio.Task) -> dict:
        """The original collector retains the pipes, deadline and process ownership."""
        record = task_origin.stamp(dict(record))
        task = Task(record)
        with self._lock:
            if sum(t.record.get("status") == store.STATUS_RUNNING for t in self._tasks.values()) >= store.config()["max_concurrent"]:
                raise ValueError("Background task limit reached")
            records = store.read_index()
            records[record["id"]] = record
            store.write_index(records)
            self._tasks[record["id"]] = task
        self._shell_handoffs[record["id"]] = (stop, worker)
        self._track_shell(task)
        return dict(record)

    def finish_shell_handoff(self, task_id: str, status: str, exit_code: int | None) -> None:
        try:
            self._finalize(self._get(task_id), status, exit_code)
        finally:
            self._shell_handoffs.pop(task_id, None)

    def spawn(
        self,
        *,
        command: str,
        title: str,
        cwd: str | None,
        origin_session: str | None,
        origin_turn: str | None,
        notify: bool = True,
        timeout_s: int | None = None,
        mode: str = "run",
        healthy: str = "",
        watch: list[dict] | None = None,
        detached: bool = False,
    ) -> dict:
        """起一个后台任务，立即返回 record（失败抛 RuntimeError/ValueError）。"""
        if mode == "server" and not healthy:
            raise ValueError('mode="server" requires healthy= (the ready line to match)')
        cfg = store.config()
        timeout_s = cfg["default_timeout_s"] if timeout_s is None else int(timeout_s)
        with self._lock:
            live = sum(1 for t in self._tasks.values() if t.record.get("status") == store.STATUS_RUNNING)
            if live >= int(cfg["max_concurrent"]):
                raise RuntimeError(
                    f"max_concurrent={cfg['max_concurrent']} reached; stop or wait for a running task first"
                )
            task_id = "t_" + uuid.uuid4().hex[:8]
            now = time.time()
            record = {
                "id": task_id,
                "command": command,
                "title": title,
                "cwd": cwd or "",
                "status": store.STATUS_RUNNING,
                "exit_code": None,
                "pid": None,
                "origin_session": origin_session,
                "origin_turn": origin_turn,
                "notify": bool(notify),
                "mode": mode,
                "healthy_pattern": healthy or "",
                "watches": [
                    {"pattern": w.get("pattern"), "label": w.get("label") or "", "every": bool(w.get("every"))}
                    for w in (watch or [])
                    if isinstance(w, dict) and w.get("pattern")
                ],
                "timeout_s": timeout_s,
                "detached": bool(detached),
                "created_at": now,
                "started_at": now,
                "ended_at": None,
                "log_bytes": 0,
                "truncated": False,
                "watch_muted": False,
            }
            # 发起身份在创建点从可信的 origin_session 固化（P13 §8.2）。
            task_origin.stamp(record)
            task = Task(record)
            # detached wrapper 会在进程退出时写 exit_code 文件——目录必须
            # 先于 Popen 存在（无输出的短命令退出时 append_log 还没跑过）。
            store.task_dir(task_id).mkdir(parents=True, exist_ok=True)
            try:
                self._popen(task)
            except OSError as e:
                record["status"] = store.STATUS_FAILED_TO_START
                record["ended_at"] = time.time()
                record["exit_note"] = f"cannot execute: {type(e).__name__}: {e}"
                store.write_meta(task_id, record)
                records = store.read_index()
                records[task_id] = record
                store.write_index(records)
                raise RuntimeError(record["exit_note"]) from e
            record["pid"] = task.proc.pid if task.proc else None
            self._tasks[task_id] = task
            self._track_shell(task)
            records = store.read_index()
            records[task_id] = record
            store.write_index(records)
            store.write_meta(task_id, record)
        self._start_reader(task, task.proc.stdout)
        _log.info(
            "task_spawned task=%s pid=%s detached=%s session=%s cmd=%r",
            task_id, record["pid"], detached, origin_session, command[:120],
        )
        return dict(record)

    def _popen(self, task: Task) -> None:
        from ..tools.sandbox import SandboxUnavailable, sandbox_root, wrap_argv

        rec = task.record
        shell = _user_shell()
        cmd_text = rec["command"]
        transferable = os.name == "posix" and bool(rec.get("origin_session")) and not sandbox_root()
        if rec.get("detached") and not transferable:
            # P2：wrapper 落盘退出码（sidecar 死后进程继续，退出码不丢）。
            # 必须用 subshell 而非 brace group——用户命令里的 ``exit`` 在
            # brace group 里会退出整个 shell、跳过 printf（首轮单测踩中）；
            # subshell 里只退子壳，$? 仍透传。$$ 不变（POSIX），BASHPID 会
            # 变——极少数依赖 BASHPID 的脚本不适用 detached，可接受。
            cmd_text = (
                f"(\n{rec['command']}\n)\n"
                f'__rc=$?\nprintf %s "$__rc" > {store.exit_code_path(rec["id"])}\nexit "$__rc"'
            )
        kwargs: dict[str, Any] = dict(
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=False,
            cwd=rec.get("cwd") or None,
            start_new_session=True,
        )
        if not rec.get("detached") and not transferable:
            # 反孤儿化（2026-11-04）：非 detached 也独立进程组——stop/stop_all
            # 可安全 killpg 整棵命令树（此前只 SIGTERM 顶层 shell，`a && b`
            # 的孙进程漏杀）；看守 wrapper 兜底 sidecar 被 SIGKILL 的场景。
            # detached 不加 wrapper——活过 sidecar 是它的设计行为（退出码落盘）。
            cmd_text = _WATCHDOG_PREFIX + cmd_text
            kwargs["env"] = {**os.environ, **_sidecar_pid_env()}
        # 入站 A2A 沙箱：bg_run 与 bash 一样跑任意 shell，但 guard 把它归为
        # agent_op（非 shell），此前完全绕过沙箱 → 第三个逃逸口。
        # 在进程派生层统一包 bwrap，覆盖 bg_run 及其 detached/watchdog 变体。
        # 非入站上下文原样返回，桌面端零影响；要求沙箱但不可用 → fail-closed。
        try:
            argv = wrap_argv([shell, "-lc", cmd_text], kwargs.get("cwd"))
        except SandboxUnavailable as exc:
            raise RuntimeError(f"sandbox required but unavailable: {exc}") from exc
        if transferable:
            task.proc = swap.spawn(rec, argv, **kwargs)
        else:
            task.proc = subprocess.Popen(argv, **kwargs)

    # ------------------------------------------------------------------ #
    # reader thread
    # ------------------------------------------------------------------ #

    def _start_reader(self, task: Task, stream) -> None:
        task.reader = threading.Thread(
            target=self._read_pipe, args=(task, stream), name=f"task-{task.record['id']}", daemon=True
        )
        task.reader.start()

    def _read_pipe(self, task: Task, stream) -> None:
        """排空管道 → spool 追加 + watch 行匹配。进程退出后由 reaper 收尾。

        必须用 os.read 而非 BufferedReader.read(n)：后者攒满 n 字节或 EOF
        才返回，healthy/watch 的匹配行会被压到进程退出才可见（首轮单测
        实测踩中）。os.read 有多少返回多少，行匹配即时。"""
        rec = task.record
        buf = b""
        try:
            fd = stream.fileno()
            poller = None
            if rec.get("swap_token"):
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                if task.adopted and task.watches:
                    # Continue matching an incomplete line already written to the spool.
                    try:
                        with store.log_path(rec["id"]).open("rb") as log:
                            log.seek(max(0, os.fstat(log.fileno()).st_size - 65536))
                            buf = log.read().rsplit(b"\n", 1)[-1]
                    except FileNotFoundError:
                        pass
            while not task.transfer.is_set():
                try:
                    if poller is not None and not poller.poll(100):
                        continue
                    chunk = os.read(fd, 16384)
                except OSError:
                    break
                if not chunk or task.removed:
                    break
                store.append_log(rec["id"], chunk)
                rec["log_bytes"] = rec.get("log_bytes", 0) + len(chunk)
                if store.shrink_log_if_needed(rec["id"], rec):
                    pass  # 截断标记在 rec 上，终态时随 meta 落盘
                if task.watches:
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        text = line.decode("utf-8", "replace")
                        for w in task.watches:
                            if w.pattern in text and (w.every or not w.fired):
                                w.fired = True
                                w.count += 1
                                task.watch_q.put((w.label or w.pattern, text))
                                break
        except Exception:  # noqa: BLE001 — reader 死不能拖垮进程，reaper 兜底
            _log.exception("task_reader_failed task=%s", rec["id"])
        finally:
            stream.close()

    # ------------------------------------------------------------------ #
    # reaper
    # ------------------------------------------------------------------ #

    async def _reap_loop(self) -> None:
        import asyncio

        try:
            while True:
                await asyncio.sleep(0.5)
                try:
                    self._reap_once()
                except Exception:  # noqa: BLE001
                    _log.exception("tasks_reap_iteration_failed")
        except asyncio.CancelledError:
            raise

    def _reap_once(self) -> None:
        now = time.time()
        with self._lock:
            tasks = list(self._tasks.values())
        for t in tasks:
            rec = t.record
            if rec.get("source") in {"mcp", "shell_handoff"}:
                continue
            if rec.get("status") != store.STATUS_RUNNING:
                self._drain_watch_events(t, inject=False)
                continue
            # 超时（bg_run 显式 timeout=null → timeout_s None → 永不超时）。
            # 只发一次信号，随后照常走 _poll_exit——否则每轮 continue 会让
            # 已杀进程永远轮不到终结（首轮测试实测踩中）。
            timeout_s = rec.get("timeout_s")
            if (
                timeout_s is not None
                and not t.pending_stop
                and now - (rec.get("started_at") or now) > float(timeout_s)
            ):
                t.pending_stop = "timeout"
                self._signal_stop(t)
            exited, exit_code = self._poll_exit(t)
            if exited:
                status = (
                    store.STATUS_STOPPED
                    if t.pending_stop == "user"
                    else store.STATUS_TIMEOUT
                    if t.pending_stop == "timeout"
                    else store.STATUS_FINISHED
                )
                if t.adopted and t.record.get("swap_token") and exit_code is None and not t.pending_stop:
                    status = store.STATUS_INTERRUPTED
                self._finalize(t, status, exit_code)
            else:
                self._drain_watch_events(t, inject=True)

    def _poll_exit(self, t: Task) -> tuple[bool, int | None]:
        if t.adopted and t.record.get("swap_token"):
            try:
                code = int(store.exit_code_path(t.record["id"]).read_text())
            except (OSError, ValueError):
                if t.reader and t.reader.is_alive():
                    return False, None
                return not swap.owns_group(t.record), None
            if t.reader:
                t.reader.join(timeout=2)
            return True, code
        if t.adopted:
            # 认领的 detached 进程：非子进程不能 waitpid——exit 文件优先，
            # pid 消失次之（SIGKILL 不会有 exit 文件，退出码未知）。
            try:
                raw = store.exit_code_path(t.record["id"]).read_text().strip()
                return True, int(raw)
            except (OSError, ValueError):
                pass
            pid = t.record.get("pid")
            try:
                os.kill(int(pid), 0)  # type: ignore[arg-type]
                return False, None
            except (ProcessLookupError, TypeError, ValueError):
                return True, None
        if t.proc is None:
            return True, t.record.get("exit_code")
        rc = t.proc.poll()
        if rc is None:
            return False, None
        # 子进程退出后 join reader（孙进程握管道的兜底与 bash 同款：reader
        # 读到 EOF 自然结束；超时也已有部分 spool）。
        if t.reader is not None:
            t.reader.join(timeout=2)
        return True, rc

    # ------------------------------------------------------------------ #
    # watch 事件（healthy / P2 pattern watch）
    # ------------------------------------------------------------------ #

    def _drain_watch_events(self, t: Task, *, inject: bool) -> None:
        now = time.time()
        events: list[tuple[str, str]] = []
        while True:
            try:
                events.append(t.watch_q.get_nowait())
            except queue.Empty:
                break
        if not events:
            return
        if t.watch_muted:
            return
        t.watch_events += len(events)
        if not inject:
            return
        label, line = events[-1]
        throttled = now - t.last_watch_at < WATCH_MIN_INTERVAL_S
        over_limit = t.watch_events > WATCH_MAX_EVENTS
        if over_limit:
            t.watch_muted = True
            t.record["watch_muted"] = True
        kind = "healthy" if label == "healthy" else "watch"
        if throttled or over_limit:
            reason = "rate-limited" if throttled else f"muted (> {WATCH_MAX_EVENTS} events)"
            _log.info("task_watch_event_skipped task=%s reason=%s", t.record["id"], reason)
            if over_limit:
                self._emit_event(t, "watch_muted", line=line)
            return
        t.last_watch_at = now
        self._emit_event(t, kind, line=line, label=label)

    def _emit_event(self, t: Task, kind: str, *, line: str = "", label: str = "") -> None:
        """把事件交给 inject 模块（reaper 的 asyncio 上下文里调用）。"""
        try:
            from ..delegated_chat.runtime import observe_task

            observe_task(t.record, kind)
        except Exception:  # noqa: BLE001 — feedback must not interfere with process tracking
            _log.exception("task_feedback_failed task=%s kind=%s", t.record["id"], kind)
        if not t.record.get("notify"):
            return
        try:
            from . import inject

            inject.on_task_event(t.record, kind, line=line, label=label)
        except Exception:  # noqa: BLE001 — 注入失败不影响任务状态机
            _log.exception("task_event_inject_failed task=%s kind=%s", t.record["id"], kind)

    # ------------------------------------------------------------------ #
    # 终态
    # ------------------------------------------------------------------ #

    def _finalize(self, t: Task, status: str, exit_code: int | None) -> None:
        now = time.time()
        rec = t.record
        if t.lease:
            if status == store.STATUS_INTERRUPTED:
                t.lease.fail("任务监控已中断，无法确认进程退出。请在系统中核对任务。", retry=False)
            else:
                t.lease.finish()
        rec["status"] = status
        rec["exit_code"] = exit_code
        rec["ended_at"] = now
        rec["dur"] = _fmt_dur(now - (rec.get("started_at") or now))
        with self._lock:
            records = store.read_index()
            records[rec["id"]] = rec
            store.write_index(records)
        store.write_meta(rec["id"], rec)
        _log.info(
            "task_finalized task=%s status=%s exit=%s dur=%s",
            rec["id"], status, exit_code, rec["dur"],
        )
        if rec.get("swap_token"):
            (store.task_dir(rec["id"]) / "stream").unlink(missing_ok=True)
        self._emit_event(t, status)

    # ------------------------------------------------------------------ #
    # 对外操作（tools / REST 共用）
    # ------------------------------------------------------------------ #

    def _signal(self, t: Task, sig: int) -> None:
        # 整组投递：detached 与非 detached 现在都是独立进程组（start_new_
        # session），killpg 覆盖整棵命令树——旧实现对非 detached 只
        # send_signal 顶层 shell，`a && b` 复合命令的孙进程漏杀。pid 缺失
        # （极旧记录）回退只杀进程本体。
        try:
            if t.adopted and t.record.get("swap_token"):
                if swap.owns_group(t.record):
                    os.killpg(t.record["pid"], sig)
                return
            if t.record.get("pid"):
                os.killpg(os.getpgid(int(t.record["pid"])), sig)
            elif t.proc is not None:
                t.proc.send_signal(sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _signal_stop(self, t: Task) -> None:
        if t.stopping:
            return
        t.stopping = True
        self._signal(t, signal.SIGTERM)
        # 宽限交 reaper：下下轮还没退就 SIGKILL（_reap_once 里 timeout/stop
        # 分支会先 poll；这里只负责升级信号）。
        def _escalate() -> None:
            time.sleep(STOP_GRACE_S)
            if (t.proc is not None and t.proc.poll() is None) or (t.adopted and t.record.get("swap_token")):
                self._signal(t, signal.SIGKILL)

        threading.Thread(target=_escalate, daemon=True, name=f"task-stop-{t.record['id']}").start()

    def check_session_control(self, task_id: str, session_id: str | None) -> None:
        task = self._get(task_id)
        if not session_id or task.record.get("origin_session") != session_id:
            raise ValueError("只能管理本会话创建的后台任务。")
        if task.lease and task.lease.snapshot().state in {"quarantined", "releasing"}:
            raise ValueError("任务正在停止或已隔离，请在会话资源列表中核实状态。")

    def stop(self, task_id: str) -> dict:
        t = self._get(task_id)
        if t.record.get("status") != store.STATUS_RUNNING:
            return dict(t.record)
        if t.record.get("source") == "mcp":
            self.update_external(task_id, cancel_requested=True)
            if (event := self._external_stops.get(task_id)) is not None:
                self._running_loop.call_soon_threadsafe(event.set) if self._running_loop else event.set()
            return dict(t.record)
        if t.record.get("source") == "shell_handoff":
            if handoff := self._shell_handoffs.get(task_id):
                handoff[0].set()
            return dict(t.record)
        t.pending_stop = "user"
        self._signal_stop(t)
        _log.info("task_stop_requested task=%s", task_id)
        return dict(t.record)

    def remove(self, task_id: str) -> None:
        """停止（如在跑）并删除记录与日志。"""
        current = self.try_get(task_id)
        if current and current.get("source") == "mcp" and current.get("status") == store.STATUS_RUNNING:
            raise ValueError("Stop tracking the MCP task before removing its record")
        if current and current.get("source") == "shell_handoff" and current.get("status") == store.STATUS_RUNNING:
            raise ValueError("Stop the shell task before removing it")
        with self._lock:
            t = self._tasks.pop(task_id, None)
        if t is not None:
            t.removed = True
            if t.lease:
                t.lease.finish("任务记录已移除，请在系统中核实退出状态。")
            if t.record.get("status") == store.STATUS_RUNNING:
                t.pending_stop = "user"
                self._signal_stop(t)
        records = store.read_index()
        records.pop(task_id, None)
        store.write_index(records)
        store.remove_task_dir(task_id)
        _log.info("task_removed task=%s", task_id)

    def _get(self, task_id: str) -> Task:
        with self._lock:
            t = self._tasks.get(task_id)
        if t is None:
            raise KeyError(f"unknown task: {task_id}")
        return t

    def get(self, task_id: str) -> dict:
        """仅活任务（内存）；缺 origin 的记录顺带补全。"""
        with self._lock:
            t = self._tasks.get(task_id)
            rec = dict(t.record) if t else None
        if rec is None:
            raise KeyError(f"unknown task: {task_id}")
        self._backfill_origin([rec])
        return rec

    def try_get(self, task_id: str) -> dict | None:
        """仅活任务（内存）——语义不变：index 里的历史任务不算「存在」。"""
        with self._lock:
            t = self._tasks.get(task_id)
            rec = dict(t.record) if t else None
        if rec is not None:
            self._backfill_origin([rec])
        return rec

    def lookup(self, task_id: str) -> dict | None:
        """REST 详情读取：活任务（内存）优先，终态/重启前历史任务回落 index。

        与 ``list()`` 走同一条来源补全（``_backfill_origin``）：详情先于
        列表被访问时，旧记录拿到的 origin 字段与随后列表里的完全一致。
        """
        rec = self.try_get(task_id)
        if rec is not None:
            return rec
        rec = store.read_index().get(task_id)
        if rec is None:
            return None
        rec = dict(rec)
        self._backfill_origin([rec])
        return rec

    def list(self) -> list[dict]:
        """活任务（内存，最新状态）+ 历史终态（index；重启后任务中心的
        Recent 全靠这里），running 置顶、新在前。"""
        with self._lock:
            items = [dict(t.record) for t in self._tasks.values()]
        seen = {r.get("id") for r in items}
        for rec in store.read_index().values():
            if rec.get("id") not in seen:
                items.append(dict(rec))
                seen.add(rec.get("id"))
        self._backfill_origin(items)
        items.sort(key=lambda r: (r.get("status") != store.STATUS_RUNNING, -(r.get("started_at") or 0)))
        return items

    def _backfill_origin(self, items: list[dict]) -> None:
        """历史兼容（P13 §8.2）：缺 ``origin_kind`` 的旧记录补全一次并持久化。

        旧记录没有任务创建时的身份证据：只认结构性归属（团队主会话/成员
        实例，且团队/实例 ``created`` 不晚于任务 ``started_at``——名册可重挂，
        单看「现在在名册里」不算证据），个人会话与无来源一律 ``unknown``
        （``origin.resolve_legacy``）。

        并发纪律：解析在锁外做（读 agents/teams/会话索引）；落盘在
        ``self._lock`` 内重读 index 后**只合并 origin 字段**，不整行覆盖——
        与终态写入/外部更新等其它 index 写入方串行，不会用过期快照踩掉
        它们的字段。内存 record 与 index 行各自复核「仍缺 origin_kind」才写：
        已固化的身份（创建点 stamp 或先到的补全）绝不被后到的结果覆盖；
        调用方手里的副本在锁内对齐到最终值，列表与详情一致。
        """
        pending = [r for r in items if r.get("origin_kind") not in task_origin.ORIGIN_KINDS]
        if not pending:
            return
        catalog = task_origin.OriginCatalog()
        resolved = {str(r.get("id")): catalog.resolve_legacy(r.get("origin_session"), started_at=r.get("started_at"))
            for r in pending}
        keys = task_origin.ORIGIN_KEYS
        with self._lock:
            records = store.read_index()
            changed = False
            for rec in pending:
                tid = str(rec.get("id"))
                fields = resolved[tid]
                t = self._tasks.get(tid)
                row = records.get(tid)
                t_stale = t is not None and t.record.get("origin_kind") not in task_origin.ORIGIN_KINDS
                row_stale = row is not None and row.get("origin_kind") not in task_origin.ORIGIN_KINDS
                if t_stale:
                    t.record.update(fields)
                if row_stale:
                    records[tid] = {**row, **fields}
                    changed = True
                # 副本以内存 record 为准（创建点 stamp 优先于补全），否则取合并后的 index 行
                source = t.record if t is not None else (records.get(tid) if row_stale else row)
                if source is not None:
                    rec.update({k: source.get(k) for k in keys})
                else:
                    rec.update(fields)
            if changed:
                store.write_index(records)


_REGISTRY: TaskRegistry | None = None


def get_registry() -> TaskRegistry:
    """进程内单例。未 start（单测/CLI）时也可用——spawn/reaper 按需工作。"""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = TaskRegistry()
    return _REGISTRY


def reset_registry() -> None:
    """单测隔离用：丢弃单例（不碰磁盘）。"""
    global _REGISTRY
    if _REGISTRY is not None and _REGISTRY._reaper is not None:
        _REGISTRY._reaper.cancel()
    _REGISTRY = None
