"""Private, opt-in macOS window session. Keep the client and callbacks on the host."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import platform
import sys
import tempfile
import threading
import uuid
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

_LIMIT = 2 * 1024 * 1024
_INPUT = threading.Lock()


@contextmanager
def _exclusive_input():
    if not _INPUT.acquire(blocking=False):
        raise Denied("INPUT_BUSY")
    try:
        yield
    finally:
        _INPUT.release()


class Denied(RuntimeError):
    pass


class _Rejected(Denied):
    """A correlated pre-dispatch denial from the helper."""


@dataclass(frozen=True)
class Window:
    generation: str
    bundle: str
    signer: str
    cdhash: str
    pid: str
    birth: str
    bounds: tuple[float, ...]

    @classmethod
    def parse(cls, data: dict) -> Window:
        return cls(generation=data["generation"], bounds=tuple(data["bounds"]), **data["app"])


@dataclass(frozen=True)
class Prepare:
    window: Window
    op: str
    ref: str
    ticket: str


@dataclass(frozen=True)
class Receipt:
    ticket: str
    status: str  # dispatched | cancelled | unknown (never replay)


class _Transport(Protocol):
    pid: int

    async def exchange(self, frame: bytes) -> bytes: ...
    async def close(self) -> None: ...


async def _verify(bundle: Path, identifier: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/codesign",
        "--verify",
        "--strict",
        "-R",
        f'=identifier "{identifier}"',
        str(bundle),
        env={"PATH": "/usr/bin:/bin"},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        if await proc.wait():
            raise Denied("INVALID_SIGNATURE")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def _leaf(bundle: Path) -> bytes:
    # Same test as the Swift helper, before attempting to start it or query TCC.
    with tempfile.TemporaryDirectory() as folder:
        prefix = Path(folder) / "leaf"
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/codesign",
            "-d",
            f"--extract-certificates={prefix}",
            str(bundle),
            env={"PATH": "/usr/bin:/bin"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            if await proc.wait() == 0 and Path(f"{prefix}0").is_file():
                return Path(f"{prefix}0").read_bytes()
            raise Denied("SIGNATURE_UNSUPPORTED")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


def _process_path(pid: int) -> Path:
    buf = ctypes.create_string_buffer(4096)
    if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf)) <= 0:
        raise Denied("STALE_PROCESS")
    return Path(buf.value.decode())


class _Pipe:
    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc
        self.pid = proc.pid
        self._reading = asyncio.Lock()

    @classmethod
    async def launch(cls) -> _Pipe:
        if sys.platform != "darwin" or tuple(map(int, platform.mac_ver()[0].split(".")[:2])) < (
            14,
            2,
        ):
            raise Denied("UNSUPPORTED")

        exe = _process_path(os.getpid()).resolve(strict=True)
        root = exe.parent
        if len(root.parents) < 4:
            raise Denied("UNTRUSTED_PATH")
        outer = root.parents[3]
        helper = root / "GinnoAX.app"
        binary = helper / "Contents/MacOS/GinnoAX"
        if (
            not getattr(sys, "frozen", False)
            or outer.suffix != ".app"
            or exe != outer / "Contents/Resources/resources/runtime/ginno-runtime"
            or binary.resolve() != binary
        ):
            raise Denied("UNTRUSTED_PATH")
        if not binary.is_file():
            raise Denied("NOT_INSTALLED")
        await _verify(outer, "io.ginno.desktop")
        await _verify(helper, "io.ginno.desktop.ax")
        leaf = await _leaf(outer)
        if not leaf or leaf != await _leaf(helper):
            raise Denied("SIGNATURE_UNSUPPORTED")
        pipe = cls(
            await asyncio.create_subprocess_exec(
                str(binary),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_LIMIT,
                cwd="/",
                env={"PATH": "/usr/bin:/bin"},
            )
        )
        try:
            if _process_path(pipe.pid) != binary:
                raise Denied("STALE_PROCESS")
            await _verify(helper, "io.ginno.desktop.ax")
            return pipe
        except BaseException:
            await pipe.close()
            raise

    async def exchange(self, frame: bytes) -> bytes:
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(frame)
        await self.proc.stdin.drain()
        async with self._reading:
            return await self.proc.stdout.readuntil(b"\n")

    async def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        if self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        # A paused StreamReader (oversize reply) can otherwise keep wait() pending.
        if self.proc.stdout:
            async with self._reading:
                while await self.proc.stdout.read(65536):
                    pass
        await self.proc.wait()


class NativeClient:
    """One owner per session. A transport error permanently closes this instance."""

    def __init__(self, *, enabled: bool = False):
        self._enabled = enabled
        self._pipe: _Transport | None = None
        self._lock = asyncio.Lock()
        self._choices: tuple[Window, ...] = ()
        self._window: Window | None = None
        self._allowed: Callable[[Window, frozenset[str]], bool] | None = None
        self._scopes: frozenset[str] = frozenset()

    async def close(self) -> None:
        self._enabled = False
        self._window = self._allowed = None
        self._choices = ()
        pipe, self._pipe = self._pipe, None
        if pipe:
            await asyncio.shield(pipe.close())

    async def __aenter__(self) -> NativeClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def _call(self, method: str, **params: Any) -> dict:
        if not self._enabled:
            raise Denied("DISABLED")
        key = str(uuid.uuid4())
        frame = (
            json.dumps(
                dict(id=key, method=method, **params), ensure_ascii=False, allow_nan=False
            ).encode()
            + b"\n"
        )
        if len(frame) > 8192:
            raise Denied("FRAME_LIMIT")
        try:
            if not self._pipe:
                self._pipe = await asyncio.wait_for(_Pipe.launch(), 30)
                if not self._enabled:
                    raise Denied("CLOSED")
            pipe = self._pipe
            raw = await asyncio.wait_for(pipe.exchange(frame), 5)
            if len(raw) > _LIMIT or not raw.endswith(b"\n"):
                raise Denied("BAD_FRAME")
            reply = json.loads(raw)
            if (
                not self._enabled
                or reply.get("id") != key
                or reply.get("pid") != pipe.pid
                or ("result" in reply) == ("error" in reply)
            ):
                raise Denied("BAD_REPLY")
            if "error" in reply:
                if not isinstance(reply["error"], str):
                    raise Denied("BAD_REPLY")
                raise _Rejected(reply["error"])
            if not isinstance(reply["result"], dict):
                raise Denied("BAD_REPLY")
            return reply["result"]
        except BaseException as exc:
            await self.close()
            if isinstance(exc, Exception) and not isinstance(exc, Denied):
                raise Denied("IPC_FAILED") from None
            raise

    async def release(self) -> None:
        """Discard a selection while retaining the already authenticated pipe."""
        async with self._lock:
            self._window = self._allowed = None
            self._choices = ()
            if self._pipe:
                await self._call("release")

    async def preflight(self) -> dict:
        async with self._lock:
            return await self._call("preflight")

    async def select(self, pid: int | None) -> tuple[Window, ...]:
        async with self._lock:
            self._window = self._allowed = None
            self._choices = ()
            data = await self._call("select", pid=pid)
            self._choices = tuple(Window.parse(w) for w in data["windows"])
            return self._choices

    async def authorize(
        self,
        window: Window,
        scopes: frozenset[str],
        *,
        allowed: Callable[[Window, frozenset[str]], bool],
    ) -> None:
        async with self._lock:
            scopes = frozenset(scopes)
            if (
                window not in self._choices
                or "observe" not in scopes
                or not scopes <= {"observe", "act", "fill", "capture"}
                or allowed(window, scopes) is not True
            ):
                raise Denied("NO_GRANT")
            result = await self._call(
                "authorize", generation=window.generation, scopes=sorted(scopes)
            )
            if Window.parse(result) != window:
                await self.close()
                raise Denied("STALE_APP")
            self._choices = ()
            self._window, self._scopes, self._allowed = window, scopes, allowed
            self._require("observe")

    def _require(self, scope: str) -> Window:
        w = self._window
        if (
            not w
            or scope not in self._scopes
            or not self._allowed
            or self._allowed(w, self._scopes) is not True
        ):
            raise Denied("NO_GRANT")
        return w

    async def _read(self, method: str) -> dict:
        async with self._lock:
            w = self._require(method)
            data = await self._call(method, generation=w.generation)
            self._require(method)
            return data

    async def observe(self) -> dict:
        return await self._read("observe")

    async def capture(self) -> dict:
        return await self._read("capture")

    async def act(
        self,
        op: str,
        ref: str,
        *,
        prepare: Callable[[Prepare], Awaitable[bool]],
        text: str | None = None,
    ) -> Receipt:
        async with self._lock:
            with _exclusive_input():
                scope = "fill" if op == "fill" else "act"
                w = self._require(scope)
                if op not in {"fill", "invoke", "click", "up", "down"} or (text is not None) != (
                    op == "fill"
                ):
                    raise Denied("BAD_ACTION")
                if text is not None and not 1 <= len(text.encode()) <= 512:
                    raise Denied("FIELD_BLOCKED")
                data = await self._call(
                    "prepare", generation=w.generation, action=dict(op=op, ref=ref, text=text)
                )
                try:
                    ticket = data["ticket"]
                    if (
                        not isinstance(ticket, str)
                        or not ticket
                        or data["op"] != op
                        or data["ref"] != ref
                    ):
                        raise Denied("BAD_PREPARE")
                    approved = await asyncio.wait_for(prepare(Prepare(w, op, ref, ticket)), 1.8)
                    if approved is not True:
                        await self._call("cancel")
                        return Receipt(ticket, "cancelled")
                    self._require(scope)
                except BaseException:
                    await self.close()
                    raise
                try:
                    result = await self._call("dispatch", generation=w.generation, ticket=ticket)
                    if result == {"ticket": ticket, "status": "dispatched"}:
                        return Receipt(ticket, "dispatched")
                except _Rejected:
                    raise
                except Denied:
                    pass
                await self.close()
                return Receipt(ticket, "unknown")
