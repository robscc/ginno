"""Native receipts for the session's registered local tools."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any, NotRequired, TypedDict

from langchain_core.tools import StructuredTool
from pydantic import PrivateAttr, ValidationError

from .action_evidence import UNKNOWN, ActionEvidence


class WriteReceipt(TypedDict):
    path: str
    bytes_written: int


class BashReceipt(TypedDict):
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    stdout_truncated: bool
    stderr_truncated: bool
    stdout_ref: NotRequired[str]


@dataclass(frozen=True)
class NativeToolResult:
    value: str | WriteReceipt | BashReceipt | None
    display: str
    error: str | None = None
    uncertain: bool = False
    data_partial: bool = False
    next_offset: int | None = None
    diff: dict | None = None
    evidence: ActionEvidence | None = None


def native_failure(message: str, *, uncertain: bool = False) -> NativeToolResult:
    return NativeToolResult(None, message, error=message, uncertain=uncertain)


@dataclass(frozen=True)
class NativeExecution:
    deadline: float
    cancelled: threading.Event
    guard: Callable[[], None] | None

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if self.cancelled.is_set() or remaining <= 0:
            raise NativeBudgetExpired
        return remaining

    def check(self) -> None:
        self.remaining()
        if self.guard is not None:
            self.guard()
        self.remaining()


class NativeBudgetExpired(Exception):
    """The budget expired before a new operation or while reading."""


native_execution: ContextVar[NativeExecution | None] = ContextVar("native_execution", default=None)


def check_native_budget() -> None:
    execution = native_execution.get()
    if execution is not None:
        execution.remaining()


def check_native_guard() -> None:
    execution = native_execution.get()
    if execution is not None:
        execution.check()


class _NativeTool(StructuredTool):
    _implementation: Callable[..., NativeToolResult] | None = PrivateAttr(default=None)


def native_tool(implementation: Callable[..., NativeToolResult]) -> StructuredTool:
    """Register one implementation and project its legacy display through LangChain."""
    is_write = implementation.__name__ == "write_file"
    is_shell = implementation.__name__ == "bash"

    @wraps(implementation)
    def display(*args: Any, **kwargs: Any) -> str | tuple[str, ActionEvidence | None]:
        # An ordinary nested invocation must not inherit another tool's native budget.
        token = native_execution.set(None)
        try:
            result = implementation(*args, **kwargs)
            if is_write:
                return result.display, result.evidence or UNKNOWN
            if is_shell:
                return result.display, result.evidence
            return result.display
        finally:
            native_execution.reset(token)

    registered = _NativeTool.from_function(
        display, response_format="content_and_artifact" if is_write or is_shell else "content"
    )
    registered._implementation = implementation
    return registered


def native_supported(tool: object) -> bool:
    return (
        isinstance(tool, _NativeTool)
        and tool._implementation is not None
        and tool.name == tool._implementation.__name__
        and getattr(tool.func, "__wrapped__", None) is tool._implementation
    )


async def invoke_native(
    tool: object,
    args: dict,
    timeout_s: float,
    *,
    guard: Callable[[], None] | None = None,
) -> NativeToolResult:
    if not isinstance(tool, _NativeTool) or not native_supported(tool):
        return native_failure("[error] tool is not a registered native tool")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        return native_failure("[error] native tool budget exhausted")
    schema = tool.get_input_schema()
    if not isinstance(args, dict) or args.keys() - schema.model_fields.keys():
        return native_failure("[error] unexpected native tool arguments")
    try:
        parsed = schema.model_validate(args, strict=True)
    except ValidationError as exc:
        # Validation inputs may contain the entire command or write content.
        problems = ", ".join(
            f"{'.'.join(map(str, issue['loc']))}: {issue['type']}"
            for issue in exc.errors(include_input=False, include_url=False)
        )
        return native_failure(f"[error] invalid native tool arguments: {problems}")
    implementation = tool._implementation
    assert implementation is not None
    execution = NativeExecution(time.monotonic() + timeout_s, threading.Event(), guard)

    def run() -> NativeToolResult:
        token = native_execution.set(execution)
        try:
            return implementation(**{name: getattr(parsed, name) for name in schema.model_fields})
        except NativeBudgetExpired:
            return native_failure("[error] native tool budget exhausted")
        finally:
            native_execution.reset(token)

    worker = asyncio.create_task(asyncio.to_thread(run))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        execution.cancelled.set()
        # Cancellation is reported only after the managed shell has stopped or a
        # write already past the final guard has finished.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise
