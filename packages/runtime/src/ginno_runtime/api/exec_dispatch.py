"""Local CLI transport for SOPFlow deliveries. The runtime owns each turn."""

from __future__ import annotations

import asyncio
import hmac
import os
import time
import uuid
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import jsonx as json
from .. import paths, providers, server_shared as shared
from ..atomic_json import write_json
from ..exec_access import DENIED, MOUNT_KEY, ExecRejected, exec_root, mount_is_current, read_token, verify_mount

router = APIRouter()
_BOOT = uuid.uuid4().hex
_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"


class DispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["preflight", "start", "status"]
    runner_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    pa_id: str = Field(pattern=_ID)
    cwd: str = Field(min_length=1, max_length=4096)
    access: Literal["ro", "rw"] = "ro"
    dispatch_id: str | None = Field(default=None, pattern=_ID)
    resume: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    prompt: str | None = Field(default=None, max_length=1_048_576)
    title: str = Field(default="SOPFlow", max_length=120)


def failure(code: str, message: str, *, status: str = "failed") -> dict:
    return {"status": status, "error_code": code, "error": message, "text": ""}


def _receipt(req: DispatchRequest) -> Path:
    name = sha256(f"{req.runner_id}/{req.dispatch_id}".encode()).hexdigest()
    return exec_root() / f"{name}.json"


