#!/usr/bin/env python3
"""Filter noisy build output while tolerating a slow / non-blocking stdout.

Why this exists: the release workflow's macOS runner routes build output
through a log pipe. During PyInstaller's late `Executing: strip -S ...` burst
the pipe can fill while the runner drains slowly; when the runner leaves stdout
non-blocking, BSD `grep -vE` aborts with `grep: stdout: Resource temporarily
unavailable` (EAGAIN). Under `set -o pipefail` that fails the whole build even
though PyInstaller itself succeeded (v0.8.0 release run 51957290933, attempts
1 and 2 both died at this exact line).

Usage:
    builder 2>&1 | python3 scripts/filter_build_output.py REGEX [REGEX ...]

Drops lines matching any REGEX (same job as the old `grep -vE`), retries
writes on BlockingIOError instead of aborting, and always exits 0 so the
pipeline status reflects the builder under pipefail.
"""
import os
import re
import sys
import time


def keep(line, patterns):
    """True when the line should be printed (matches none of the patterns)."""
    return not any(p.search(line) for p in patterns)


def emit(data, write=os.write, sleep=time.sleep, fd=1):
    """Write all of `data` to `fd`, retrying when the pipe is temporarily full."""
    view = memoryview(data)
    while view:
        try:
            n = write(fd, view)
        except BlockingIOError:
            sleep(0.02)
            continue
        except BrokenPipeError:
            return
        if n <= 0:
            return
        view = view[n:]


def main(argv):
    patterns = [re.compile(p) for p in argv[1:]]
    for raw in sys.stdin.buffer:
        if keep(raw.decode("utf-8", "replace"), patterns):
            emit(raw)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
