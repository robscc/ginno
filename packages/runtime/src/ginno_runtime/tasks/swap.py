"""Local shell handoff during a desktop dev-swap (macOS/Linux).

The wrapper keeps the FIFO open across the gap between readers. A full FIFO
applies backpressure, so no unbounded temporary log or second spool is needed.
The watchdog allows a bounded transfer, then follows the new runtime PID.
"""

from __future__ import annotations

import os
import stat
import subprocess
import time
import uuid
from pathlib import Path

from .. import paths
from . import store


def requested() -> bool:
    marker = paths.home() / "dev-override" / "task-handoff.pid"
    try:
        return 0 <= time.time() - marker.stat().st_mtime < 30 and marker.read_text() == str(
            os.getpid()
        )
    except (OSError, UnicodeError):
        return False


# $0 is a unique wrapper identity. The actual command still runs via the user's
# login shell. Keep the wrapper alive after exit until the new reader attaches.
_WRAPPER = r"""
root=$1
detached=$2
shift 2
leader=$$
(
    exec >/dev/null 2>&1
    left=90
    while kill -0 "$leader" 2>/dev/null; do
        IFS= read -r owner < "$root/owner" || break
        if [ "$owner" = swap ]; then
            left=$((left - 1))
            [ "$left" -gt 0 ] || break
        else
            [ "$detached" = 1 ] || kill -0 "$owner" 2>/dev/null || break
            left=90
        fi
        sleep 1
    done
    kill -0 "$leader" 2>/dev/null || exit 0
    trap '' TERM
    kill -TERM -"$leader" 2>/dev/null
    sleep 2
    kill -KILL -"$leader" 2>/dev/null
) &
trap : TERM
"$@" > "$root/stream" 2>&1
rc=$?
printf '%s\n' "$rc" > "$root/exit_code.tmp" && /bin/mv "$root/exit_code.tmp" "$root/exit_code"
while IFS= read -r owner < "$root/owner" && [ "$owner" = swap ]; do sleep 0.1; done
exit "$rc"
"""


def set_owner(root: Path, owner: str) -> None:
    tmp = root / "owner.tmp"
    tmp.write_text(owner + "\n")
    tmp.replace(root / "owner")


def spawn(record: dict, argv: list[str], **kwargs) -> subprocess.Popen:
    root = store.task_dir(record["id"])
    pipe = root / "stream"
    os.mkfifo(pipe, 0o600)
    set_owner(root, str(os.getpid()))
    record["swap_token"] = "ginno-bg-" + uuid.uuid4().hex
    # Hold the read end before Popen so even a very short command can exit.
    fd = os.open(pipe, os.O_RDWR)
    try:
        kwargs.update(stdout=fd, stdin=subprocess.DEVNULL)
        detached = "1" if record.get("detached") else "0"
        reader = open(pipe, "rb", buffering=0)
        try:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", _WRAPPER, record["swap_token"], str(root), detached, *argv],
                **kwargs,
            )
        except BaseException:
            reader.close()
            raise
        proc.stdout = reader
        return proc
    finally:
        os.close(fd)


def owns_group(record: dict) -> bool:
    """Never signal a reused PID on the strength of the persisted number alone."""
    pid = record.get("pid")
    token = record.get("swap_token")
    if (
        not isinstance(pid, int)
        or not 1 < pid <= 2**31 - 1
        or not isinstance(token, str)
        or not token.startswith("ginno-bg-")
    ):
        return False
    try:
        if os.getpgid(pid) != pid:
            return False
        result = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, timeout=1
        )
        return result.returncode == 0 and token.encode() in result.stdout.split()
    except (OSError, OverflowError, subprocess.TimeoutExpired, UnicodeError):
        return False


def attach(record: dict):
    root = store.task_dir(record["id"])
    if not owns_group(record):
        return None
    fd = os.open(root / "stream", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise OSError("expected task FIFO")
        os.set_blocking(fd, True)
        set_owner(root, str(os.getpid()))
        return os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise
