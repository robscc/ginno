"""Drive a Monty cell through Ginno's authorized host callbacks."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import logging
import json
import os
import time
from uuid import uuid4
from weakref import WeakKeyDictionary

from ..tools.action_evidence import ActionEvidence
from .compact import compact_result
from .contract import MAX_RESULT
from .monty_worker import resolve_worker
from .store import (
    APPROVAL_TTL,
    MAX_SNAPSHOT,
    Ledger,
    approval_payload,
    args_hash,
    encode,
    error_content,
    fingerprint,
    private_dir,
    private_fd,
    safe_snapshot,
    step_detail,
    terminal,
)

MAX_CODE = 32 * 1024
MAX_STEPS = 32
MAX_VALUE = 256 * 1024
MAX_PREVIEW = 2048
_RESULT_LIMIT_MESSAGE = (
    f"The final JSON result exceeds {MAX_RESULT // 1024} KiB in UTF-8. "
    "Return counts, line numbers or a few short samples."
)
_TOOLS = frozenset({"read_file", "glob_files", "grep_files", "write_file", "bash"})
_LOG = logging.getLogger(__name__)
_WORKERS = WeakKeyDictionary()
_ACTIVE = {}


def executor_available() -> bool:
    """Check the pinned client and worker without starting a process."""
    try:
        import fcntl  # noqa: F401

        resolve_worker()
    except (ImportError, RuntimeError, OSError):
        return False
    return True


def _cancel_active(project_slug, session_id):
    prefix = (_private_dir_key(project_slug), session_id)
    for task in tuple(_ACTIVE.get(prefix, ())):
        task.get_loop().call_soon_threadsafe(task.cancel)


def _private_dir_key(project_slug):
    from ginno_runtime.paths import project_dir

    return project_dir(project_slug).resolve()


@asynccontextmanager
async def _session_lock(project_slug, session_id):
    import fcntl

    # Use persistent lock inodes so session deletion cannot fork the lock domain.
    bucket = sha256(session_id.encode()).hexdigest()[:2]
    fd = private_fd(private_dir(project_slug) / f"session-{bucket}.lock")
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.025)
        yield
    finally:
        os.close(fd)


async def abandon_runs(project_slug, session_id, run_ids):
    """Close runs whose graph batch is being discarded by an explicit new turn."""
    from .store import connection

    if os.name != "posix":
        return
    async with _session_lock(project_slug, session_id):
        with connection(project_slug, write=True) as db:
            if db is None:
                return
            for run_id in run_ids:
                ledger = Ledger(project_slug, session_id, run_id)
                run = ledger.current(db)
                if run is not None and run["phase"] != "terminal":
                    ledger.finish(db, error_content("cancelled"), "error")


class StopCell(Exception):
    def __init__(self, code, message=None):
        self.code = code
        self.content = error_content(code, message)
        super().__init__(code)


def _bounded(value, limit, error):
    try:
        text = encode(value)
        if len(text.encode()) <= limit:
            return text
    except (ValueError, TypeError, RecursionError):
        raise StopCell(
            "invalid_value", "Code Mode requires JSON-compatible host data and results."
        ) from None
    if error == "result_too_large":
        raise StopCell(error, _RESULT_LIMIT_MESSAGE)
    raise StopCell(error, "Code Mode data exceeded its size limit. Request a smaller window or result.")


def _display_args(name, args):
    if name == "write_file" and isinstance(args.get("content"), str):
        args = {**args, "content": f"<{len(args['content'].encode())} UTF-8 bytes>"}
    return encode(args)[:MAX_PREVIEW]


def _native_details(name, value, error):
    partial = False
    if isinstance(value, dict):
        partial = any(
            value.get(key) is True
            for key in (
                "data_partial",
                "stdout_truncated",
                "stderr_truncated",
                "timed_out",
            )
        )
    if name == "bash" and isinstance(value, dict) and error is None:
        # Keep exit and timeout visible even when stdout occupies the preview budget.
        output = encode({key: value[key] for key in ("exit_code", "timed_out") if key in value})
        output += "\n" + "\n".join(
            f"{key}: {str(value.get(key, ''))[:MAX_PREVIEW]}" for key in ("stdout", "stderr")
        )
    else:
        output = error or (value if isinstance(value, str) else encode(value))
    details = {
        "outputPreview": output[:MAX_PREVIEW],
        "previewTruncated": len(output) > MAX_PREVIEW,
        "dataPartial": partial,
    }
    if name == "bash" and isinstance(value, dict) and error is None:
        details.update(
            exitCode=value.get("exit_code"),
            timedOut=value.get("timed_out"),
            stdoutPreview=value.get("stdout", "")[:MAX_PREVIEW],
            stderrPreview=value.get("stderr", "")[:MAX_PREVIEW],
        )
    return details


@dataclass
class Cell:
    ledger: Ledger
    timeout: float
    started: float
    persisted_time: float
    allowed: frozenset
    authorize: object
    invoke: object
    emit: object
    scope_check: object
    operation_scope: object
    max_result_chars: int

    def elapsed(self):
        return self.persisted_time + time.monotonic() - self.started

    def remaining(self):
        remaining = self.timeout - self.elapsed()
        if remaining <= 0:
            raise StopCell("budget_exceeded", "Code Mode active time budget expired.")
        return remaining

    def verify_scope(self):
        if self.scope_check is not None and not self.scope_check():
            raise StopCell("scope_changed")

    async def event(self, kind, run, step, **private):
        if self.emit is not None and step["sequence"] > 0:
            payload = {
                **step_detail(run, step),
                "runId": run["run_id"],
                "parentToolCallId": run["outer_call_id"],
                "runRevision": run["revision"],
                "innerCount": run["inner_count"],
                **private,
            }
            try:
                await self.emit(f"repl.inner.{kind}", payload)
            except Exception as exc:
                _LOG.warning(
                    "Code Mode event failed run=%s sequence=%s type=%s",
                    run["run_id"],
                    step["sequence"],
                    type(exc).__name__,
                )

    async def request(self, run, sequence, name, args, call_id, blob):
        if sequence > MAX_STEPS:
            raise StopCell(
                "budget_exceeded", "Code Mode allows at most 32 inner tool requests per cell."
            )
        if blob is not None and len(blob) > MAX_SNAPSHOT:
            raise StopCell("budget_exceeded", "Code Mode interpreter snapshot exceeded 16 MiB.")
        args_json = _bounded(args, MAX_VALUE, "tool_arguments_too_large")
        digest = args_hash(args)
        with self.ledger.mutate() as (db, run):
            db.execute("UPDATE cm_step SET receipt = NULL WHERE run_id = ?", (run["run_id"],))
            db.execute(
                """
                INSERT INTO cm_step(run_id,sequence,name,status,vm_call_id,request_hash,effective_hash,
                                    args,args_preview) VALUES (?,?,?,'requested',?,?,?,?,?)
            """,
                (
                    run["run_id"],
                    sequence,
                    name,
                    call_id,
                    digest,
                    digest,
                    args_json,
                    _display_args(name, args),
                ),
            )
            step = self.ledger.step(db, sequence)
            run = self.ledger.update(
                db,
                inner_count=sequence,
                suspended=blob,
                suspended_digest=fingerprint(blob) if blob is not None else None,
                active_s=self.elapsed(),
            )
        await self.event("start", run, step)
        return step

    def waiting(self, run, step, gate):
        return {
            "phase": "waiting_approval",
            "run_id": run["run_id"],
            "approval": approval_payload(run, step, gate),
        }

    def claim(self, sequence, old_status, new_status):
        self.verify_scope()
        self.remaining()
        with self.ledger.mutate() as (db, run):
            claimed = db.execute(
                "UPDATE cm_step SET status = ? WHERE run_id = ? AND sequence = ? AND status = ?",
                (new_status, run["run_id"], sequence, old_status),
            )
            if claimed.rowcount != 1:
                raise StopCell("execution_uncertain")
            self.ledger.update(db, phase="running", status="running", active_s=self.elapsed())

    async def _record(
        self, step, *, name, value=None, error=None, status=None, native=None, args=None
    ):
        sequence = step["sequence"]
        status = status or ("failed" if error is not None else "ok")
        error = str(error)[:MAX_PREVIEW] if error is not None else None
        try:
            receipt = _bounded({"error": error, "value": value}, MAX_VALUE, "tool_result_too_large")
        except StopCell as exc:
            error = f"{exc.code}: Request a smaller window or output."
            receipt = encode({"error": error, "value": None})
            status = "failed"
        details = _native_details(name, value, error)
        if native is not None:
            if isinstance(evidence := getattr(native, "evidence", None), ActionEvidence):
                details["evidence"] = evidence.public()
            if getattr(native, "data_partial", False):
                details["dataPartial"] = True
            if isinstance(diff := getattr(native, "diff", None), dict):
                details["diff"] = diff
        with self.ledger.mutate() as (db, run):
            step = self.ledger.set_step(
                db, sequence, args=None, receipt=receipt, status=status, details=encode(details)
            )
            run = self.ledger.update(db, phase="running", status="running", active_s=self.elapsed())
        private = (
            {"effect": {"args": args, "content": native.display}} if native is not None else {}
        )
        self.verify_scope()
        await self.event("end", run, step, **private)
        return self._replay(step)

    @staticmethod
    def _replay(step):
        receipt = json.loads(step["receipt"])
        if step["status"] == "takeover":
            return {"phase": "outer_takeover", "return_value": receipt["value"]}
        if receipt["error"] is not None:
            exception = "PermissionError" if step["status"] == "denied" else "RuntimeError"
            return {"exc_type": exception, "message": receipt["error"]}
        return {"return_value": receipt["value"]}

    def target_hash(self, name, args, sequence):
        if sequence > 0 and self.operation_scope is not None:
            return fingerprint(encode(self.operation_scope(name, args)).encode())
        return None

    async def dispatch(self, run, step):
        self.verify_scope()
        sequence, name, status = step["sequence"], step["name"], step["status"]
        if status in ("consulting", "executing"):
            raise StopCell("execution_uncertain")
        if step["receipt"] is not None:
            return self._replay(step)
        args = json.loads(step["args"])
        if args_hash(args) != step["effective_hash"]:
            raise StopCell("snapshot_incompatible")
        if (
            status in ("waiting_approval", "authorized")
            and self.target_hash(name, args, sequence) != step["target_hash"]
        ):
            raise StopCell(
                "operation_scope_changed",
                "The approved tool target changed. Submit a new cell if still needed.",
            )
        if status == "waiting_approval":
            with self.ledger.mutate() as (db, run):
                gate = db.execute(
                    "SELECT * FROM cm_approval WHERE run_id = ? AND sequence = ?",
                    (run["run_id"], sequence),
                ).fetchone()
                if (
                    gate is None
                    or gate["generation"] != run["generation"]
                    or gate["args_hash"] != step["effective_hash"]
                ):
                    raise StopCell("snapshot_incompatible")
                if gate["expires_at"] <= time.time() and gate["decision"] is None:
                    raise StopCell("approval_expired")
                if gate["decision"] is None:
                    return self.waiting(run, step, gate)
                if gate["decision"] == "allow":
                    step = self.ledger.set_step(db, sequence, status="authorized")
                    self.ledger.update(
                        db, phase="running", status="running", active_s=self.elapsed()
                    )
            if gate["decision"] == "deny":
                return await self._record(
                    step, name=name, error="Permission denied by user", status="denied"
                )
        elif status == "requested":
            if sequence > 0 and name not in self.allowed:
                return await self._record(
                    step,
                    name=name,
                    error="Tool is outside this cell's allowed scope",
                    status="denied",
                )
            self.claim(sequence, "requested", "consulting")
            async with asyncio.timeout(self.remaining()):
                action = await self.authorize(name, args)
            self.verify_scope()
            decision = action["decision"]
            if decision == "deny":
                return await self._record(
                    step,
                    name=name,
                    error=action.get("reason") or "Permission denied",
                    status="denied",
                )
            if decision == "takeover":
                failure = (
                    (action.get("reason") or "Host takeover failed")
                    if action.get("is_error")
                    else None
                )
                return await self._record(
                    step,
                    name=name,
                    value=action.get("value"),
                    error=failure,
                    status="takeover" if sequence == 0 and failure is None else None,
                )
            if decision not in ("ask", "allow") or not isinstance(action["args"], dict):
                raise StopCell("execution_uncertain")
            args = action["args"]
            try:
                args_json = _bounded(args, MAX_VALUE, "tool_arguments_too_large")
            except StopCell as exc:
                return await self._record(step, name=name, error=exc.code)
            next_status = "waiting_approval" if decision == "ask" else "authorized"
            with self.ledger.mutate() as (db, run):
                digest = args_hash(args)
                step = self.ledger.set_step(
                    db,
                    sequence,
                    args=args_json,
                    effective_hash=digest,
                    target_hash=self.target_hash(name, args, sequence),
                    args_preview=_display_args(name, args),
                    status=next_status,
                )
                run = self.ledger.update(
                    db,
                    phase=next_status if decision == "ask" else "running",
                    status=next_status if decision == "ask" else "running",
                    active_s=self.elapsed(),
                )
                if decision == "ask":
                    gate = {"approval_id": uuid4().hex}
                    db.execute(
                        "INSERT INTO cm_approval VALUES (?,?,?,?,?,?,NULL)",
                        (
                            gate["approval_id"],
                            run["run_id"],
                            sequence,
                            run["generation"],
                            digest,
                            time.time() + APPROVAL_TTL,
                        ),
                    )
            if decision == "ask":
                await self.event("update", run, step)
                return self.waiting(run, step, gate)
        if sequence == 0:
            # Outer authorization decides the effective source and the active limit before VM entry.
            return await self._record(step, name=name, value=args)
        self.claim(sequence, "authorized", "executing")
        budget = self.remaining()
        async with asyncio.timeout(budget):
            native = await self.invoke(name, args, budget)
        if getattr(native, "uncertain", False):
            raise StopCell("execution_uncertain")
        return await self._record(
            step, name=name, value=native.value, error=native.error, native=native, args=args
        )

    def finish(self, content, status, *, idle=None, reset=False, revoke=False):
        with self.ledger.mutate() as (db, run):
            if status == "success" and 0 < self.max_result_chars < len(content):
                status = "error"
                content = error_content("result_too_large", "Return a smaller JSON result.")
            if reset:
                db.execute(
                    "UPDATE cm_session SET idle = NULL, idle_digest = NULL WHERE session_id = ?",
                    (self.ledger.session_id,),
                )
            if revoke:
                db.execute(
                    "UPDATE cm_session SET generation = ? WHERE session_id = ?",
                    (uuid4().hex, self.ledger.session_id),
                )
            return terminal(self.ledger.finish(db, content, status, idle=idle))


def _request_args(progress):
    if (
        progress.function_name != "tool"
        or progress.is_os_function
        or progress.object_id is not None
        or progress.kwargs
        or len(progress.args) != 2
    ):
        return None
    name, args = progress.args
    if (
        not isinstance(name, str)
        or len(name) > 100
        or not isinstance(args, dict)
        or any(not isinstance(key, str) for key in args)
    ):
        return None
    return name, args


def _unsupported_request(progress):
    if progress.is_os_function and progress.function_name == "import":
        # Monty reports the first unresolved module, e.g. "urllib" for urllib.request.
        # Do not echo the remaining arguments (the interpreter's search paths).
        module = progress.args[0] if progress.args else None
        if module == "concurrent" or module == "concurrent.futures":
            message = (
                "Code Mode cannot import 'concurrent'. Thread pools (concurrent.futures.ThreadPoolExecutor) "
                "are unavailable. Use a loop for built-in calls."
            )
        elif isinstance(module, str) and len(module) <= 128 and all(part.isidentifier() for part in module.split(".")):
            message = f"Code Mode cannot import {module!r}. Use supported modules or the listed built-in tools."
        else:
            message = "Code Mode cannot use this import. Use supported modules or the listed built-in tools."
        return {"exc_type": "ImportError", "message": message}
    if progress.function_name == "globals" and not progress.is_os_function and progress.object_id is None:
        return {"exc_type": "NameError", "message": "Code Mode does not support globals(). Use a regular dictionary."}
    if progress.function_name == "tool":
        return {"exc_type": "TypeError", "message": "Use tool(name, args) only"}
    return {
        "exc_type": "TypeError",
        "message": "Unsupported Python operation in Code Mode. Use tool(name, args) for host operations.",
    }


async def _outer(cell, run, outer_authorize):
    if outer_authorize is None or run["inner_count"]:
        return run
    with cell.ledger.mutate() as (db, run):
        step = cell.ledger.step(db, 0)
    if step is None:
        step = await cell.request(
            run, 0, "repl", {"code": run["effective_code"], "timeout_s": cell.timeout}, None, None
        )
    authorize = cell.authorize
    cell.authorize = lambda _name, args: outer_authorize(args)
    try:
        result = await cell.dispatch(run, step)
    finally:
        cell.authorize = authorize
    if result.get("phase") == "waiting_approval":
        return result
    if "exc_type" in result:
        raise StopCell("outer_denied", result["message"])
    args = result["return_value"]
    if result.get("phase") == "outer_takeover":
        cell.verify_scope()
        return cell.finish(_bounded(args, MAX_RESULT, "result_too_large"), "success")
    if not isinstance(args, dict) or not isinstance(args.get("code"), str):
        raise StopCell("invalid_arguments")
    timeout = args.get("timeout_s", cell.timeout)
    if type(timeout) is not int or not 1 <= timeout <= 120 or len(args["code"].encode()) > MAX_CODE:
        raise StopCell("invalid_arguments")
    cell.timeout = timeout
    with cell.ledger.mutate() as (db, _):
        return cell.ledger.update(db, effective_code=args["code"], timeout_s=timeout)


async def _vm(cell, run, session):
    import pydantic_monty as monty

    loop = asyncio.get_running_loop()
    workers = _WORKERS.setdefault(loop, asyncio.Semaphore(2))
    code = run["effective_code"]
    if len(code.encode()) > MAX_CODE:
        raise StopCell("code_too_large", "Code Mode source exceeds 32 KiB.")
    with cell.ledger.mutate() as (db, run):
        step = cell.ledger.step(db, run["inner_count"]) if run["inner_count"] else None
    if step is not None and step["status"] == "waiting_approval":
        # Repeated drives of an unanswered interrupt should never start a worker.
        with cell.ledger.mutate() as (db, run):
            gate = db.execute(
                "SELECT * FROM cm_approval WHERE run_id = ? AND sequence = ?",
                (run["run_id"], step["sequence"]),
            ).fetchone()
        if gate is not None and gate["decision"] is None:
            return await cell.dispatch(run, step)
    if step is not None and step["status"] in ("consulting", "executing"):
        raise StopCell("execution_uncertain")
    async with asyncio.timeout(cell.remaining()):
        async with (
            workers,
            monty.AsyncMonty(
                binary_path=resolve_worker(),
                max_processes=1,
                request_timeout=8,
                execution_clock="wall",
            ) as pool,
        ):
            async with pool.checkout(
                limits={
                    "max_feed_duration_secs": 5,
                    "max_turn_duration_secs": 5,
                    "max_memory": 64 * 1024 * 1024,
                    "max_suspensions": 128,
                }
            ) as vm:
                output = monty.CollectString(max_bytes=4096)
                try:
                    if step is not None:
                        blob = safe_snapshot(run["suspended"], run["suspended_digest"])
                        if blob is None:
                            raise ValueError("Missing suspended state")
                        progress = await vm.load_snapshot(blob, print_callback=output)
                        request = (
                            _request_args(progress)
                            if isinstance(progress, monty.AsyncFunctionSnapshot)
                            else None
                        )
                        if (
                            request is None
                            or progress.call_id != step["vm_call_id"]
                            or request[0] != step["name"]
                            or args_hash(request[1]) != step["request_hash"]
                        ):
                            raise ValueError("Waiting point differs from the ledger")
                    else:
                        idle = safe_snapshot(session["idle"], session["idle_digest"])
                        if idle is not None:
                            await vm.load_session(idle)
                except (ValueError, monty.MontyError):
                    raise StopCell("snapshot_incompatible") from None
                try:
                    if step is None:
                        progress = await vm.feed_start(code, print_callback=output)
                    return await _advance(cell, run, step, progress, vm, monty)
                except monty.MontyRuntimeError as exc:
                    if isinstance(exc.exception(), (MemoryError, TimeoutError)):
                        raise StopCell(
                            "budget_exceeded", "Code Mode exceeded its VM execution or heap budget."
                        ) from None
                    if not exc.traceback():
                        raise
                    idle = await vm.dump()
                    cell.verify_scope()
                    return cell.finish(
                        error_content("python_error", str(exc)[:MAX_PREVIEW]),
                        "error",
                        idle=idle if len(idle) <= MAX_SNAPSHOT else None,
                    )


async def _advance(cell, run, step, progress, vm, monty):
    sequence = run["inner_count"]
    while not isinstance(progress, monty.MontyComplete):
        cell.verify_scope()
        if isinstance(progress, monty.AsyncNameLookupSnapshot):
            progress = await progress.resume()
            continue
        if not isinstance(progress, monty.AsyncFunctionSnapshot):
            raise StopCell("unsupported_host_request")
        request = _request_args(progress)
        if request is None:
            progress = await progress.resume(_unsupported_request(progress))
            continue
        if step is None:
            sequence += 1
            step = await cell.request(run, sequence, *request, progress.call_id, progress.dump())
        receipt = await cell.dispatch(run, step)
        if receipt.get("phase") == "waiting_approval":
            return receipt
        progress = await progress.resume(receipt)
        step = None
    cell.verify_scope()
    oversized = None
    try:
        content = _bounded(progress.output, MAX_RESULT, "result_too_large")
    except StopCell as exc:
        if exc.code != "result_too_large":
            raise
        oversized = exc
    idle = await vm.dump()
    cell.verify_scope()
    if len(idle) > MAX_SNAPSHOT:
        if oversized is not None:
            raise oversized
        raise StopCell("budget_exceeded", "Code Mode interpreter snapshot exceeded 16 MiB.")
    if oversized is not None:
        compacted = await asyncio.to_thread(
            _compact_output, progress.output, MAX_RESULT, cell.max_result_chars
        )
        if compacted is not None:
            return cell.finish(compacted, "success", idle=idle)
        return cell.finish(
            error_content("result_too_large", f"{_RESULT_LIMIT_MESSAGE} Variables were saved. Reuse them in the next cell."),
            "error", idle=idle,
        )
    return cell.finish(content, "success", idle=idle)


def _compact_output(value, max_bytes: int, max_chars: int) -> str | None:
    """Host-side, LLM-free shrinking of an oversized result; ``None`` keeps the old error."""
    try:
        return compact_result(value, max_bytes, max_chars)
    except (ValueError, TypeError, RecursionError):
        return None


def derive_run_id(project_slug, session_id, assistant_message_id, outer_call_id) -> str:
    identity = [project_slug, session_id, assistant_message_id, outer_call_id]
    return fingerprint(encode(identity).encode())


async def drive(
    *,
    project_slug,
    session_id,
    assistant_message_id,
    outer_call_id,
    origin_turn_id,
    code,
    timeout_s,
    allowed_names,
    scope_hash,
    authorize,
    invoke,
    emit=None,
    original_code=None,
    scope_check=None,
    outer_authorize=None,
    operation_scope=None,
    max_result_chars=0,
    authority_hash=None,
):
    """Run or resume one stable parent invocation; release worker and lock on approval.

    `scope_check`, when supplied, checks the live authorization generation without
    invoking hooks. Native invocation also needs its own guard at the effect boundary.
    `outer_authorize(args)` optionally uses the same decisions as inner authorize.
    `operation_scope(name, args)` returns JSON-compatible identity of a live tool target.
    """
    run_id = derive_run_id(project_slug, session_id, assistant_message_id, outer_call_id)
    allowed = _TOOLS.intersection(allowed_names)
    scope_hash = fingerprint(encode([scope_hash, sorted(allowed)]).encode())
    if authority_hash is not None:
        authority_hash = fingerprint(encode([authority_hash, sorted(allowed)]).encode())
    if not executor_available():
        if os.name == "posix":
            async with _session_lock(project_slug, session_id):
                previous = Ledger(project_slug, session_id, run_id).disable()
            if previous is not None:
                result = terminal(previous)
                if previous["content"] != error_content("execution_uncertain"):
                    result.update(status="error", content=error_content("executor_unavailable"))
                result["header"].pop("purePython", None)
                return result
        return {
            "phase": "terminal",
            "run_id": run_id,
            "status": "error",
            "content": error_content("executor_unavailable"),
            "header": {"runId": run_id, "revision": 0, "innerCount": 0, "detailAvailable": False},
        }
    key = (_private_dir_key(project_slug), session_id)
    active = _ACTIVE.setdefault(key, set())
    task = asyncio.current_task()
    active.add(task)
    try:
        async with _session_lock(project_slug, session_id):
            ledger = Ledger(project_slug, session_id, run_id)
            timeout = min(120, max(1, int(timeout_s)))
            run, session = ledger.open_run(
                assistant_message_id,
                outer_call_id,
                origin_turn_id,
                code if original_code is None else original_code,
                code,
                scope_hash,
                timeout,
                authority_hash=authority_hash,
            )
            cell = Cell(
                ledger,
                run["timeout_s"],
                time.monotonic(),
                run["active_s"],
                allowed,
                authorize,
                invoke,
                emit,
                scope_check,
                operation_scope,
                max_result_chars,
            )
            return await _drive_cell(cell, run, session, outer_authorize)
    finally:
        active.discard(task)
        if not active:
            _ACTIVE.pop(key, None)


async def _drive_cell(cell, run, session, outer_authorize):
    from pydantic_monty import MontyError

    if run["phase"] == "terminal":
        result = terminal(run)
        stale = run["generation"] != session["generation"] or (
            cell.scope_check is not None and not cell.scope_check()
        )
        safe_errors = {
            error_content(code)
            for code in (
                "scope_changed",
                "snapshot_incompatible",
                "execution_uncertain",
                "cancelled",
            )
        }
        if stale and (result["status"] == "success" or result["content"] not in safe_errors):
            result.update(status="error", content=error_content("scope_changed"))
            result["header"].pop("purePython", None)
        return result
    try:
        cell.verify_scope()
        run = await _outer(cell, run, outer_authorize)
        if isinstance(run, dict):
            return run
        return await _vm(cell, run, session)
    except asyncio.CancelledError:
        try:
            cell.finish(error_content("cancelled"), "error")
        except RuntimeError:
            pass  # A concurrent session deletion already removed the row.
        raise
    except StopCell as exc:
        return cell.finish(
            exc.content,
            "error",
            reset=exc.code in ("scope_changed", "snapshot_incompatible"),
            revoke=exc.code == "scope_changed",
        )
    except TimeoutError:
        return cell.finish(
            error_content("budget_exceeded", "Code Mode active time budget expired."), "error"
        )
    except MontyError as exc:
        return cell.finish(error_content("python_error", str(exc)[:MAX_PREVIEW]), "error")
    except Exception as exc:
        _LOG.warning(
            "Code Mode failure session=%s run=%s type=%s",
            run["session_id"],
            run["run_id"],
            type(exc).__name__,
        )
        return cell.finish(error_content("executor_failed"), "error")
