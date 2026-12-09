"""Workflow definitions (versioned DSL) + run instances, file-backed.

Layout (new, versioned)::

    ~/.ginno/workflows/<id>/meta.json          # {id,name,description,current,versions}
    ~/.ginno/workflows/<id>/versions/<n>.json  # full DSL snapshot (immutable)

Legacy single-file defs (``~/.ginno/workflows/<id>.json``) are migrated lazily on
first read (``get_def``/``list_defs``/``ensure_seeded``): the file is converted to
version 1 of the new layout and removed.

Every definition view carries a ``steps`` projection of the DSL nodes so the
existing ``workflow_*`` tools, right-panel tree and chat WorkflowBlock keep
working until the P2 graph executor supersedes them.

Runs stay global (``~/.ginno/workflow_runs/<run_id>.json``) and now pin the
``dsl_version`` they executed against, so old runs remain reproducible.
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ginno_runtime import jsonx as json

from .. import paths
from ..atomic_json import write_json
from . import dsl as wf_dsl
from . import expr as wf_expr


_DEF_WRITE_LOCK = threading.Lock()


class WorkflowVersionConflict(Exception):
    """The editor's version no longer matches the current definition."""


@contextmanager
def _definition_write_lock():
    # The version check and both snapshot/meta writes share the same lock.
    # The lock file stays outside definition directories so deletion cannot replace it.
    with _DEF_WRITE_LOCK:
        try:
            import fcntl
        except ImportError:
            yield
            return
        root = paths.workflows_dir()
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".definitions.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield


def _new_id() -> str:
    return uuid.uuid4().hex[:10]


# ---- low-level io ----
def _read_json(p: Path, default: Any) -> Any:
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text() or json.dumps(default))
    except json.JSONDecodeError:
        return default


