"""调度事件总线（WS /api/ws/schedule 的推送半边；模式同 connectors/events.py）。

从 scheduler.py 拆出（纯搬移）：scheduler 继续 re-export Listener /
ScheduleEvents / schedule_events，外部调用方零改动。
"""

from __future__ import annotations

import threading
from collections.abc import Callable


Listener = Callable[[str, dict], None]


class ScheduleEvents:
    def __init__(self) -> None:
        self._listeners: list[Listener] = []
        self._lock = threading.Lock()

    def subscribe(self, fn: Listener) -> None:
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def unsubscribe(self, fn: Listener) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def emit(self, type_: str, data: dict | None = None) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(type_, data or {})
            except Exception:  # noqa: BLE001 — 坏监听者不拖垮调度
                pass


_events: ScheduleEvents | None = None


def schedule_events() -> ScheduleEvents:
    global _events
    if _events is None:
        _events = ScheduleEvents()
    return _events