@contextmanager
def _claim_lock():
    # Serialize durable claims even if two manually launched processes share a home.
    import fcntl

    with (exec_root() / "claim.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read_receipt(path: Path) -> dict | None:
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def _verify_resume(session_id: str | None, mount: dict) -> None:
    if session_id is None:
        return
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    if found is None:
        raise ExecRejected("session_unavailable", "The requested session does not exist.")
    meta, _ = found
    if meta.get(MOUNT_KEY) != mount or meta.get("archived"):
        raise ExecRejected("session_mismatch", "The session belongs to a different directory, PA, or access tier.")


def _verify_runtime() -> None:
    if os.environ.get("GINNO_FAKE_LLM") == "1":
        return
    configs = providers.load_providers()
    if not any(cfg.get("enabled") and providers.model_for_provider(configs, key) for key, cfg in configs.items()):
        raise ExecRejected("runtime_unavailable", "No model is configured in this Ginno runtime.")


def _view(record: dict) -> dict:
    info = {key: record[key] for key in ("session_id", "turn_id", "dispatch_id", "created")}
    return {**info, "cwd": record["mount"]["path"], "access": record["mount"]["access"], **record["result"]}


def _completed_message(sid: str, message_id: str | None) -> bool:
    if not message_id:
        return False
    try:
        with (paths.session_files_dir("default", sid) / "turns.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    if json.loads(line).get("message_id") == message_id:
                        return True
                except (AttributeError, ValueError):
                    continue
    except FileNotFoundError:
        pass
    return False


async def _turn_result(record: dict, *, interrupted: bool = False) -> dict:
    from ..checkpointer import FileCheckpointer
    from ..graph import BLOCK_PREFIX
    from ..graph_messages import text_of_content
    from ..knowledge.citations import strip_citation_block
    from .sessions.goal import _turn_last_error

    sid, tid = record["session_id"], record["turn_id"]
    error = _turn_last_error(sid, tid)
    if error is not None:
        return failure("turn_failed", error or "Ginno reported a failed turn.")
    checkpointer = FileCheckpointer("default")
    config = {"configurable": {"thread_id": sid}}
    if interrupted and await asyncio.to_thread(checkpointer.get_pending_interrupt, config):
        return record["result"]
    checkpoint = await checkpointer.aget_tuple(config)
    messages = checkpoint.checkpoint["channel_values"].get("messages", []) if checkpoint else []
    start = next((i for i, message in enumerate(messages) if message.id == tid and message.type == "human"), None)
    if start is not None:
        turn = []
        for message in messages[start + 1:]:
            if message.type == "human" and not (getattr(message, "additional_kwargs", {}) or {}).get(shared.STEER_CONTEXT_KEY):
                break
            turn.append(message)
        for msg in turn:
            if msg.type == "tool":
                content = text_of_content(msg.content)
                if msg.status == "error" and content.startswith(BLOCK_PREFIX):
                    return failure("permission_denied", content.partition("]")[2].strip())
                if msg.name in {"read_file", "write_file", "edit_file", "glob_files", "grep_files", "bash"}:
                    if content.startswith((DENIED, "[error]")) and DENIED in content:
                        return failure("permission_denied", content.split(DENIED, 1)[1].strip())
        last = turn[-1] if turn else None
        if last is not None and last.type == "ai" and not last.tool_calls:
            if interrupted and not await asyncio.to_thread(_completed_message, sid, last.id):
                return failure("execution_unknown", "The turn has no recorded completion. Check the session.")
            text = strip_citation_block(text_of_content(last.content)).strip()
            if text:
                return {"status": "success", "text": text, "error_code": None, "error": ""}
    if interrupted:
        return failure("execution_unknown", "The interrupted turn has no recoverable result.")
    return failure("incomplete_result", "The turn ended without a final answer.")


async def _execute(path: Path, record: dict, prompt: str, title: str) -> None:
    from . import stream
    from .sessions._base import _ensure_session
    from .sessions.crud import CreateSessionRequest, _create_session
    from .stream.outcome import TurnOutcome

    sid, tid = record["session_id"], record["turn_id"]
    started = time.monotonic()
    mount = record["mount"]
    try:
        if not mount_is_current(mount):
            raise ExecRejected("permission_denied", "Local directory authorization changed before execution.")
        if record["requested_session"] is None:
            meta = await _create_session(CreateSessionRequest(project_slug="default", workspace="", title=title,
                                                              type="exec"),
                                         exec_mount=mount, exec_session_id=sid)
            if meta.get("id") != sid:
                raise ExecRejected("runtime_unavailable", "Ginno could not create an execution session.")
            record["created"] = True
            write_json(path, record)
        session = _ensure_session(sid)
        if session is None or session.get(MOUNT_KEY) != mount:
            raise ExecRejected("session_unavailable", "The execution session could not be opened.")
        config = {"configurable": {"thread_id": sid, "project_slug": "default", "turn_id": tid,
                                   "user_text": prompt, "agent_id": session.get("agent_id"),
                                   "usage_source": "exec", "echo_user": True}}
        async with shared._turn_lock(sid):
            outcome = await stream._run_stream(None, session["graph"], config, prompt, session, origin="exec")
        if outcome == TurnOutcome.AWAITING_INPUT:
            kind = shared._PENDING_KIND.get(sid, "user_question")
            code = "approval_required" if kind == "permission_request" else "input_required"
            record["result"] = failure(code, "The turn is waiting for a person in Ginno.", status="awaiting_input")
            record["result"]["approval_kind"] = kind
        elif outcome == TurnOutcome.STOPPED:
            record["result"] = failure("turn_stopped", "The turn was stopped.")
        elif outcome == TurnOutcome.COMPLETED:
            record["result"] = await _turn_result(record)
        else:
            from .sessions.goal import _turn_last_error

            record["result"] = failure("turn_failed", _turn_last_error(sid, tid) or "Ginno reported a failed turn.")
    except ExecRejected as e:
        record["result"] = failure(e.code, str(e))
    except asyncio.CancelledError:
        record["result"] = failure("execution_unknown", "The runtime stopped during this delivery. Check the session.")
        raise
    except Exception:
        shared._log.exception("exec_dispatch_failed session=%s turn=%s", sid, tid)
        record["result"] = failure("execution_unknown", "The execution was interrupted. Check the session.")
    finally:
        if shared._TURN_TASKS.get(sid) is asyncio.current_task():
            shared._TURN_TASKS.pop(sid, None)
        shared._TURN_STOP.pop(sid, None)
        if shared._RUNNING_TURNS.get(sid) == tid and sid not in shared._PENDING_RESUME:
            shared._RUNNING_TURNS.pop(sid, None)
            shared.notify_turn_settled(sid)
        record["result"]["duration_ms"] = int((time.monotonic() - started) * 1000)
        write_json(path, record)


async def _dispatch(req: DispatchRequest, mount: dict) -> dict:
    if req.op == "preflight":
        _verify_runtime()
        _verify_resume(req.resume, mount)
        return {"status": "ready", "session_id": req.resume, "cwd": mount["path"], "access": mount["access"]}
    if not req.dispatch_id:
        raise ExecRejected("invalid_request", "An external dispatch ID is required.")
    prompt_hash = None
    if req.op == "start":
        prompt = (req.prompt or "").strip()
        if not prompt or len(prompt.encode()) > 1_048_576:
            raise ExecRejected("invalid_request", "A non-empty prompt of at most 1 MiB is required.")
        prompt_hash = sha256(prompt.encode()).hexdigest()
    path = _receipt(req)
    with _claim_lock():
        record = _read_receipt(path)
        if record is None:
            if req.op == "status":
                raise ExecRejected("dispatch_unavailable", "The runtime has no receipt for this delivery.")
            _verify_runtime()
            _verify_resume(req.resume, mount)
            sid = req.resume or uuid.uuid4().hex
            if shared.turn_gate_busy(sid, _heal=False) or sid in shared._COMPACTING:
                raise ExecRejected("session_busy", "The requested session already has an active turn.")
            if req.resume:
                from ..checkpointer import FileCheckpointer

                if FileCheckpointer("default").get_pending_interrupt({"configurable": {"thread_id": sid}}):
                    raise ExecRejected("session_busy", "The requested session is waiting for someone in Ginno.")
            tid = uuid.uuid4().hex
            record = {"dispatch_id": req.dispatch_id, "session_id": sid, "turn_id": tid,
                      "boot": _BOOT, "mount": mount, "requested_session": req.resume,
                      "prompt_hash": prompt_hash, "created": req.resume is not None, "result": {"status": "running"}}
            write_json(path, record)
            shared._RUNNING_TURNS[sid] = tid
            shared._TURN_STOP.setdefault(sid, asyncio.Event())
            shared._TURN_TASKS[sid] = shared.spawn_bg(_execute(path, record, prompt, req.title))
            return _view(record)
        if record["mount"] != mount or req.resume not in (None, record["requested_session"], record["session_id"]) or (
            prompt_hash is not None and prompt_hash != record["prompt_hash"]
        ):
            raise ExecRejected("dispatch_conflict", "This dispatch ID is already bound to another request.")
    status = record["result"]["status"]
    if status == "running" and record["boot"] != _BOOT:
        return {**_view(record), **failure("execution_unknown", "The runtime restarted before saving a result. Check the session.")}
    if status == "awaiting_input" and not shared.turn_gate_busy(record["session_id"], _heal=False):
        result = await _turn_result(record, interrupted=True)
        if result["status"] != "awaiting_input":
            record["result"] = result
            write_json(path, record)
    return _view(record)


@router.post("/api/exec/dispatch", include_in_schema=False)
async def exec_dispatch(request: Request) -> dict:
    if (request.client is None or request.client.host not in {"127.0.0.1", "::1"}
            or "origin" in request.headers or "sec-fetch-site" in request.headers):
        return failure("permission_denied", "Local CLI authentication is required.")
    try:
        authorized = hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + read_token())
    except (OSError, ValueError, TypeError, AttributeError):
        authorized = False
    if not authorized:
        return failure("permission_denied", "Local CLI authentication is required.")
    try:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 2 * 1024 * 1024:
                raise ValueError("request too large")
        req = DispatchRequest.model_validate_json(body)
        if not Path(req.cwd).is_absolute():
            raise ValueError("absolute path required")
    except (ValidationError, ValueError):
        return failure("invalid_request", "Malformed dispatch request.")
    try:
        mount = verify_mount(req.runner_id, req.pa_id, req.cwd, req.access)
        return await _dispatch(req, mount)
    except ExecRejected as e:
        return {"session_id": req.resume, **failure(e.code, str(e))}
    except (OSError, ValueError):
        shared._log.exception("exec_dispatch_receipt_unavailable")
        return {"session_id": req.resume, **failure("execution_unknown", "The runtime could not read or save the delivery receipt.")}