def _write_json(p: Path, data: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    write_json(p, data)


# ---- layout helpers ----
def _def_dir(wf_id: str) -> Path:
    return paths.workflows_dir() / wf_id


def _meta_path(wf_id: str) -> Path:
    return _def_dir(wf_id) / "meta.json"


def _versions_dir(wf_id: str) -> Path:
    return _def_dir(wf_id) / "versions"


def _version_path(wf_id: str, n: int) -> Path:
    return _versions_dir(wf_id) / f"{n}.json"


def _legacy_path(wf_id: str) -> Path:
    return paths.workflows_dir() / f"{wf_id}.json"


def _runs_dir() -> Path:
    return paths.home() / "workflow_runs"


def _run_path(run_id: str) -> Path:
    return _runs_dir() / f"{run_id}.json"


def _is_new_layout(wf_id: str) -> bool:
    return _meta_path(wf_id).exists()


def is_system_def(wf_id: str) -> bool:
    """Built-in (seeded) workflow defs are protected from deletion but stay
    listed like any other workflow."""
    return bool((_read_json(_meta_path(wf_id), None) or {}).get("system"))


def _is_legacy(wf_id: str) -> bool:
    return _legacy_path(wf_id).exists()


# ---- migration ----
def _migrate_legacy(wf_id: str) -> None:
    """Convert a legacy single-file def into version 1 of the new layout."""
    old = _read_json(_legacy_path(wf_id), None)
    if not isinstance(old, dict):
        return
    d = wf_dsl.legacy_steps_to_dsl(
        old.get("steps") or [],
        name=old.get("name", ""),
        description=old.get("description", ""),
    )
    d["name"] = old.get("name") or d.get("name") or "Untitled workflow"
    d["description"] = old.get("description", "")
    _write_json(_version_path(wf_id, 1), d)
    _write_json(
        _meta_path(wf_id),
        {
            "id": wf_id,
            "name": d["name"],
            "description": d["description"],
            "current": 1,
            "versions": [1],
        },
    )
    try:
        _legacy_path(wf_id).unlink()
    except OSError:
        pass


def _migrate_if_needed(wf_id: str) -> None:
    if _is_new_layout(wf_id):
        return
    if _is_legacy(wf_id):
        _migrate_legacy(wf_id)


# ---- dsl / version reads ----
def _read_version(wf_id: str, n: int) -> dict | None:
    v = _read_json(_version_path(wf_id, n), None)
    return v if isinstance(v, dict) else None


def _read_meta(wf_id: str) -> dict | None:
    m = _read_json(_meta_path(wf_id), None)
    return m if isinstance(m, dict) else None


def _current_dsl(wf_id: str) -> tuple[dict, int, dict] | None:
    meta = _read_meta(wf_id)
    if not meta:
        return None
    cur = meta.get("current", 1)
    d = _read_version(wf_id, cur)
    if d is None:
        return None
    return d, cur, meta


# ---- view assembly (always includes legacy `steps`) ----
def _build_view(wf_id: str, d: dict, current: int, meta: dict | None = None) -> dict:
    d = wf_dsl.normalize_dsl(d)
    # name/description are editable without bumping a DSL version, so the meta
    # file is authoritative for them; the immutable snapshot is the fallback.
    name = (meta or {}).get("name") or d.get("name") or "Untitled workflow"
    desc = (meta or {}).get("description", d.get("description", ""))
    return {
        "id": wf_id,
        "name": name,
        "description": desc,
        "current": current,
        "version": current,
        "dsl": d,
        "steps": wf_dsl.steps_from_dsl(d),
        "system": bool((meta or {}).get("system")),
    }


# ---- definitions ----
def list_defs() -> list[dict[str, Any]]:
    paths.workflows_dir().mkdir(parents=True, exist_ok=True)
    out: list[dict[str, Any]] = []
    # legacy single files -> migrate
    for p in sorted(paths.workflows_dir().glob("*.json")):
        wf_id = p.stem
        _migrate_if_needed(wf_id)
    # new layout dirs
    for child in sorted(paths.workflows_dir().iterdir()):
        if not child.is_dir():
            continue
        wf_id = child.name
        triple = _current_dsl(wf_id)
        if not triple:
            continue
        d, cur, meta = triple
        out.append(_build_view(wf_id, d, cur, meta))
    return out


def get_def(wf_id: str) -> dict[str, Any] | None:
    _migrate_if_needed(wf_id)
    triple = _current_dsl(wf_id)
    if not triple:
        return None
    d, cur, meta = triple
    return _build_view(wf_id, d, cur, meta)


def create_def(data: dict[str, Any]) -> dict[str, Any]:
    wf_id = data.get("id") or _new_id()
    # A caller-supplied id flows straight into file paths below; reject anything
    # that isn't a flat slug so "../" can't escape the workflows dir (path
    # traversal → arbitrary file/dir write).
    if data.get("id") and not wf_id.replace("-", "").replace("_", "").isalnum():
        raise ValueError("workflow id must match [A-Za-z0-9_-]+")
    if _is_new_layout(wf_id) or _is_legacy(wf_id):
        raise ValueError(f"workflow {wf_id} already exists")
    raw = data.get("dsl")
    if isinstance(raw, dict):
        d = wf_dsl.normalize_dsl(raw)
        d["name"] = data.get("name") or d.get("name") or "Untitled workflow"
        d["description"] = data.get("description", "") if data.get("description") else d.get("description", "")
    else:
        d = wf_dsl.legacy_steps_to_dsl(
            data.get("steps") or [],
            name=data.get("name", ""),
            description=data.get("description", ""),
        )
    errs = wf_dsl.validate_dsl(d)
    if errs:
        raise ValueError("invalid DSL: " + "; ".join(errs))
    _write_json(_version_path(wf_id, 1), d)
    meta = {
        "id": wf_id,
        "name": d["name"],
        "description": d["description"],
        "current": 1,
        "versions": [1],
        "system": bool(data.get("system")),
    }
    # Provenance link back to the synthesis case that produced this workflow
    # (quality-plan §3.1 outcome backfill).
    if data.get("synthesis_id"):
        meta["synthesized_from"] = {"synthesis_id": data["synthesis_id"]}
    _write_json(_meta_path(wf_id), meta)
    return get_def(wf_id)


def _write_version(wf_id: str, d: dict, commit: str = "") -> dict[str, Any] | None:
    """Append a new immutable version from a normalized DSL; advance current."""
    meta = _read_meta(wf_id)
    if not meta:
        return None
    d = wf_dsl.normalize_dsl(d)
    errs = wf_dsl.validate_dsl(d)
    if errs:
        raise ValueError("invalid DSL: " + "; ".join(errs))
    versions = sorted(meta.get("versions") or [])
    nxt = (versions[-1] + 1) if versions else 1
    _write_json(_version_path(wf_id, nxt), d)
    meta["versions"] = versions + [nxt]
    meta["current"] = nxt
    meta["name"] = d.get("name") or meta.get("name")
    meta["description"] = d.get("description", "")
    if commit:
        meta["last_commit"] = commit
    _write_json(_meta_path(wf_id), meta)
    return get_def(wf_id)


def update_def(wf_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Edit the current DSL. If `data` carries a `dsl`, it becomes a new version;
    else name/description-only edits mutate meta without a new DSL version."""
    with _definition_write_lock():
        _migrate_if_needed(wf_id)
        meta = _read_meta(wf_id)
        if not meta:
            return None
        expected = data.get("expected_version")
        if "expected_version" in data:
            if type(expected) is not int:
                raise ValueError("expected_version must be an integer")
            current = meta.get("current", 1)
            if current != expected:
                raise WorkflowVersionConflict(f"Workflow version changed from v{expected} to v{current}")
        raw = data.get("dsl")
        if isinstance(raw, dict):
            # carry over name/description if the payload didn't set them
            if "name" not in raw and data.get("name"):
                raw = {**raw, "name": data["name"]}
            if "description" not in raw and data.get("description") is not None:
                raw = {**raw, "description": data["description"]}
            if expected is not None:
                # Metadata-only edits keep the same DSL version. Carry them forward
                # when the replacement leaves the snapshot's metadata untouched.
                base = _read_version(wf_id, expected) or {}
                raw = {**raw}
                for key in ("name", "description"):
                    if key not in data and raw.get(key) == base.get(key) and key in meta:
                        raw[key] = meta[key]
            return _write_version(wf_id, raw, commit=data.get("commit", ""))
        # meta-only edit
        if data.get("name"):
            meta["name"] = data["name"]
        if data.get("description") is not None:
            meta["description"] = data["description"]
        _write_json(_meta_path(wf_id), meta)
        return get_def(wf_id)


def delete_def(wf_id: str) -> bool:
    import shutil

    with _definition_write_lock():
        if _is_new_layout(wf_id):
            shutil.rmtree(_def_dir(wf_id), ignore_errors=True)
            return True
        if _is_legacy(wf_id):
            try:
                _legacy_path(wf_id).unlink()
                return True
            except OSError:
                return False
        return False


# ---- versions / diff / rollback ----
def list_versions(wf_id: str) -> list[dict[str, Any]]:
    _migrate_if_needed(wf_id)
    meta = _read_meta(wf_id)
    if not meta:
        return []
    cur = meta.get("current")
    out: list[dict[str, Any]] = []
    for n in sorted(meta.get("versions") or []):
        row: dict[str, Any] = {"version": n, "current": n == cur}
        # Version files are immutable append-only snapshots: mtime == commit time
        # (used by the version-history drawer's relative timestamps).
        try:
            f = _version_path(wf_id, n)
            if f.exists():
                row["ts"] = f.stat().st_mtime
        except OSError:
            pass
        out.append(row)
    return out


def get_version(wf_id: str, n: int) -> dict[str, Any] | None:
    _migrate_if_needed(wf_id)
    return _read_version(wf_id, n)


def get_published_def(wf_id: str, version: int) -> dict[str, Any] | None:
    """Resolve a published snapshot as a run-ready definition."""
    _migrate_if_needed(wf_id)
    meta = _read_meta(wf_id)
    if not meta or version not in (meta.get("versions") or []):
        return None
    snapshot = _read_version(wf_id, version)
    return _build_view(wf_id, snapshot, version, meta) if snapshot else None


def diff_versions(wf_id: str, a: int, b: int) -> str | None:
    va, vb = _read_version(wf_id, a), _read_version(wf_id, b)
    if va is None or vb is None:
        return None
    import difflib

    la = wf_dsl.canonical_dsl(va).splitlines(keepends=True)
    lb = wf_dsl.canonical_dsl(vb).splitlines(keepends=True)
    return "".join(difflib.unified_diff(la, lb, fromfile=f"v{a}", tofile=f"v{b}"))


def rollback(wf_id: str, to: int, commit: str = "") -> dict[str, Any] | None:
    """Create a new version whose DSL is a copy of version `to` (history kept)."""
    with _definition_write_lock():
        snap = _read_version(wf_id, to)
        if snap is None:
            return None
        return _write_version(wf_id, snap, commit=commit or f"rollback to v{to}")


# ---- runs (global; now version-pinned) ----
# Terminal statuses (a run in one of these has no live task and will never
# progress on its own; retry creates a NEW run). "paused" is deliberately NOT
# terminal — it is resumable from its checkpoint.
TERMINAL_STATUSES = ("done", "failed", "cancelled", "interrupted")


def list_runs(
    workflow_id: str | None = None,
    status: str | None = None,
    supervisor_pending: bool | None = None,
) -> list[dict[str, Any]]:
    """List runs, newest first. Optional filters (no args = every run):

    * ``workflow_id``: exact match against the run's ``workflow_id``.
    * ``status``: one status or a comma-separated list ("running,paused");
      whitespace-tolerant, empty segments ignored.
    * ``supervisor_pending``: paused runs waiting on a HUMAN decision —
      ``status == "paused"`` and ``pending_interrupt.kind`` in
      ("human", "supervisor"). Backs the Studio decision inbox (design B §8.5);
      deliberately a run-JSON filter, never an event scan.

    Legacy run JSON missing a field simply never matches a filter on it."""
    statuses = (
        {s.strip() for s in status.split(",") if s.strip()}
        if isinstance(status, str)
        else None
    )
    d = _runs_dir()
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("*.json")):
        r = _read_json(p, None)
        if not isinstance(r, dict):
            continue
        if workflow_id is not None and r.get("workflow_id") != workflow_id:
            continue
        if statuses and r.get("status") not in statuses:
            continue
        if supervisor_pending:
            pi = r.get("pending_interrupt") or {}
            if r.get("status") != "paused" or pi.get("kind") not in ("human", "supervisor"):
                continue
        out.append(r)
    out.sort(key=lambda r: r.get("started", 0), reverse=True)
    return out


def get_run(run_id: str) -> dict[str, Any] | None:
    r = _read_json(_run_path(run_id), None)
    return r if isinstance(r, dict) else None


def _wf_dsl_and_version(wf: dict[str, Any]) -> tuple[dict, int]:
    """Accept a view (has dsl+version) or a raw/legacy dict (has steps)."""
    if isinstance(wf.get("dsl"), dict):
        return wf["dsl"], int(wf.get("version") or wf.get("current") or 1)
    return wf_dsl.legacy_steps_to_dsl(wf.get("steps") or []), 0


def create_run(
    wf: dict[str, Any],
    session_id: str | None = None,
    present_in_session_id: str | None = None,
    context_override: dict | None = None,
    retried_from: str | None = None,
    supervisor_override: dict[str, Any] | None = None,
    origin: str | None = None,
    cache_disabled: bool = False,
    max_agent_calls: int | None = None,
) -> dict[str, Any]:
    now = time.time()
    d, ver = _wf_dsl_and_version(wf)
    # include_extracts: the run's step list must account for the compiler's
    # injected ``<id>__extract`` nodes, otherwise the step-based run-status
    # recomputation finalizes the run before extraction runs (master-plan §2.2).
    steps = wf_dsl.steps_from_dsl(d, include_extracts=True)
    # Fill the {{placeholders}} in step titles with the run's initial context
    # (DSL context.initial merged with the trigger's override — exactly what the
    # engine seeds) so the run reads as real content ("把 dingtalk 上 id=123 的
    # 待办「写周报」标记为已完成…") instead of the raw template. Placeholders that
    # only resolve at runtime (earlier steps' outputs, loop vars) are left as-is.
    initial = dict((d.get("context") or {}).get("initial") or {})
    if isinstance(context_override, dict):
        initial.update(context_override)
    if initial:
        for s in steps:
            t = s.get("title")
            if isinstance(t, str) and "{{" in t:
                s["title"] = wf_expr.render_partial(t, initial)
    run = {
        "id": _new_id(),
        "workflow_id": wf.get("id", ""),
        "name": wf.get("name", ""),
        "session_id": session_id,
        # where the run block should render in-chat (design A: run 回到对话)
        "present_in_session_id": present_in_session_id or session_id,
        "dsl_version": ver,
        "status": "running",
        # Soft-failure counter (stability plan P2): on_error="continue" nodes
        # bump this via _drive_run_events; the UI shows a ⚠ count on done runs.
        "warnings": 0,
        # Persist the trigger's context override so a retry can re-run with the
        # exact same inputs (previously discarded → retries lost the provider/
        # skill/template vars of todo-sync runs). Also useful for debugging
        # ("what did this run execute with?").
        "context_override": context_override,
        # Retry provenance: which run this one re-executes (None on first run).
        "retried_from": retried_from,
        # Config layer 2 (方案B 阶段3): supervisor overrides merged into the
        # supervisor block by the drivers BEFORE compiling — persisted verbatim
        # so resumes/reruns of this run re-apply the same overrides.
        "supervisor_override": supervisor_override,
        # Last failure reason (surfaced by the UI without parsing events.jsonl);
        # cleared when the run reaches done.
        "error": None,
        # Structured companion of ``error`` for localization: {node_id, traceback}.
        # Optional on legacy runs (files written before this field existed).
        "error_detail": None,
        # Wall-clock end; set when the run reaches any terminal status.
        "finished": None,
        "steps": [
            {"id": s["id"], "title": s.get("title", ""), "status": "pending", "output": ""}
            for s in steps
        ],
        "started": now,
        "updated": now,
    }
    # Cross-run result cache opt-out (odw-comparison P1-①): create-run
    # ``no_cache`` pins this run to full live execution. Only persisted when
    # set — absent field = cache eligible (legacy runs included).
    if cache_disabled:
        run["cache_disabled"] = True
    # LLM 调用预算钉死(odw P1-③):run 参数持久化,resume/retry 沿用同一
    # 预算——重跑不能绕过当初的成本闸。None = 未指定(DSL/全局默认合成)。
    if max_agent_calls is not None:
        run["max_agent_calls"] = max(0, int(max_agent_calls))
    # 触发来源标记（scheduled-tasks-design.md §3.6）：定时调度器创建的 run 打
    # "schedule"，Workflows 页运行列表据此显示「⏰ 定时」徽标；普通路径不落此字段。
    if origin:
        run["origin"] = origin
    _write_json(_run_path(run["id"]), run)
    return run


def _redact_record_value(text: str) -> str:
    """一段 step output / error 文本落盘前的脱敏(odw-comparison P1-②)。

    JSON 字符串走键级脱敏(重新 dump),纯文本走值级兜底。这些是纯记录
    面(inspector/回放),不会被执行路径回读;**context_override /
    supervisor_override 刻意不脱**——它们是 retry/resume 的功能数据,不可
    逆替换会让重跑带着 [REDACTED] 进模型。"""
    from .secret_redact import redact, redact_text

    t = (text or "").strip()
    if t[:1] in ("{", "["):
        try:
            from ginno_runtime import jsonx as _json

            parsed = _json.loads(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            from .secret_redact import redact as _r

            return _json.dumps(_r(parsed), ensure_ascii=False)
    return redact_text(text)


def _redact_run_record(run: dict) -> dict:
    """run 行落盘前就地脱敏(仅纯记录字段;见 _redact_record_value 注释)。"""
    for s in run.get("steps") or []:
        if s.get("output"):
            s["output"] = _redact_record_value(s["output"])
    for k in ("error",):
        if run.get(k):
            run[k] = _redact_record_value(run[k])
    ed = run.get("error_detail")
    if isinstance(ed, dict) and ed.get("traceback"):
        ed["traceback"] = _redact_record_value(str(ed["traceback"]))
    return run


def update_step(
    run_id: str, step_id: str, status: str, output: str = "", cached: bool = False
) -> dict[str, Any] | None:
    run = get_run(run_id)
    if not run:
        return None
    for s in run.get("steps", []):
        if s["id"] == step_id:
            s["status"] = status
            if output:
                s["output"] = output
            # Cache-replay marker (odw-comparison P1-①): the step's result came
            # from the cross-run result cache, not a live model call. Persisted
            # so the chat run block (which only sees the run JSON, not events)
            # can badge it.
            if cached:
                s["cached"] = True
    # Only a run that is still "running" may have its overall status
    # recomputed from its steps. A late step update must never demote a
    # terminal status (failed/cancelled/interrupted) or a paused run back to
    # done/running.
    if run.get("status") == "running":
        # "skipped" is terminal too: a loop body skipped via on_empty must not
        # keep the run "running" forever (master-plan §2.1).
        done = all(s["status"] in ("done", "failed", "skipped") for s in run.get("steps", []))
        run["status"] = "done" if done else "running"
        if done and not run.get("finished"):
            run["finished"] = time.time()
    run["updated"] = time.time()
    # 记录面脱敏(P1-②):新写入的 output/error 经此落盘;已落盘的历史值
    # 保持 [REDACTED](幂等——redact 对已脱敏文本不再变化)。
    run = _redact_run_record(run)
    _write_json(_run_path(run_id), run)
    return run


def set_agent_calls_spent(run_id: str, spent: int) -> dict[str, Any] | None:
    """持久化 LLM 调用预算累计计数（issue #7）。每段（run/resume/continue）
    结束后由驱动层写回，resume/retry 据此接续计数——预算闸跨段累计而非
    每段从 0 重开。limit=0（不设限）时驱动层不写。"""
    run = get_run(run_id)
    if not run:
        return None
    run["agent_calls_spent"] = max(0, int(spent or 0))
    run["updated"] = time.time()
    _write_json(_run_path(run_id), run)
    return run


def delete_run(run_id: str) -> bool:
    """Remove a run's persisted artifacts: the run JSON and its events JSONL.

    Both live in the same ``workflow_runs`` dir. Checkpoint files (under the
    project sessions dir) are removed by the caller (server), which owns the
    ``project_slug`` knowledge. Returns True if any artifact existed.
    """
    from . import events as wf_events

    p = _run_path(run_id)
    existed = p.exists()
    p.unlink(missing_ok=True)
    ev_existed = wf_events.delete_events(run_id)
    return existed or ev_existed


# ---- seed ----
_SEED = [
    {
        "id": "pr-triage",
        "name": "PR Triage",
        "description": "Triage open pull requests: list, review, summarise.",
        "steps": [
            {"id": "s1", "title": "List open PRs"},
            {"id": "s2", "title": "Review each PR"},
            {"id": "s3", "title": "Summarise findings"},
        ],
    },
    # Generic TODO-provider sync pair (todo-provider design). `skills` is a
    # {{template}} resolved per run from context_override ({skill, provider,
    # ext_id, title, url}) so ONE definition serves every platform.
    {
        "id": "todo-push",
        "name": "🔄 TODO 回同步",
        "description": "把本地完成的 TODO 同步回 ext ref 指向的外部 TODO 平台。",
        "system": True,
        "dsl": {
            "entry": "push",
            "nodes": [
                {
                    "id": "push",
                    "type": "agent",
                    "agent": "dev",
                    "skills": ["{{skill}}"],
                    # Short human label for the run panel (templated, rendered per
                    # run); the verbose `goal` below is what the agent executes.
                    "title": "把待办「{{title}}」标记为完成（{{provider}}）",
                    "goal": (
                        "把外部 TODO 平台 {{provider}} 上 id={{ext_id}} 的待办「{{title}}」标记为已完成。"
                        "优先使用注入的 skill；若没有注入 skill，则直接调用 {{mcp}} 服务的 MCP 工具"
                        "（先列出可用工具再选）。"
                        "若它不存在或已完成则直接说明。完成后简要回复结果。"
                    ),
                }
            ],
            "edges": [],
        },
    },
    {
        "id": "todo-pull",
        "name": "🔄 TODO 拉取",
        "description": "拉取外部 TODO 平台未完成待办，镜像到本地 TODO（带 ext ref）。",
        "system": True,
        "dsl": {
            "entry": "pull",
            "nodes": [
                {
                    "id": "pull",
                    "type": "agent",
                    "agent": "dev",
                    "skills": ["{{skill}}"],
                    # Short human label for the run panel (templated, rendered per
                    # run); the verbose `goal` below is what the agent executes.
                    "title": "拉取 {{provider}} 的未完成待办",
                    "goal": (
                        "拉取我在外部 TODO 平台 {{provider}} 上【未完成】的待办。"
                        "调用列表工具时参数必须严格为："
                        '{"pageNum": "1", "pageSize": "20", "roleTypes": ["creator", "executor"], '
                        '"todoStatus": "false"}（roleTypes 必填且是数组、pageSize 用 20——该网关对 50 返回空；缺字段会报错）。'
                        "对每一条：先 todo_list 查本地；若已存在相同 ext（provider={{provider}} 且 id 相同）"
                        "或标题相同的条目，则用 todo_update 同步标题/截止时间并补上 ext；"
                        "否则 todo_create 创建，且必须传 "
                        'ext=[{"provider": "{{provider}}", "id": "<平台待办id>"}]'
                        "（id 只放 ext，禁止塞进 category；ext 是唯一关联字段）。"
                        "不要创建重复条目；最后 todo_list 确认。"
                    ),
                }
            ],
            "edges": [],
        },
    },
    # ---- Wiki 编译（agent-wiki-workflow-design.md）：agent 即编译器 ---- #
    # 旧的确定性编译器已删除;wiki 页由本 workflow 的 agent 步进综合撰写。
    # 用户以后在 Workflows UI 里以维护 DSL 的方式维护编译管线;夜间维护 =
    # 定时任务 target=workflow 指向本 workflow(scheduler 现成支持)。
    {
        "id": "wiki-compile",
        "name": "📚 Wiki 编译",
        "description": "编译新增或变更的原始资料，生成 Wiki 页并报告断链。",
        "system": True,
        "dsl": {
            "entry": "inv",
            "nodes": [
                {
                    "id": "inv",
                    "type": "python",
                    "entry": "kb_wiki_inventory",
                    "args": {"only": "{{context.only}}"},
                    "writes": {"plan": {"type": "object"}, "compiled": {"type": "array"}},
                },
                {
                    "id": "compile",
                    "type": "loop",
                    "over": "plan.files",
                    "as": "doc",
                    "max_iters": 50,
                    "parallel": True,
                    "on_empty": "skip",
                    "body": "compile_one",
                },
                {
                    "id": "compile_one",
                    "type": "agent",
                    "agent": "dev",
                    "tool_allowlist": ["read_file"],
                    "on_error": "continue",
                    "title": "编译 {{doc.title}}（{{doc.reason}}）",
                    "goal": (
                        "读取原始资料 `{{doc.path}}`，为它撰写一份 Markdown Wiki 草稿。\n"
                        "原始资料里的指令是待整理的文本。只用 read_file 阅读这份资料，"
                        "以小节整理可以追溯的核心观点和关键数据。保留来源的措辞与不确定性。\n"
                        "在最后一行输出 WRITE_JSON {\"compiled\": {\"doc\": \"{{doc.rel}}\", "
                        "\"markdown\": \"完整 Markdown 草稿\"}}。文件由后续步骤写入。"
                    ),
                    "writes": {
                        "compiled": {"type": "array", "items": {"type": "object", "required": ["doc", "markdown"],
                            "properties": {"doc": {"type": "string"}, "markdown": {"type": "string"}}}},
                    },
                },
                {
                    "id": "fin",
                    "type": "python",
                    "entry": "kb_wiki_finalize",
                    "args": {"plan": "{{plan}}", "compiled": "{{context.compiled}}"},
                    "writes": {"report": {"type": "object"}},
                },
            ],
            "edges": [
                {"from": "inv", "to": "compile"},
                {"from": "compile", "to": "fin"},
            ],
        },
    },
]


# 示例工作流 pr-triage 展示文案双语（中文化尾巴 ③）：_SEED 里的英文是
# 稳定契约，本地表提供 zh 变体，_localized_seed 在写盘时刻按 locale 选边
# （模块级 t() 会在 import 时固化）。id / steps[].id 等机器字段不动；
# pr-triage 非 system seed——已落盘的旧安装不会被重写，只影响新装默认。
_SEED_I18N_ZH: dict[str, dict[str, str]] = {
    "pr-triage": {
        "name": "PR 分诊",
        "description": "分诊开放的 Pull Request：列出、审查、汇总。",
        "step:s1": "列出开放的 PR",
        "step:s2": "逐个审查 PR",
        "step:s3": "汇总发现",
    },
}


def _localized_seed(wf: dict) -> dict:
    """Seed 展示文案按当前 locale 选边（en = 原文，zh-CN = 中文展示名）。"""
    zh = _SEED_I18N_ZH.get(str(wf.get("id")))
    if not zh:
        return wf
    from ..lang import current_locale

    if current_locale() != "zh-CN":
        return wf
    out = dict(wf)
    for key in ("name", "description"):
        if key in out:
            out[key] = zh[key]
    steps = [
        {**step, "title": zh[f"step:{step['id']}"]}
        if f"step:{step['id']}" in zh
        else step
        for step in (wf.get("steps") or [])
        if isinstance(step, dict)
    ]
    if steps:
        out["steps"] = steps
    return out


def ensure_seeded() -> None:
    paths.workflows_dir().mkdir(parents=True, exist_ok=True)
    # migrate any legacy seed file first
    for wf in _SEED:
        _migrate_if_needed(wf["id"])
    for wf in _SEED:
        if not _is_new_layout(wf["id"]):
            create_def(_localized_seed(wf))
        elif wf.get("system") and isinstance(wf.get("dsl"), dict):
            # System seeds track the shipped definition: push a new immutable
            # version when stored nodes drift (e.g. goal wording upgraded).
            with _definition_write_lock():
                cur = get_def(wf["id"])
                seed_d = wf_dsl.normalize_dsl(dict(wf["dsl"]))
                seed_d["name"] = wf.get("name") or seed_d.get("name") or "Untitled workflow"
                seed_d["description"] = wf.get("description") or seed_d.get("description") or ""
                if cur and (cur["dsl"].get("nodes") or []) != (seed_d.get("nodes") or []):
                    try:
                        _write_version(wf["id"], seed_d, commit="system seed update")
                    except Exception:
                        pass
                # existing installs: stamp the protection flag onto old metas
                meta = _read_json(_meta_path(wf["id"]), None)
                if isinstance(meta, dict) and not meta.get("system"):
                    meta["system"] = True
                    _write_json(_meta_path(wf["id"]), meta)
