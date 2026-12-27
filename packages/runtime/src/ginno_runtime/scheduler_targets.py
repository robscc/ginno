"""调度执行目标：workflow 目标（执行/续跑）、结果收集与 LLM 摘要。

从 scheduler.py 拆出（纯搬移）：scheduler 继续 re-export 这些符号，
外部调用方零改动。
"""

from __future__ import annotations

import asyncio
import logging
import time

from . import models as models_mod
from . import providers as prov_mod
from . import schedule_store as store
from . import usage as usage_mod
from . import usage_store
from . import workflows as wf_store
from .lang import t
from .scheduler_events import schedule_events

_log = logging.getLogger("ginno.schedule")

POLL_RUN_S = 5.0  # workflow run 终态轮询步进
SUMMARY_MAX_CHARS = 160


def resolve_workflow_target(target: dict) -> tuple[dict | None, str | None]:
    from .workflows.store import get_published_def

    workflow_id = str(target.get("workflow_id") or "")
    version = target.get("workflow_version")
    if version is None:
        wf = wf_store.get_def(workflow_id)
        return wf, None if wf else "workflow_missing"
    if type(version) is not int or version < 1:
        return None, "invalid_workflow_version: expected a positive integer"
    wf = get_published_def(workflow_id, version)
    return wf, None if wf else f"workflow_version_unavailable: v{version} ({workflow_id})"


def workflow_target_input_errors(wf: dict, target: dict) -> tuple[list[str], list[str]]:
    ctx = (wf.get("dsl") or {}).get("context") or {}
    schema = ctx.get("schema")
    initial = ctx.get("initial")
    override = target.get("context_override")
    missing = store.missing_required_inputs(schema, initial, override)
    if missing or target.get("workflow_version") is None:
        return missing, []
    if override is not None and not isinstance(override, dict):
        return [], ["context_override must be an object"]
    from .workflows.nodes.base import validate_against

    # Older workflow schemas may omit the top-level type.
    return [], validate_against({"type": "object", **(schema or {})}, {**(initial or {}), **(override or {})})


async def _run_workflow_target(task: dict, row: dict) -> dict:
    """workflow 目标：headless run（POST /api/workflow_runs 的内联版 + origin 标记）。"""
    from .api.workflows import _run_workflow_bg, _spawn_run_task

    target = task.get("target") or {}
    wf, error = resolve_workflow_target(target)
    if wf is None:
        return {"ok": False, "error": error, "text": ""}
    missing, invalid = workflow_target_input_errors(wf, target)
    if missing:
        return {"ok": False, "error": f"missing_input: {', '.join(missing)}", "text": ""}
    if invalid:
        return {"ok": False, "error": f"invalid_input: {'; '.join(invalid)}", "text": ""}
    override = target.get("context_override")
    if not isinstance(override, dict):
        override = None
    run = wf_store.create_run(
        wf,
        session_id=None,
        present_in_session_id=None,
        context_override=override,
        origin="schedule",
    )
    row["workflow_run_id"] = run["id"]
    _log.info(
        "schedule_run_start run=%s task=%s wf_run=%s type=workflow",
        row["run_id"], task.get("id"), run["id"],
    )
    # Fixed tasks execute the exact snapshot already checked above.
    snapshot = wf if target.get("workflow_version") is not None else None
    _spawn_run_task(
        run["id"], _run_workflow_bg(run["id"], wf["id"], override, workflow_snapshot=snapshot),
    )
    # 5s 步进轮询 run 终态（§3.7）
    while True:
        cur = wf_store.get_run(run["id"])
        if not cur or cur.get("status") in wf_store.TERMINAL_STATUSES:
            break
        await asyncio.sleep(POLL_RUN_S)
    status = (cur or {}).get("status")
    if status == "done":
        inp, out = _usage_tokens(run_id=run["id"], since=row["started_at"])
        text = await _run_final_output(run["id"], cur or {})
        return {"ok": True, "error": None, "input_tokens": inp, "output_tokens": out, "text": text}
    return {"ok": False, "error": (cur or {}).get("error") or f"run {status}", "text": ""}


async def _resume_workflow_target(task: dict, row: dict) -> dict:
    """workflow 目标续跑：同一 wf run（thread_id == run_id 的 checkpoint 在盘上）
    用 ``_continue_run_bg`` 以 input=None 从最后提交的 superstep 继续——已完成
    步不重跑。lifespan 里 workflows 的 ``_reconcile_orphan_runs`` 先把孤儿 run
    翻成了 interrupted，``_continue_run_bg`` 会置回 running 并续跑；checkpoint
    缺失时 engine 报 no-resumable-checkpoint，经终态轮询落 error。"""
    from .api.workflows_runs import _continue_run_bg, _spawn_run_task

    wf_run_id = row.get("workflow_run_id")
    if not wf_run_id or not wf_store.get_run(wf_run_id):
        return {"ok": False, "error": "workflow_run_missing", "text": ""}
    _log.info(
        "schedule_run_resume run=%s task=%s wf_run=%s type=workflow",
        row["run_id"], task.get("id"), wf_run_id,
    )
    _spawn_run_task(wf_run_id, _continue_run_bg(wf_run_id, row.get("workflow_id") or "", None))
    while True:
        cur = wf_store.get_run(wf_run_id)
        if not cur or cur.get("status") in wf_store.TERMINAL_STATUSES:
            break
        await asyncio.sleep(POLL_RUN_S)
    status = (cur or {}).get("status")
    if status == "done":
        inp, out = _usage_tokens(run_id=wf_run_id, since=row["started_at"])
        text = await _run_final_output(wf_run_id, cur or {})
        return {"ok": True, "error": None, "input_tokens": inp, "output_tokens": out, "text": text}
    return {"ok": False, "error": (cur or {}).get("error") or f"run {status}", "text": ""}


