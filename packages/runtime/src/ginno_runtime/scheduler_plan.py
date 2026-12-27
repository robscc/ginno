"""定时计划的时间计算（next_run / planned_points）与错过链对账（missed / catch_up）。

从 scheduler.py 拆出（纯搬移）：scheduler 继续 re-export 这些符号，
外部调用方零改动。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from . import schedule_store as store
from .lang import t
from .schedule_store import MIN_INTERVAL_MIN
from .scheduler_rows import _record_missed

GRACE_S = 60.0  # 延迟 ≤60s 仍触发；超过即记 missed（§3.7）


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _parse_hhmm(s: str) -> tuple[int, int]:
    h, m = str(s).split(":")
    return int(h), int(m)


def _wall_ts(dt: datetime, tz) -> float:
    """本地墙上时间（naive）→ epoch。``tz`` 显式挂回再换算，DST 缺失时间
    （春季前拨的 02:xx）由 PEP 495 fold=0 语义顺延到存在的本地时间。"""
    return dt.replace(tzinfo=tz).timestamp()


def next_run_ts(schedule: dict, now: float | None = None, tz=None) -> float | None:
    """一种计划的下一个触发点（epoch 秒）；无未来点返回 None（once 已过）。

    ``now``/``tz`` 可注入供测试：``tz`` 传 ``zoneinfo.ZoneInfo(...)`` 即可模拟
    DST 切换（默认取系统本地时区）。daily/weekly/once 走本地日历语义——
    「每天 09:30」永远落在当地日历的 09:30，而不是固定 24h 间隔。
    """
    sch = schedule or {}
    kind = sch.get("kind")
    tz = tz or _local_tz()
    now_dt = datetime.fromtimestamp(time.time() if now is None else now, tz).replace(tzinfo=None)
    if kind == "interval":
        # interval 走 epoch 网格（无日历语义）；带 from_point 的锚定版见 compute_next
        minutes = max(MIN_INTERVAL_MIN, int(sch.get("minutes") or MIN_INTERVAL_MIN))
        base = time.time() if now is None else float(now)
        return base + minutes * 60
    if kind == "daily":
        h, m = _parse_hhmm(sch.get("at") or "00:00")
        cand = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
        if cand <= now_dt:
            cand += timedelta(days=1)
        return _wall_ts(cand, tz)
    if kind == "weekly":
        h, m = _parse_hhmm(sch.get("at") or "00:00")
        cand = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
        # 契约：0=周日（§4.1）；weekdays 多选优先，回落旧单值 weekday
        targets = store.weekly_py_weekdays(sch)
        # 先对齐到目标时刻，再前进到目标星期；<= 判断保证「严格未来」
        while cand <= now_dt or cand.weekday() not in targets:
            cand += timedelta(days=1)
        return _wall_ts(cand, tz)
    if kind == "once":
        try:
            cand = datetime.fromisoformat(str(sch.get("at") or ""))
        except ValueError:
            return None
        if cand <= now_dt:
            return None
        return _wall_ts(cand, tz)
    return None


def _next_interval_point(sch: dict, now: float, from_point: float | None) -> float:
    """interval 计划的下一个点：锚定在上一计划点（保持网格）。不做 now 之上的
    跨步——追赶语义由 :func:`_skip_missed` 逐点记账。"""
    minutes = max(MIN_INTERVAL_MIN, int(sch.get("minutes") or MIN_INTERVAL_MIN))
    return (from_point if from_point else now) + minutes * 60


def compute_next(task: dict, now: float, *, from_point: float | None = None) -> float | None:
    """重算任务的 next_run_at。interval 从 ``from_point``（上次计划点）锚定
    网格；其余类型从本地日历取「严格未来」的点。"""
    sch = task.get("schedule") or {}
    if sch.get("kind") == "interval":
        return _next_interval_point(sch, now, from_point)
    return next_run_ts(sch, now=now)


def ensure_next_run(task: dict) -> float | None:
    """任务缺 next_run_at（新建/老数据）时补算并持久化。"""
    if task.get("next_run_at"):
        return task["next_run_at"]
    nxt = compute_next(task, time.time())
    if nxt is not None:
        store.patch_task(task["id"], {"next_run_at": nxt})
    return nxt


def _step_point(task: dict, now: float, point: float) -> float | None:
    """missed 链的一步。interval 沿网格 +step（可能仍 ≤ now，由链循环逐点记账）；
    日历类从 ``point`` 取其后严格未来的下一个日历点——多日停机时每个错过的
    计划点各记一条 missed（§3.7），而不是跳到 now 之后的唯一点只记一条。"""
    sch = task.get("schedule") or {}
    if sch.get("kind") == "interval":
        minutes = max(MIN_INTERVAL_MIN, int(sch.get("minutes") or MIN_INTERVAL_MIN))
        return point + minutes * 60
    return compute_next(task, point + 1e-6)


def _skip_missed(task: dict, point: float) -> float | None:
    """从 ``point`` 起把 GRACE 之外的每个错过计划点记一条 missed（§10 决议 1），
    返回第一个未错过的计划点（interval 可能在 GRACE 窗口内或未来；once/日历类
    无未来点时为 None）。"""
    now = time.time()
    future: float | None = point
    while future is not None and now - future > GRACE_S:
        _record_missed(task, future)
        future = _step_point(task, now, future)
    return future


def _consume_missed(task: dict, point: float) -> tuple[float | None, float | None]:
    """对账错过链，并把「值得补跑」的一个计划点交回调用方（SCHED-01）。

    missed 的语义在 2026-10-24 修订：**最近的**错过点若仍在补跑窗口内
    （``catch_up_window_minutes``，默认 6h，可配 ``catch_up_enabled:false``
    关闭），就真正补跑一次而不是只记账；更早的错过点照旧各记一条 missed。
    返回 ``(future, catch_up_point)``。
    """
    now = time.time()
    points: list[float] = []
    future: float | None = point
    while future is not None and now - future > GRACE_S:
        points.append(future)
        future = _step_point(task, now, future)
    catch: float | None = None
    try:
        cfg = store.load_config()
    except Exception:  # noqa: BLE001 — 配置坏掉按默认补跑
        cfg = {}
    if points and cfg.get("catch_up_enabled", True):
        try:
            window = float(cfg.get("catch_up_window_minutes") or 720) * 60
        except (TypeError, ValueError):
            window = 12 * 3600
        if now - points[-1] <= window:
            catch = points.pop()
    for p in points:
        _record_missed(task, p)
    if catch is not None:
        # Visible in the run history instead of silently vanishing: the point
        # was missed, but it is being executed right now.
        _record_missed(
            task,
            catch,
            status="caught_up",
            summary=t(
                "Missed while the app was off — catching up now",
                "错过（应用未运行）— 正在自动补跑",
            ),
        )
    return future, catch


def _advance_next(task: dict, from_point: float) -> None:
    """调度触发后推进 next_run_at 并持久化（manual 触发不动计划）。执行期间
    错过的中间点同样逐条补记 missed（与 _tick 对账同语义）。

    必须先【无条件步进过】刚触发的 ``from_point`` 再交给 _skip_missed：刚触发
    的点距 now 只有几秒，GRACE 循环不会跳过它——直接 _skip_missed 会把
    next_run_at 原样写回这个已过去的点，随后每个 tick 都再触发一次（run 未
    结束 → skipped_overlap；结束/出错 → 重复真跑），GRACE 过后再给这个实际
    已执行过的点补一条幽灵 missed（2026-10-07/08/09 每天「三个 run」的根因，
    10-06 的跨进程租约修的是另一个方向，没治住这条）。"""
    future = _step_point(task, time.time(), from_point)
    future = _skip_missed(task, future) if future is not None else None
    if sch_kind(task) == "once" and future is None:
        # 单次任务到点执行完自动暂停（§3.2）
        store.patch_task(task["id"], {"next_run_at": None, "enabled": False})
    else:
        store.patch_task(task["id"], {"next_run_at": future})


def sch_kind(task: dict) -> str:
    return (task.get("schedule") or {}).get("kind") or ""


# --------------------------------------------------------------------------- #
# 时间条：当天剩余计划点（§5.1 timeline）
# --------------------------------------------------------------------------- #
def planned_points(task: dict, day: str, now: float | None = None) -> list[float]:
    """某任务在 ``day``（YYYY-MM-DD）内、now 之后的计划点（epoch 秒）。
    interval 从 next_run_at 起按网格步进；其余类型算该日历日的唯一点。"""
    now = time.time() if now is None else now
    sch = task.get("schedule") or {}
    kind = sch.get("kind")
    tz = _local_tz()
    day_dt = datetime.strptime(day, "%Y-%m-%d")
    out: list[float] = []
    if kind == "interval":
        step = max(MIN_INTERVAL_MIN, int(sch.get("minutes") or MIN_INTERVAL_MIN)) * 60
        pt = task.get("next_run_at") or (now if task.get("enabled") else None)
        if pt is None:
            return []
        pt = float(pt)
        eod = _wall_ts(day_dt + timedelta(days=1), tz)
        while pt < now:
            pt += step
        while pt < eod:
            out.append(pt)
            pt += step
        return out
    if kind == "once":
        try:
            cand = datetime.fromisoformat(str(sch.get("at") or ""))
        except ValueError:
            return []
        if cand.strftime("%Y-%m-%d") != day:
            return []
        ts = _wall_ts(cand, tz)
        return [ts] if ts >= now else []
    if kind in ("daily", "weekly"):
        try:
            h, m = _parse_hhmm(sch.get("at") or "00:00")
        except ValueError:
            return []
        cand = day_dt.replace(hour=h, minute=m, second=0, microsecond=0)
        if kind == "weekly" and cand.weekday() not in store.weekly_py_weekdays(sch):
            return []
        ts = _wall_ts(cand, tz)
        return [ts] if ts >= now else []
    return []
