"""JSONL adapter for the local SOPFlow dispatch protocol."""

from __future__ import annotations

import math
import os
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import jsonx as json
from .exec_access import read_token


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def dispatch(args, instruction: str, emit) -> int:
    op = "preflight" if args.preflight else "start"
    payload = {
        "op": op, "runner_id": args.sopflow_runner, "pa_id": args.sopflow_agent,
        "cwd": os.path.abspath(os.path.expanduser(args.cwd)), "access": args.access or "ro",
        "dispatch_id": args.dispatch_id, "resume": args.resume, "title": args.title or "SOPFlow",
    }
    sid = args.resume
    turn_id = None
    created = False
    started = time.monotonic()

    def finish(status: str, code: str | None = None, error: str = "", text: str = "", **fields) -> int:
        ok = status in {"success", "ready"}
        emit({
            "type": "result", "subtype": status if ok else "error_deterministic", "status": status,
            "is_error": not ok, "protocol_version": 1, "session_id": sid, "turn_id": turn_id,
            "dispatch_id": args.dispatch_id, "text": text, "preview": text[:200], "error_code": code,
            "error": error, "duration_ms": int((time.monotonic() - started) * 1000), **fields,
        })
        return 0 if ok else (3 if status == "awaiting_input" else 1)

    if not args.sopflow_runner or not args.sopflow_agent or (not args.preflight and not args.dispatch_id):
        finish("failed", "invalid_request", "Runner ID, PA ID and (when executing) a dispatch ID are required.")
        return 2
    if args.no_attach or os.environ.get("GINNO_EXEC_NO_ATTACH") == "1":
        return finish("failed", "runtime_unavailable", "SOPFlow dispatches use a running Ginno runtime.")
    if args.preflight and (args.prompt_stdin or instruction):
        finish("failed", "invalid_request", "Preflight does not accept a prompt.")
        return 2
    if not args.preflight:
        try:
            valid = bool(instruction.strip()) and len(instruction.encode("utf-8")) <= 1_048_576
        except UnicodeEncodeError:
            valid = False
        if not valid:
            finish("failed", "invalid_request", "A non-empty UTF-8 prompt of at most 1 MiB is required.")
            return 2
        payload["prompt"] = instruction.strip()
    try:
        port = int(os.environ.get("GINNO_RUNTIME_PORT") or 8787)
        if not 1 <= port <= 65535 or not math.isfinite(args.settle_timeout) or args.settle_timeout <= 0:
            raise ValueError
    except ValueError:
        finish("failed", "invalid_request", "Invalid runtime port or timeout.")
        return 2
    try:
        home = args.home or os.environ.get("GINNO_EXEC_HOME")
        token = read_token(Path(home).expanduser() if home else None)
    except (OSError, ValueError, AttributeError):
        return finish("failed", "runtime_unavailable", "No local dispatch token. Start a compatible Ginno runtime.")

    url = f"http://127.0.0.1:{port}/api/exec/dispatch"
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    deadline = started + args.settle_timeout
    received = False
    while True:
        try:
            request = Request(url, data=json.dumps(payload).encode(), method="POST", headers={
                "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            })
            with opener.open(request, timeout=max(0.1, min(4, deadline - time.monotonic()))) as response:
                row = json.loads(response.read())
            status = row["status"]
            sid = row.get("session_id") or sid
            turn_id = row.get("turn_id") or turn_id
            received = True
            if row.get("created") and not created:
                emit({"type": "system", "subtype": "init", "attached": True, "session_id": sid,
                      "turn_id": turn_id, "dispatch_id": args.dispatch_id, "cwd": row.get("cwd", payload["cwd"])})
                created = True
            if status != "running":
                return finish(status, row.get("error_code"), row.get("error", ""), row.get("text", ""),
                              **{key: row[key] for key in ("approval_kind", "cwd", "access", "duration_ms") if key in row})
            payload["op"] = "status"
            payload.pop("prompt", None)
        except HTTPError as exc:
            if exc.code < 500:
                return finish("failed", "runtime_unavailable", "This Ginno runtime does not support local dispatch.")
        except (URLError, OSError, ValueError, KeyError, TypeError) as exc:
            # Refused connections are definitive for an initial request. A read
            # timeout can happen after acceptance, so retry with the same ID.
            if args.preflight or (not received and isinstance(getattr(exc, "reason", None), ConnectionRefusedError)):
                return finish("failed", "runtime_unavailable", "The local Ginno runtime did not respond.")
        except KeyboardInterrupt:
            return finish("failed", "execution_unknown", "The caller stopped waiting. Retry the same dispatch ID.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return finish("failed", "execution_unknown", "No terminal receipt yet. Retry the same dispatch ID.")
        try:
            time.sleep(min(0.3, remaining))
        except KeyboardInterrupt:
            return finish("failed", "execution_unknown", "The caller stopped waiting. Retry the same dispatch ID.")
