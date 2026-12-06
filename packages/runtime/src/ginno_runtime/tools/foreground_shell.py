"""Bounded foreground shell supervision, shared by both tool entry points."""

from __future__ import annotations

import codecs
import io
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event
from typing import BinaryIO

_POLL_S = 0.05
_RECOVERY_S = 1.0


@dataclass(frozen=True)
class ShellCompletion:
    exit_code: int | None
    timed_out: bool
    uncertain: bool
    cancelled: bool = False


def _kill_group(proc: subprocess.Popen[bytes]) -> bool:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        # Try to reap our own process even when the group couldn't be stopped.
        try:
            proc.kill()
        except OSError:
            pass
        return False
    return True


def collect_foreground(
    proc: subprocess.Popen[bytes],
    stdout: Callable[[str], None],
    stderr: Callable[[str], None],
    deadline: float,
    cancelled: Event | None,
) -> ShellCompletion:
    """Drain bytes ready on either pipe, including a short write before timeout."""
    assert proc.stdout is not None and proc.stderr is not None
    streams = ((proc.stdout, stdout), (proc.stderr, stderr))
    cleanup_deadline: float | None = None
    timed_out = False
    group_stopped = True
    interrupted = False
    try:
        with selectors.DefaultSelector() as selector:
            for pipe, sink in streams:
                decoder = io.IncrementalNewlineDecoder(
                    codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True
                )
                selector.register(pipe, selectors.EVENT_READ, (decoder, sink))
            while True:
                now = time.monotonic()
                if cleanup_deadline is None:
                    stopping = cancelled is not None and cancelled.is_set()
                    if stopping or now >= deadline:
                        timed_out = not stopping
                        interrupted = stopping
                        group_stopped = _kill_group(proc)
                        cleanup_deadline = now + _RECOVERY_S
                # Keep the leader's PID reserved while descendants still hold
                # pipes, so a timeout cannot signal a recycled process group.
                if not selector.get_map() and (rc := proc.poll()) is not None:
                    return ShellCompletion(rc, timed_out, not group_stopped, interrupted)
                remaining = (cleanup_deadline or deadline) - now
                if remaining <= 0:
                    # A process outside the managed group can hold an inherited
                    # pipe open. Stop reading and report the unconfirmed result.
                    for key in selector.get_map().values():
                        decoder, sink = key.data
                        sink(decoder.decode(b"", final=True))
                    return ShellCompletion(proc.poll(), timed_out, uncertain=True, cancelled=interrupted)
                for key, _ in selector.select(min(_POLL_S, remaining)):
                    pipe: BinaryIO = key.fileobj
                    decoder, sink = key.data
                    data = os.read(key.fd, 8192)
                    sink(decoder.decode(data, final=not data))
                    if not data:
                        selector.unregister(pipe)
    except BaseException:
        _kill_group(proc)
        try:
            proc.wait(timeout=_RECOVERY_S)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        for pipe, _ in streams:
            pipe.close()
