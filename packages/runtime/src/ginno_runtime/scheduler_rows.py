"""调度执行记录行的构造 / 错过记账 / 失败分类（scheduler.py 拆出的纯搬移）。

scheduler 继续 re-export 这些符号，外部调用方零改动。
"""

from __future__ import annotations

from . import schedule_store as store
from .i18n import _
from .lang import t
from .scheduler_events import schedule_events


def _run_row(task: dict, run_id: str, trigger: str, scheduled_at: float, started: float) -> dict:
    target = task.get("target") or {}
    return {
        "run_id": run_id,
        "task_id": task.get("id"),
        "task_name": task.get("name") or "",  # 任务名冗余，任务删除后仍可读（§4.2）
        "target_type": target.get("type"),
        "trigger": trigger,
        "status": "running",
        "scheduled_at": scheduled_at,
        "started_at": started,
        "finished_at": None,
        "session_id": None,
        "workflow_id": target.get("workflow_id"),
        "workflow_run_id": None,
        "summary": None,
        "error": None,
        "error_kind": None,
        "error_hint": None,
        "input_tokens": None,
        "output_tokens": None,
    }


def is_scheduled_trigger(trigger: str) -> bool:
    """触发是否属于「按计划」生命周期（schedule 到点 / catch_up 补跑）。

    manual（立即执行）不算：手动跑成功不能冒充按计划完成——once 任务的
    Done 判定、任务卡的 last_scheduled 都以此分流（schedule-integrity）。
    """
    return trigger in ("schedule", "catch_up")


def _last_run_meta(run_id: str, status: str, started: float | None, finished: float | None, trigger: str) -> dict:
    """任务级执行结果冗余（last_run / last_scheduled 共用形状）。"""
    return {
        "run_id": run_id,
        "status": status,
        "started": started,
        "finished": finished,
        "trigger": trigger,
    }



def _record_missed(
    task: dict, point: float, *, status: str = "missed", summary: str | None = None
) -> None:
    row = _run_row(task, store.new_run_id(), "schedule", point, point)
    row["status"] = status
    row["finished_at"] = point
    row["summary"] = summary or _("schedule.missed")
    store.record_run(row)
    # missed / caught_up 是按计划生命周期的真实事件（schedule-integrity）：
    # once 任务错过被自动停用后，任务卡靠 last_scheduled.status="missed" 显示
    # 「计划点已错过」，而不是从 enabled 误推出「已完成」。
    if task.get("id"):
        store.patch_task(task["id"], {
            "last_scheduled": _last_run_meta(row["run_id"], status, point, point, "schedule"),
        })
    schedule_events().emit("missed" if status == "missed" else "run_finished", {"run": row, "task_id": task.get("id")})


# Human-readable failure classes shown on the run row (P0-1). The raw
# ``error`` string stays for debugging; ``error_kind``/``error_hint`` let the
# UI explain "why did yesterday not run" without parsing provider tracebacks.
_ERROR_KINDS: list[tuple[str, tuple[str, ...], str, str]] = [
    (
        "runtime_stale",
        ("decompress", "zlib", "incorrect header check", "unknown compression method"),
        "Runtime was replaced while running",
        "运行时在运行中被替换（重建 App 后未重启），重启 Ginno 即可恢复",
    ),
    (
        "auth",
        ("401", "AuthenticationError", "Invalid API-key", "Unauthorized", "invalid_api_key"),
        "Provider rejected the API key",
        "模型密钥无效或被拒：检查 设置 → 模型 API",
    ),
    (
        "rate_limit",
        ("429", "rate limit", "RateLimit"),
        "Provider rate limit",
        "供应商限流，稍后会自动重试下一次计划",
    ),
    (
        "content_policy",
        ("data_inspection_failed", "inappropriate content", "内容审核"),
        "Blocked by provider content policy",
        "供应商内容审核拦截：可换模型或调整任务提示词",
    ),
    (
        "stall",
        ("stall", "no chunk"),
        "Model stopped responding",
        "模型长时间无响应（流式超时）",
    ),
    (
        "interrupted",
        ("interrupted",),
        "Run was interrupted",
        "运行被中断（手动停止或应用退出）",
    ),
    (
        "network",
        ("ConnectError", "Connection", "timed out", "Timeout", "getaddrinfo"),
        "Network error",
        "网络异常：检查代理/网络后手动重跑",
    ),
]


def classify_run_error(message: str) -> tuple[str, str]:
    """``error`` string → ``(kind, human-readable hint)``."""
    text = str(message or "")
    for kind, needles, en_hint, zh_hint in _ERROR_KINDS:
        if any(n.lower() in text.lower() for n in needles):
            return kind, t(en_hint, zh_hint)
    return "unknown", t("Run failed: check the log for details", "运行失败：详见日志")
