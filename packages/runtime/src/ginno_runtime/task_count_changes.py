"""Coalesce committed task file changes without waiting for the badge reader."""

import threading
from pathlib import Path
from typing import Literal

Source = Literal["plans", "runs", "sessions", "goals", "scheduled"]
_lock = threading.Lock()
_pending: dict[Source, set[Path]] = {}
_LIMIT = 4096
_full = True
_generation = 0


def generation() -> int:
    with _lock:
        return _generation


def changed(source: Source, path: Path) -> None:
    global _generation
    with _lock:
        _generation += 1
        if not _full:
            paths = _pending.setdefault(source, set())
            paths.add(path)
            if len(paths) >= _LIMIT:
                _reset()


def _reset() -> None:
    global _full
    _pending.clear()
    _full = True


def invalidate() -> None:
    global _generation
    with _lock:
        _generation += 1
        _reset()


def take() -> dict[Source, set[Path]] | None:
    """None requests a full refresh. Writes after this point belong to the next read."""
    global _full, _pending
    with _lock:
        batch = None if _full else _pending
        _pending = {}
        _full = False
        return batch


def reconcile_if_clean(version: int) -> None:
    global _generation
    with _lock:
        if version == _generation and not _full and not _pending:
            _generation += 1
            _reset()
