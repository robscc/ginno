"""定时任务配置 + 执行记录存储（scheduled-tasks-design.md §4）。

两块持久化，全部「文件即状态、无数据库」：

* 任务定义：``~/.ginno/schedules.json``（§4.1）——temp+rename 原子写；
  读侧容错（坏文件按空配置起，不崩 runtime）。
* 执行记录：``~/.ginno/schedule-runs/runs-YYYY-MM-DD.jsonl``（§4.2）——逐行
  append、never raises、坏行跳过、(path, mtime, size) 读缓存、90 天保留清理。
  一次执行可产生两行（running → 终态），**同 run_id 末行胜出**；模式完全对齐
  ``usage_store.py``。

§4/§5 的字段名是跨 agent 契约（前端/验证 agent 依赖），不得改名。
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from ginno_runtime import jsonx as json

from . import paths, task_count_changes
from .lang import t

_log = logging.getLogger("ginno.schedule")

RETENTION_DAYS = 90
_FILE_PREFIX = "runs-"

# 间隔下限（§10 决议 2）：5 分钟，保存时与触发时双侧校验。
MIN_INTERVAL_MIN = 5

# team 目标（backlog P2-1）：定时把消息投给团队成员（缺省领队），让
# 「每天 9 点团队站会 / 每晚巡检 CI」成立。prompt 目标走影子会话 headless，
# **绕过团队路由**，所以不能拿它冒充团队定时。
TARGET_TYPES = ("prompt", "workflow", "team")
SCHEDULE_KINDS = ("interval", "daily", "weekly", "once")
RUN_STATUSES = ("running", "ok", "error", "missed", "skipped_overlap")

# (path, mtime_ns, size) -> 已解析的完成日记录（当天文件持续增长，永远重读）。
_DAY_CACHE: dict[tuple, list[dict]] = {}
_LAST_CLEANUP_DAY: str | None = None


def reset_cache() -> None:
    """Drop in-process caches (tests switch $GINNO_HOME between cases)."""
    global _LAST_CLEANUP_DAY
    _DAY_CACHE.clear()
    _LAST_CLEANUP_DAY = None
    _UNSEEN_MEMO.clear()


# --------------------------------------------------------------------------- #
# schedules.json（§4.1）
# --------------------------------------------------------------------------- #
def _default_config() -> dict:
    return {
        "enabled": True,
        "keep_awake": False,
        "tasks": [],
        # SCHED-01 (2026-10-24): a missed point inside this window is run once
        # on the next tick instead of only being recorded.
        "catch_up_enabled": True,
        "catch_up_window_minutes": 720,
    }


def load_config(*, strict_io: bool = False) -> dict:
    """读整体配置。坏文件/缺字段按空配置起（或逐字段补默认），不崩 runtime。"""
    p = paths.schedules_path()
    try:
        data = json.loads(p.read_text() or "{}")
    except (FileNotFoundError, ValueError):
        return _default_config()
    except OSError:
        if strict_io:
            raise
        return _default_config()
    if not isinstance(data, dict):
        return _default_config()
    cfg = _default_config()
    cfg["enabled"] = bool(data.get("enabled", True))
    cfg["keep_awake"] = bool(data.get("keep_awake", False))
    cfg["catch_up_enabled"] = bool(data.get("catch_up_enabled", True))
    try:
        cfg["catch_up_window_minutes"] = max(1, int(data.get("catch_up_window_minutes") or 720))
    except (TypeError, ValueError):
        cfg["catch_up_window_minutes"] = 720
    tasks = data.get("tasks")
    cfg["tasks"] = [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
    return cfg


def save_config(cfg: dict) -> None:
    """整体写回。temp+rename 原子写；磁盘失败 never raises（§7 兼容边界）。"""
    try:
        p = paths.schedules_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
        os.replace(tmp, p)
        task_count_changes.changed("scheduled", p)
    except OSError:
        _log.warning("schedules.json write failed", exc_info=True)


def list_tasks() -> list[dict]:
    return load_config().get("tasks") or []


def get_task(task_id: str) -> dict | None:
    return next((t for t in list_tasks() if t.get("id") == task_id), None)


def upsert_task(task: dict) -> dict:
    """插入或整体替换一个任务（id 定位）。"""
    cfg = load_config()
    tasks = [t for t in (cfg.get("tasks") or []) if t.get("id") != task["id"]]
    tasks.append(task)
    cfg["tasks"] = tasks
    save_config(cfg)
    return task


def patch_task(task_id: str, patch: dict) -> dict | None:
    """部分更新一个任务；id 不存在返回 None。``None`` 值不落（同 meta patch 约定），
    唯 ``next_run_at`` / ``model=None`` 例外——「无下次」与「清除模型覆盖」是
    调度器的真实状态，必须能显式写入。"""
    cfg = load_config()
    target = None
    for t in cfg.get("tasks") or []:
        if t.get("id") == task_id:
            t.update({
                k: v for k, v in patch.items()
                if v is not None or k in ("next_run_at", "model")
            })
            t["updated"] = time.time()
            target = t
    if target is not None:
        save_config(cfg)
    return target


def delete_task(task_id: str) -> bool:
    """删除任务。不动执行记录与会话（§3.2：账单性质数据不销毁）。"""
    cfg = load_config()
    tasks = cfg.get("tasks") or []
    kept = [t for t in tasks if t.get("id") != task_id]
    if len(kept) == len(tasks):
        return False
    cfg["tasks"] = kept
    save_config(cfg)
    return True


def new_task_id() -> str:
    return f"st-{uuid.uuid4().hex[:6]}"


# ---- 校验 -----------------------------------------------------------------
def _weekly_days_value(sch: dict) -> list[int] | None:
    """weekly 计划的星期取值（0=周日，升序去重）；非法/缺失返回 None。
    优先 ``weekdays`` 列表（多选），回落旧单值 ``weekday``（无数据迁移）。"""
    v = sch.get("weekdays")
    if isinstance(v, list):
        if not v:
            return None
        days = []
        for w in v:
            if not isinstance(w, int) or isinstance(w, bool) or not 0 <= w <= 6:
                return None
            days.append(w)
        return sorted(set(days))
    wd = sch.get("weekday")
    if isinstance(wd, int) and not isinstance(wd, bool) and 0 <= wd <= 6:
        return [wd]
    return None


def weekly_py_weekdays(sch: dict) -> set[int]:
    """weekly 计划的星期集合（Python Monday=0 约定，(wd+6)%7 换算）。
    next_run_ts / planned_points 共用；坏值兜底周日。"""
    return {(w + 6) % 7 for w in (_weekly_days_value(sch) or [0])}


def _valid_hhmm(s) -> bool:
    if not isinstance(s, str):
        return False
    try:
        h, m = s.split(":")
        return 0 <= int(h) <= 23 and 0 <= int(m) <= 59 and len(h) == 2 and len(m) == 2
    except (ValueError, AttributeError):
        return False


def validate_task(data: dict) -> list[str]:
    """保存时校验（POST/PATCH 共用）。返回错误列表；空列表 = 合法。"""
    errs: list[str] = []
    if not isinstance(data.get("name"), str) or not data.get("name", "").strip():
        errs.append(t("Task name cannot be empty", "任务名称不能为空"))
    target = data.get("target")
    if not isinstance(target, dict) or target.get("type") not in TARGET_TYPES:
        errs.append(t("target.type must be prompt, workflow or team", "target.type 必须是 prompt、workflow 或 team"))
    else:
        if target["type"] == "prompt" and not str(target.get("prompt") or "").strip():
            errs.append(t("prompt target requires a prompt", "prompt 目标必须填写提示词"))
        if target["type"] == "workflow" and not str(target.get("workflow_id") or "").strip():
            errs.append(t("workflow target requires a workflow recipe", "workflow 目标必须选择配方"))
        if target["type"] == "team":
            if not str(target.get("team_id") or "").strip():
                errs.append(t("team target requires a team", "team 目标必须选择团队"))
            if not str(target.get("prompt") or "").strip():
                errs.append(t("team target requires a message to deliver", "team 目标必须填写要投递的消息"))
    # 任务级模型覆盖（仅 prompt 目标生效）：null/缺省 = 跟随 agent/全局默认
    model = data.get("model")
    if model is not None and (
        not isinstance(model, dict)
        or not str(model.get("provider") or "").strip()
        or not str(model.get("model") or "").strip()
    ):
        errs.append(t("model must be {provider, model} (non-empty strings) or null", "model 必须是 {provider, model}（非空字符串）或 null"))
    sch = data.get("schedule")
    if not isinstance(sch, dict) or sch.get("kind") not in SCHEDULE_KINDS:
        errs.append(t("schedule.kind must be interval/daily/weekly/once", "schedule.kind 必须是 interval/daily/weekly/once"))
    else:
        kind = sch["kind"]
        if kind == "interval":
            minutes = sch.get("minutes")
            bad_minutes = not isinstance(minutes, int) or isinstance(minutes, bool)
            if bad_minutes or minutes < MIN_INTERVAL_MIN:
                errs.append(t(f"Interval cannot be less than {MIN_INTERVAL_MIN} minutes", f"间隔不能小于 {MIN_INTERVAL_MIN} 分钟"))
        elif kind == "daily":
            if not _valid_hhmm(sch.get("at")):
                errs.append(t("daily schedule at must be HH:MM", "daily 计划的 at 必须是 HH:MM"))
        elif kind == "weekly":
            if _weekly_days_value(sch) is None:
                errs.append(t("weekly schedule weekdays must be a non-empty list of 0-6 (0=Sunday)", "weekly 计划的 weekdays 必须是 0-6 的非空列表（0=周日）"))
            if not _valid_hhmm(sch.get("at")):
                errs.append(t("weekly schedule at must be HH:MM", "weekly 计划的 at 必须是 HH:MM"))
        elif kind == "once":
            try:
                datetime.fromisoformat(str(sch.get("at") or ""))
            except ValueError:
                errs.append(t("once schedule at must be a local-time ISO string (YYYY-MM-DDTHH:MM[:SS])", "once 计划的 at 必须是本地时间 ISO 格式（YYYY-MM-DDTHH:MM[:SS]）"))
    return errs


def missing_required_inputs(
    schema: dict | None, initial: dict | None, override: dict | None
) -> list[str]:
    """workflow 必填输入缺失检查（§10 决议 4）：schema.required 中未由
    context.initial + context_override 提供有效值的键。None/空串视为缺失。"""
    required = (schema or {}).get("required") or []
    merged = dict(initial or {})
    if isinstance(override, dict):
        merged.update(override)
    missing = []
    for key in required:
        if not isinstance(key, str):
            continue
        v = merged.get(key)
        if v is None or (isinstance(v, str) and not v.strip()):
            missing.append(key)
    return missing


# --------------------------------------------------------------------------- #
# 执行记录 jsonl（§4.2）—— 模式对齐 usage_store.py
# --------------------------------------------------------------------------- #
def _date_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _day_path(date_str: str) -> Path:
    return paths.schedule_runs_dir() / f"{_FILE_PREFIX}{date_str}.jsonl"


def _today() -> str:
    return _date_str(time.time())


def new_run_id() -> str:
    return f"sr-{uuid.uuid4().hex[:8]}"


def record_run(entry: dict) -> None:
    """Append one execution-record line. Never raises（调度主流程不被记账拖垮）。"""
    try:
        ts = float(entry.get("started_at") or entry.get("scheduled_at") or time.time())
        day = _date_str(ts)
        paths.schedule_runs_dir().mkdir(parents=True, exist_ok=True)
        with open(_day_path(day), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _maybe_cleanup(day)
    except Exception:  # noqa: BLE001 — 执行记录永远不拖垮调度
        _log.warning("schedule run record failed", exc_info=True)


def _maybe_cleanup(today: str) -> None:
    global _LAST_CLEANUP_DAY
    if _LAST_CLEANUP_DAY == today:
        return
    _LAST_CLEANUP_DAY = today
    try:
        cleanup(RETENTION_DAYS)
    except Exception:  # noqa: BLE001
        _log.warning("schedule runs cleanup failed", exc_info=True)


def cleanup(retention_days: int = RETENTION_DAYS) -> int:
    """Delete per-day run logs older than ``retention_days``. Returns count."""
    cutoff = (datetime.now() - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    removed = 0
    d = paths.schedule_runs_dir()
    if not d.is_dir():
        return 0
    for p in d.glob(f"{_FILE_PREFIX}*.jsonl"):
        day = p.name[len(_FILE_PREFIX):-len(".jsonl")]
        if day < cutoff:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def load_day(date_str: str) -> list[dict]:
    """All run lines of one day (empty when absent). 坏行跳过；完成日进进程缓存。"""
    p = _day_path(date_str)
    if not p.exists():
        return []
    try:
        st = p.stat()
    except OSError:
        return []
    key = (str(p), st.st_mtime_ns, st.st_size)
    cached = _DAY_CACHE.get(key)
    if cached is not None:
        return cached
    entries: list[dict] = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(e, dict):
                    entries.append(e)
    except OSError:
        return []
    if date_str != _today():
        if len(_DAY_CACHE) > 130:
            _DAY_CACHE.pop(next(iter(_DAY_CACHE)))
        _DAY_CACHE[key] = entries
    return entries


def get_run(run_id: str) -> dict | None:
    """单条执行记录（保留期内跨日扫描，同 run_id 末行胜出）。fork 端点用。"""
    if not run_id:
        return None
    today = _today()
    seen_today = False
    hit: dict | None = None
    # 今日 → 往返保留期（与 query_runs 的聚合方向一致：末行胜出，按日升序扫）
    from datetime import date, timedelta

    d0 = date.today()
    for i in range(RETENTION_DAYS, -1, -1):
        ds = (d0 - timedelta(days=i)).isoformat()
        entries = load_day(ds)
        for e in entries:
            if e.get("run_id") == run_id:
                hit = e
                if ds == today:
                    seen_today = True
    return hit


def dedupe_runs(entries: list[dict]) -> list[dict]:
    """同 run_id 末行胜出（design §4.2）；输出按出现顺序（末行替位）。"""
    out: dict[str, dict] = {}
    for e in entries:
        rid = e.get("run_id") or ""
        out[rid] = e
    return list(out.values())


def query_runs(
    date_str: str | None = None,
    task_id: str | None = None,
    target_type: str | None = None,
    status: str | None = None,
    trigger: str | None = None,
    seen: str | None = None,
    sort: str = "desc",
    page: int = 1,
    page_size: int = 50,
) -> dict:
    """执行记录分页查询（§5.1 GET /api/schedule/runs）。同 run_id 去重后过滤。

    ``date_str`` 给定 → 只查该日；缺省 → 聚合保留期内全部日期（前端「近
    N 天」范围与 footer 状态点不带 date 拉取，靠客户端过滤收窄）。跨日同
    run_id（执行跨午夜）按日期升序去重，末行（最新日）胜出（§4.2）。
    ``seen="unseen"|"seen"`` 按已读状态过滤（schedule-unseen）；无论过滤
    与否，每行都附带计算好的 ``seen`` 布尔（前端行级红点直接用）。
    响应行键为 ``rows``（对齐 usage 请求日志；timeline 用 ``runs``，勿混）。"""
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    if date_str:
        days = [date_str]
    else:
        d = paths.schedule_runs_dir()
        days = sorted(
            p.name[len(_FILE_PREFIX):-len(".jsonl")]
            for p in d.glob(f"{_FILE_PREFIX}*.jsonl")
        ) if d.is_dir() else []
    rows: list[dict] = []
    for day in days:
        rows.extend(load_day(day))
    rows = dedupe_runs(rows)
    if task_id:
        rows = [e for e in rows if e.get("task_id") == task_id]
    if target_type:
        rows = [e for e in rows if e.get("target_type") == target_type]
    if status:
        rows = [e for e in rows if e.get("status") == status]
    if trigger:
        rows = [e for e in rows if e.get("trigger") == trigger]
    seen_state = _load_seen()
    if seen in ("unseen", "seen"):
        want = seen == "seen"
        rows = [e for e in rows if _is_seen(e, seen_state) == want]
    rows = [dict(e, seen=_is_seen(e, seen_state)) for e in rows]
    def _ts(e: dict):
        return e.get("finished_at") or e.get("started_at") or e.get("scheduled_at") or 0

    rows.sort(key=_ts, reverse=(sort != "asc"))
    total = len(rows)
    start = (page - 1) * page_size
    return {
        "date": date_str,
        "total": total,
        "page": page,
        "page_size": page_size,
        "rows": rows[start:start + page_size],
    }


def iter_range(from_date: str, to_date: str):
    """Yield run lines for each day in [from_date, to_date] (inclusive)."""
    d = datetime.strptime(from_date, "%Y-%m-%d")
    end = datetime.strptime(to_date, "%Y-%m-%d")
    while d <= end:
        yield from load_day(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)


# --------------------------------------------------------------------------- #
# 已读状态（schedule-unseen：红点 = 未查看的执行结果，不再是「错误/missed」）
#
# ``schedule-runs/seen.json``：{"watermark": <epoch 秒>, "ids": [run_id, ...]}。
# 一条 run 已读 ⟺ run_id ∈ ids，或其排序时间戳（finished/started/scheduled）
# ≤ watermark——「一键全部已读」只写 watermark 一条时间线，不必逐条列举；
# watermark 之后逐条点开的 run_id 进 ids。runs-*.jsonl 保持纯 append，
# 已读状态独立成文件，两条写路径互不干扰。running 行没有结果，永不计数。
# --------------------------------------------------------------------------- #
# 有结果的终态（计入未读统计）；running 之外 skipped_overlap 也算一次结果。
_TERMINAL_STATUSES = {"ok", "error", "missed", "skipped_overlap"}


def _seen_path() -> Path:
    return paths.schedule_runs_dir() / "seen.json"


def _run_ts(e: dict) -> float:
    """与 query_runs 排序同一把尺子：finished > started > scheduled。"""
    return float(e.get("finished_at") or e.get("started_at") or e.get("scheduled_at") or 0)


def _load_seen() -> dict:
    try:
        raw = json.loads(_seen_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"watermark": 0.0, "ids": []}
    if not isinstance(raw, dict):
        return {"watermark": 0.0, "ids": []}
    return {
        "watermark": float(raw.get("watermark") or 0),
        "ids": [str(x) for x in raw.get("ids") or []],
    }


def _save_seen(state: dict) -> None:
    try:
        paths.schedule_runs_dir().mkdir(parents=True, exist_ok=True)
        _seen_path().write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        _log.warning("schedule seen-state write failed", exc_info=True)


def _is_seen(entry: dict, state: dict) -> bool:
    rid = entry.get("run_id") or ""
    return rid in state["ids"] or _run_ts(entry) <= state["watermark"]


def _all_runs_deduped() -> list[dict]:
    d = paths.schedule_runs_dir()
    if not d.is_dir():
        return []
    days = sorted(p.name[len(_FILE_PREFIX):-len(".jsonl")] for p in d.glob(f"{_FILE_PREFIX}*.jsonl"))
    rows: list[dict] = []
    for day in days:
        rows.extend(load_day(day))
    return dedupe_runs(rows)


def mark_runs_seen(run_ids: list[str] | None) -> dict:
    """标记已读。``run_ids=None`` = 全部已读（watermark=now，ids 清到只剩
    watermark 之后的）；否则把给定 run_id 并入 ids。返回最新的未读摘要。"""
    state = _load_seen()
    if run_ids is None:
        # 一键全部已读：watermark 前移到 now 即覆盖全部现存行；ids 只在
        # watermark 之上才有区分意义，整体清空。
        state["watermark"] = time.time()
        state["ids"] = []
    else:
        have = set(state["ids"])
        for rid in run_ids:
            if rid:
                have.add(str(rid))
        state["ids"] = list(have)
    _save_seen(state)
    return unseen_summary()


def unseen_summary() -> dict:
    """未读统计（侧栏红点 + 执行记录页签角标）：``{"total","error","missed","running"}``。
    total 含全部终态（ok/error/missed/skipped_overlap），running 不算结果。

    mtime 键控 memo：全量重读 90 天 runs-*.jsonl 不便宜，而 Dock 徽标每 5s
    轮询本摘要（「廉价不新鲜」纪律）——只 stat 不 read，seen.json 或任一天
    文件落盘即自动失效。"""
    key = _unseen_key()
    cached = _UNSEEN_MEMO.get(key)
    if cached is not None:
        return dict(cached)
    state = _load_seen()
    out: dict = {"total": 0, "error": 0, "missed": 0, "running": 0}
    for e in _all_runs_deduped():
        if e.get("status") == "running":
            # 执行中（2026-11-19 侧栏彩虹点）：同一遍扫描顺带产出；running 状态
            # 行落 runs-*.jsonl 触发 mtime 失效，memo 新鲜度随之。
            out["running"] += 1
        if e.get("status") not in _TERMINAL_STATUSES:
            continue
        if _is_seen(e, state):
            continue
        out["total"] += 1
        if e.get("status") == "error":
            out["error"] += 1
        elif e.get("status") == "missed":
            out["missed"] += 1
    _UNSEEN_MEMO.clear()
    _UNSEEN_MEMO[key] = out
    return dict(out)


_UNSEEN_MEMO: dict[tuple, dict] = {}


def delete_run(run_id: str) -> bool:
    """删除一条执行记录的全部行（同 run_id：running → 终态，跨午夜可能落在
    两个日文件）。只改写确有变化的日文件，tmp + os.replace 原子写；其它行
    **按原始文本保留**（不重新序列化），坏行原样保留。没有任何命中 → False，
    且不触碰任何文件。不可撤销：调用方负责二次确认与连带删影子会话。
    """
    if not run_id:
        return False
    d = paths.schedule_runs_dir()
    if not d.is_dir():
        return False
    hit = False
    for p in sorted(d.glob(f"{_FILE_PREFIX}*.jsonl")):
        try:
            raw_lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        out: list[str] = []
        changed = False
        for raw in raw_lines:
            if not raw.strip():
                out.append(raw)
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                out.append(raw)
                continue
            if isinstance(entry, dict) and entry.get("run_id") == run_id:
                changed = True
                hit = True
                continue
            out.append(raw)
        if changed:
            try:
                tmp = p.with_name(p.name + ".tmp")
                tmp.write_text(("\n".join(out) + "\n") if out else "", encoding="utf-8")
                os.replace(tmp, p)
            except OSError:
                _log.warning("schedule run delete failed: %s", p, exc_info=True)
    return hit


def _unseen_key() -> tuple:
    """未读结果的决定因素指纹：runs 目录各天文件 + seen.json 的 (name, mtime)。"""
    d = paths.schedule_runs_dir()
    parts: list[tuple] = []
    seen = _seen_path()
    parts.append(("seen", seen.stat().st_mtime_ns if seen.exists() else -1))
    if d.is_dir():
        for p in sorted(d.glob(f"{_FILE_PREFIX}*.jsonl")):
            parts.append((p.name, p.stat().st_mtime_ns))
    return tuple(parts)


def heal_dead_session_refs(valid_session_ids: set[str]) -> int:
    """Clear run→session references whose session was deleted (DATA-06).

    Run records outlive their shadow session (90-day retention), so a deleted
    session leaves `session_id`/`forked_session_id` pointing at nothing and the
    UI's “view session” opens a 404. Keep the record, drop the dangling ref and
    mark it. Rewrites only the day files that actually changed.
    """
    fixed = 0
    d = paths.schedule_runs_dir()
    if not d.is_dir():
        return 0
    for p in sorted(d.glob(f"{_FILE_PREFIX}*.jsonl")):
        try:
            raw_lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        out: list[str] = []
        changed = False
        for raw in raw_lines:
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                out.append(raw)  # 坏行原样保留，与读侧“坏行跳过”一致
                continue
            if not isinstance(entry, dict):
                out.append(raw)
                continue
            for key in ("session_id", "forked_session_id"):
                sid = entry.get(key)
                if sid and str(sid) not in valid_session_ids:
                    entry[key] = None
                    entry["session_missing"] = True
                    fixed += 1
                    changed = True
            out.append(json.dumps(entry, ensure_ascii=False))
        if changed:
            try:
                tmp = p.with_name(p.name + ".tmp")
                tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
                os.replace(tmp, p)
            except OSError:
                _log.warning("schedule run ref heal failed: %s", p, exc_info=True)
    return fixed
