"""Lastwords snapshot store: constants, paths, snapshot assembly, atomic IO.

Split out of ``lastwords.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.lastwords`` so existing callers
and tests keep importing it from there.

The in-process registries that tests monkeypatch through
``ginno_runtime.lastwords`` (``_LAST_WRITE_AT`` / ``_REMOTE_HEADS`` /
``_PENDING_RESUME`` / ``_EFFORT`` / ``_SHUTTING_DOWN``) deliberately stay in
``lastwords.py`` together with their readers.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import paths

_log = logging.getLogger("ginno.turn.lastwords")

# Serialize publication and cleanup with the prepare worker thread.
_WRITE_LOCK = threading.RLock()

# TTL：遗言只在重启后短时间内有意义（更晚的注入用户已无上下文），
# 过期文件在启动扫描时直接清理。按 reason 分级（2026-11-07 首跑质量修）：
# running（WAL 初始态，SIGKILL 残留——见模块尾 SIGTERM 诊断）过期更快，
# 显式优雅关闭（dev-swap/signal）保持 1h。
TTL_S = 3600.0
RUNNING_TTL_S = 900.0

# reason 枚举（设计 §2）：dev-swap | signal | running（P2 WAL）。
REASON_DEV_SWAP = "dev-swap"
REASON_SIGNAL = "signal"
REASON_RUNNING = "running"

# 显式优雅关闭的 reason（prepare API / lifespan 兜底），恢复门槛减半。
EXPLICIT_REASONS = (REASON_DEV_SWAP, REASON_SIGNAL)

# settings.json → devswap.lastwords.mode 的合法值（默认 notify）。
# notify：人工会话挂起待确认，子代理会话仅注入提示。
# auto  ：人工会话**重启后也自动续跑**（2026-11-19 恢复语义，用户配置化
#         opt-in——默认不变，选 auto 即接受自动接着干）；subagent 同。
# off   ：不注入不复跑，仅启动扫描清过期文件。
MODES = ("notify", "auto", "off")
DEFAULT_MODE = "notify"

# 快照正文的截断长度（设计 §2：前 500 字）。
HEAD_CHARS = 500

# 恢复价值门槛（2026-11-07 首跑质量修）：consume 时按快照携带的工作量
# 信号过滤「不值得恢复的 turn」——首跑实况：闲聊感叹（0 工具、几秒时长）
# 被当"待恢复工作"注入，纯噪声。保守取值（宁缺勿滥——长任务/多工具
# turn 必须保留）：工具调用 ≥3 或 turn 时长 ≥120s。settings 可覆盖
# devswap.lastwords.min_effort = {"tool_calls": int, "turn_seconds": float}
# （tool_calls=0 即关闭门槛——所有 turn 都放行）。
DEFAULT_MIN_TOOL_CALLS = 3
DEFAULT_MIN_TURN_S = 120.0

# P2 WAL 工具边界写的节流间隔：同 session 两次写至少间隔这么久
# （turn 启动那次不受限——首轮必须立刻有遗言护体）。
TOOL_WRITE_MIN_INTERVAL_S = 5.0

# Keep startup recovery from flooding the model provider after a restart.
STARTUP_RECOVERY_CONCURRENCY = 2

# 无活跃 turn 时的空标记文件名。下划线开头保证不与 session_id（hex）
# 冲突；消费侧看到即删（无 session 可注入，只为审计留痕）。
_MARKER_NAME = "_marker.json"


def lastwords_dir() -> Path:
    return paths.home() / "lastwords"


def _path(session_id: str) -> Path:
    return lastwords_dir() / f"{session_id}.json"


def mode() -> str:
    """settings.json → devswap.lastwords.mode（缺省/非法回落 notify）。"""
    try:
        raw = json.loads(paths.settings_path().read_text() or "{}")
        m = str(((raw.get("devswap") or {}).get("lastwords") or {}).get("mode") or "")
        return m if m in MODES else DEFAULT_MODE
    except Exception:  # noqa: BLE001 — 设置读取绝不炸调用方
        return DEFAULT_MODE


# --------------------------------------------------------------------------- #
# 快照组装（设计 §2）
# --------------------------------------------------------------------------- #


def _text_of(content: Any) -> str:
    """消息 content（str 或多模态 list）→ 纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
        ]
        return "\n".join(x for x in parts if x)
    return str(content or "")


