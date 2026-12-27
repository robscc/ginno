"""夜间记忆蒸馏（dream）的执行体；10 分钟节流壳留在 scheduler.py。

从 scheduler.py 的 ``_maybe_nightly_dream`` 拆出（纯搬移），行为不变。
"""

from __future__ import annotations

import asyncio
import logging
import time

from . import server_shared as shared

_log = logging.getLogger("ginno.schedule")


async def nightly_dream_run(now: float) -> None:
    """执行一次夜间记忆蒸馏（调用方已完成节流与单飞判定）。"""
    try:
        from ginno_runtime import jsonx as json

        from . import paths
        from .knowledge.config import load_knowledge_config

        cfg = load_knowledge_config()
        if not (cfg.dream_nightly and cfg.auto_summarize):
            return
        try:
            hh, mm = (int(x) for x in (cfg.dream_at or "03:00").split(":")[:2])
        except (TypeError, ValueError):
            hh, mm = 3, 0
        lt = time.localtime(now)
        if (lt.tm_hour, lt.tm_min) < (hh, mm):
            return  # window has not opened yet today
        today = time.strftime("%Y-%m-%d", lt)
        state_path = paths.home() / "memory" / "dream-state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            state = {}
        if isinstance(state, dict) and state.get("last_run") == today:
            return

        from .memory import auto_apply_draft, create_draft, has_draft, pool_count

        if has_draft():
            if not cfg.dream_auto_apply:
                return  # a review is pending; leave the rest of the day open
            # Unattended mode: apply the leftover draft instead of blocking.
            apply_r = auto_apply_draft(reason="schedule_pending")
            _log.info(
                "nightly_dream_auto_apply_leftover ok=%s err=%s",
                apply_r.get("ok"), apply_r.get("error", ""),
            )
            if apply_r.get("ok"):
                await shared._push_global_event("memory.changed", {"draft": False})
            if not apply_r.get("ok") and apply_r.get("error") not in {"no_draft"}:
                return  # memory_changed etc: leave for tomorrow, don't distill on top
        if pool_count() < int(cfg.pool_flush_threshold or 30):
            return
        result = await create_draft(trigger="schedule")
        if result.get("ok") and not result.get("draft_exists"):
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps({"last_run": today, "draft_id": result.get("id")}, ensure_ascii=False),
                encoding="utf-8",
            )
            if cfg.dream_auto_apply:
                apply_r = auto_apply_draft(
                    str(result.get("id") or ""), reason="schedule"
                )
                _log.info(
                    "nightly_dream_auto_apply ok=%s err=%s backup=%s",
                    apply_r.get("ok"), apply_r.get("error", ""), apply_r.get("backup", ""),
                )
                if apply_r.get("ok"):
                    await shared._push_global_event("memory.changed", {"draft": False})
            elif result.get("draft"):
                await shared._push_global_event("memory.changed", {"draft": True})
            _log.info("nightly_dream_done draft=%s pool=%s", result.get("id"), result.get("pool_entries"))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — never break the scheduler loop
        _log.exception("nightly_dream_failed")