# --------------------------------------------------------------------------- #
# 结果收集 + LLM 摘要
# --------------------------------------------------------------------------- #
def _usage_tokens(
    *, session_id: str | None = None, run_id: str | None = None, since: float
) -> tuple[int, int]:
    """从 usage 日志聚合本次执行的 tokens（prompt 目标按 session、workflow 按
    run turn_id 关联）。usage 记录是账本真值，这里只读不写。"""
    want = session_id or run_id or ""
    key = "session_id" if session_id else "turn_id"
    frm = time.strftime("%Y-%m-%d", time.localtime(since))
    inp = out = 0
    try:
        today = time.strftime("%Y-%m-%d", time.localtime())
        for e in usage_store.iter_range(frm, today):
            if e.get(key) == want:
                inp += int(e.get("input_tokens") or 0)
                out += int(e.get("output_tokens") or 0)
    except Exception:  # noqa: BLE001
        pass
    return inp, out


async def _last_assistant_text(session_id: str, slug: str) -> str:
    """prompt 目标摘要输入 = 末条助手消息（§3.7）。"""
    try:
        from .checkpointer import FileCheckpointer

        tup = await FileCheckpointer(slug).aget_tuple({"configurable": {"thread_id": session_id}})
        messages = (
            (tup.checkpoint.get("channel_values") or {}).get("messages")
            if tup and tup.checkpoint else []
        )
        for m in reversed(messages or []):
            if getattr(m, "type", None) == "ai":
                from .graph import text_of_content

                t = text_of_content(m.content).strip()
                if t:
                    return t
    except Exception:  # noqa: BLE001
        pass
    return ""


async def _run_final_output(run_id: str, run: dict) -> str:
    """workflow 目标摘要输入 = run 最终输出（§3.7）：优先 run 记录的步产出；
    agent 步的 result 文本只落在 state ``results`` 通道，则从 run 检查点兜底读取。"""
    for s in reversed(run.get("steps") or []):
        t = str(s.get("output") or "").strip()
        if t:
            return t
    try:
        from .checkpointer import FileCheckpointer

        tup = await FileCheckpointer("default").aget_tuple({"configurable": {"thread_id": run_id}})
        results = (
            (tup.checkpoint.get("channel_values") or {}).get("results")
            if tup and tup.checkpoint else None
        )
        if isinstance(results, dict) and results:
            text = str(list(results.values())[-1] or "").strip()
            # WRITE_JSON 尾巴是机器协议，对摘要无意义
            cut = text.find("\nWRITE_JSON")
            if cut != -1:
                text = text[:cut]
            return text.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


# (EN, ZH) system-prompt pair for the ≤160-char run summary; selected at call
# time via t() (scheduler runs outside any request → settings-resolved locale).
_SUMMARY_SYSTEM = (
    "You are an execution summarizer. Compress the given execution result into "
    "a summary of at most 160 characters. Output only the summary text itself "
    "— no prefix, quotes, or explanation.",
    "你是执行摘要助手。把给定的执行结果压缩成不超过 160 字的中文摘要，"
    "只输出摘要文本本身，不要任何前缀、引号或解释。",
)


async def _llm_summary(task: dict, row: dict, text: str) -> None:
    """一次 ≤160 字的廉价摘要调用（任务同款模型）。成功 → 同 run_id 追加末行
    替位摘要；失败 → 纯截断兜底已在终态行里，摘要永远不缺席（§10 决议 6）。
    调用计入 usage（source="schedule"）。"""
    provider = None
    model_name = None
    session_id = row.get("session_id")
    if session_id:
        from .session_meta import _find_meta

        meta, _ = _find_meta(session_id) or ({}, None)
        provider = (meta or {}).get("provider")
        model_name = (meta or {}).get("model")
    provider = provider or prov_mod.get_default_provider()
    model_name = model_name or prov_mod.model_for_provider(prov_mod.load_providers(), provider)
    try:
        model = models_mod.build_model(provider, model_name, session_id=session_id)
        from langchain_core.messages import HumanMessage, SystemMessage

        resp = await model.ainvoke(
            [SystemMessage(content=t(*_SUMMARY_SYSTEM)), HumanMessage(content=text[:4000])]
        )
        from .graph import text_of_content

        s = text_of_content(resp.content).strip()[:SUMMARY_MAX_CHARS]
        u = usage_mod.extract_usage(resp)
        if u:
            usage_store.record(
                input_tokens=u["input_tokens"],
                output_tokens=u["output_tokens"],
                cache_read_tokens=u["cache_read_tokens"],
                cache_creation_tokens=u["cache_creation_tokens"],
                provider=provider or "",
                model=model_name or "",
                source="schedule",
                session_id=session_id,
                project_slug=(task.get("target") or {}).get("project_slug"),
                agent_id=(task.get("target") or {}).get("agent_id"),
                turn_id=row.get("run_id"),
            )
    except Exception:  # noqa: BLE001 — 断网/模型失败：回退纯截断（终态行已有）
        _log.warning("schedule_summary_failed run=%s", row.get("run_id"), exc_info=True)
        return
    if not s:
        return
    # 同 run_id 追加末行（末行胜出），只更新 summary 字段
    updated = {**row, "summary": s}
    store.record_run(updated)
    schedule_events().emit("run_finished", {"run": updated})