def _is_injected(m: Any) -> bool:
    """注入消息（task/steer/lastwords/子代理结果带）不作为 user_request 候选。"""
    kw = getattr(m, "additional_kwargs", None) or {}
    return any(
        k in kw
        for k in ("ginno_task_event", "ginno_task_events", "ginno_steer", "ginno_lastwords", "ginno_subagent_result")
    )


def _running_bg_tasks(session_id: str) -> list[str]:
    """该 session 名下 running 态的后台任务 id（重启后 bg_logs 可收割）。"""
    return _bg_tasks_by_status(session_id, running=True)


def _interrupted_bg_tasks(session_id: str) -> list[str]:
    """该 session 名下 **interrupted** 态的后台任务 id（2026-11-16 补）。

    为什么必须收：sidecar 退出会杀掉所有非 detached 子进程，store 把它们
    标为 interrupted（store.py §「app quit」）。**这些恰恰是最该提示用户
    「要不要恢复」的任务**，而原实现只收 running，把它们全过滤了——实测
    索引里 4 个 interrupted（含 SSH 隧道、CI watch）一个都没进遗言带。
    """
    return _bg_tasks_by_status(session_id, running=False)


def _bg_tasks_by_status(session_id: str, *, running: bool) -> list[str]:
    """按状态取该 session 名下的后台任务 id。best effort，异常返回空。"""
    try:
        from .tasks import store as task_store

        want = task_store.STATUS_RUNNING if running else task_store.STATUS_INTERRUPTED
        idx = task_store.read_index()
        return sorted(
            tid
            for tid, rec in idx.items()
            if rec.get("origin_session") == session_id and rec.get("status") == want and rec.get("notify", True)
        )
    except Exception:  # noqa: BLE001 — best effort
        return []


def snapshot_from_messages(
    session_id: str,
    project_slug: str,
    messages: list[Any],
    *,
    reason: str,
    fingerprint_old: str = "",
) -> dict:
    """从线程消息历史组装结构化快照（不调 LLM，设计 §2）。"""
    user_head = ""
    agent_last = ""
    pending_tools: list[str] = []
    for m in reversed(messages):
        if not user_head and getattr(m, "type", None) == "human" and not _is_injected(m):
            user_head = _text_of(getattr(m, "content", ""))[:HEAD_CHARS]
        if not agent_last and getattr(m, "type", None) == "ai":
            agent_last = _text_of(getattr(m, "content", ""))[:HEAD_CHARS]
            pending_tools = [
                str(tc.get("name") or "")
                for tc in (getattr(m, "tool_calls", None) or [])
                if tc.get("name")
            ]
        if user_head and agent_last:
            break
    return {
        "session_id": session_id,
        "project": project_slug,
        "reason": reason,
        "fingerprint_old": fingerprint_old,
        "user_request_head": user_head,
        "last_agent_message": agent_last,
        "running_tools": pending_tools,
        "bg_tasks": _running_bg_tasks(session_id),
        # 被重启杀掉的后台任务（可重跑）——与 running（可收割）语义不同，分开列
        "bg_interrupted": _interrupted_bg_tasks(session_id),
        "ts": int(time.time()),
    }


def _write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_object(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _progress_snapshot(sid: str, effort: dict, reason: str, fingerprint_old: str = "") -> dict:
    progress = effort["progress"]
    return {
        "session_id": sid, "project": progress["project"], "reason": reason,
        "fingerprint_old": fingerprint_old, "ts": int(time.time()),
        "user_request_head": effort["request_head"],
        "last_agent_message": progress["last_agent_message"],
        "running_tools": list(progress["tools"].values()),
        "bg_tasks": _running_bg_tasks(sid), "bg_interrupted": _interrupted_bg_tasks(sid),
    }


def _messages_from_turn(messages: list[Any], turn_id: str, registered_turn_id: str) -> list[Any]:
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if getattr(msg, "type", None) == "human" and getattr(msg, "id", None) in (
            turn_id, registered_turn_id,
        ):
            return messages[i:]
    return []


def _is_task_session(session_id: str) -> bool:
    from .server_shared import _SESSIONS

    return (_SESSIONS.get(session_id) or {}).get("type") == "subagent"
