"""History compaction — local summarization (plan E3 + E4).

Ginno re-sends the full message history on every model call and (pre-E3)
never trimmed it, so long sessions grew without bound. This module ports the
"local" branch of Codex's compaction ladder:

* Trigger: at turn entry, estimated history tokens exceed
  ``settings.context.compact_threshold_tokens`` (default 500k).
* Split: at a user-turn boundary, keeping the most recent
  ``compact_keep_turns`` user turns verbatim.
* Summarize the prefix with the session's own model (no tools bound).
* Rewrite the thread state via ``graph.update_state``: delete all old
  messages, append ``[conversation summary]`` + fresh copies of the kept
  tail. Correct order = summary BEFORE the kept turns, hence the full
  delete-then-re-add (add_messages appends new ids in given order).
* E4: after compaction the caller re-injects the current WorldState so the
  compressed history can't lose the world facts (date, role, permissions).

Only runs when no interrupt is pending (``state.next`` empty) — never
disturb a turn paused at a permission prompt.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)

from . import compaction_stats, jsonx
from .context_activity import LEGACY_WS_UPDATE_MARKERS
from .graph_messages import text_of_content
from .lang import t
from .tokens import estimate_messages_tokens
from .tools.ask_tools import ASK_TOOL_NAMES
from .usage import last_chat_input_tokens, last_turn_growth_tokens
from .world_state import (
    ALL_CONTEXT_PREFIXES,
    MID_COMPACT_PREFIX,
    SUMMARY_MSG_PREFIX,
    render_reinjection,
    summary_lead_in,
)

# sidecar.log 的 RotatingFileHandler 只挂在 "ginno.turn"（server_shared._log）
# 上；独立命名的 "ginno.compaction" propagate 到无 handler 的 root，
# triggered/done 等 INFO 全部静音——2026-11-21 会话 7978b… 排障全程盲飞，
# 只能靠 usage/jsonl 侧写定罪。复用 _log（与 mods/tasks 等 8 个模块同
# 路数）；server_shared import-light，顶部引入无循环。
from .server_shared import STEER_CONTEXT_KEY
from .server_shared import _log as log

# --------------------------------------------------------------------------- #
# 拆出的子模块（re-export：本模块对外符号面保持不变）
# --------------------------------------------------------------------------- #
from .compaction_breaker import (  # noqa: F401 — re-export
    BREAKER_KIND,
    _BREAKER,
    _MID_FAILURES,
    _MID_LAST_FAILURE_PROJECTED,
    _MID_STATE,
    _announce_breaker,
    _breaker_limits,
    breaker_open,
    breaker_state,
    mid_turn_compacted,
    reset_breaker,
    reset_mid_compact_state,
)
from .compaction_messages import (  # noqa: F401 — re-export
    _HANDOFF_ENVELOPE,
    _copy_with_new_id,
    _human_source,
    _is_machine_context_msg,
    _msg_line,
    _receipt_artifact,
    is_steered,
)
from .compaction_summary import (  # noqa: F401 — re-export
    _ANALYSIS_TAG_RE,
    _MID_SUMMARY_SYSTEM,
    _SUMMARY_SYSTEM,
    _SUMMARY_TAG_RE,
    _compact_summary_prompt,
    _invoke_compact_summary,
    _parse_summary_output,
    _summary_batches,
    _summary_model,
    _summary_retryable,
    _summary_system_message,
)


def find_split_index(messages: list[BaseMessage], keep_turns: int) -> int:
    """Index of the HumanMessage that starts the kept tail.

    Everything before the index gets summarized; the N-th-from-last user turn
    and everything after it stays verbatim. Returns 0 when there is nothing
    worth compacting (fewer than keep_turns+1 user turns).
    """
    human_idx = [
        i
        for i, m in enumerate(messages)
        if isinstance(m, HumanMessage) and not is_steered(m) and not _is_machine_context_msg(m)
    ]
    if len(human_idx) <= keep_turns:
        return 0
    return human_idx[-keep_turns]


def _effective_compact_threshold(settings: dict, session: dict | None = None) -> int:
    """压缩阈值 = min(compact_threshold_tokens(默认 500k), 模型窗口×0.75)。

    阈值跟随模型窗口（2026-11-04，会话 1a0c1d77 实测）：默认 500k 是 1M
    窗口时代的基线——小窗口模型（200k/128k）上下文撑满时 estimate 仍远低
    于 500k，压缩永不触发（前端占比已 >100%）。已知窗口时收紧到
    窗口×0.75；窗口未知（0）维持原行为。

    窗口按 **本会话** 的模型配置解析（2026-11-07，P1）：优先 session 的
    ``model_provider``（配置 id）+ ``model_name``，与 TopBar 圆环/usage 落库
    同一条 ``resolve_session_model`` 链；会话信息缺失时退回全局默认配置
    （原行为）。此前恒用全局默认配置——会话切到非默认模型（如 512k 的
    智谱官方而默认是 600k 的中转）时阈值按错误的窗口计算。
    """
    threshold = int(settings.get("compact_threshold_tokens", 500000))
    try:
        from .providers import context_window_for, get_config, get_default_config

        _cfg_id = (session or {}).get("model_provider") or get_default_config()
        _cfg = get_config(_cfg_id) or {}
        _win = context_window_for(_cfg, (session or {}).get("model_name"))
        if _win > 0:
            threshold = min(threshold, int(_win * 0.75))
    except Exception:
        pass
    return threshold


@asynccontextmanager
async def compaction_activity(
    session_id: str,
    turn_id: str | None = None,
    *,
    reservation: dict[str, str | float] | None = None,
    reuse: bool = False,
    estimated_summary_s: float | None = None,
):
    """Expose compaction phases to connected and reconnecting clients.

    Manual commands reserve the state before their task is spawned. Their
    summarizer reuses that state without releasing it before the command ends.
    """
    from .server_shared import _COMPACTING, _push_session_event

    existing = _COMPACTING.get(session_id) if reuse else None
    state = (
        existing
        if existing is not None
        else (reservation if reservation is not None else {"stage": "summarizing"})
    )
    state.setdefault("started_at", time.time())
    if estimated_summary_s is not None:
        state["estimated_summary_s"] = estimated_summary_s
        state["summary_started_at"] = time.time()
    _COMPACTING[session_id] = state

    async def publish(stage: str) -> None:
        try:
            await _push_session_event(
                session_id,
                "context.compacting",
                {**state, "stage": stage},
                turn_id,
            )
        except Exception:  # noqa: BLE001 — status delivery must not disrupt compaction
            log.debug(
                "compaction_status_failed session=%s stage=%s", session_id, stage, exc_info=True
            )

    async def writing() -> None:
        if _COMPACTING.get(session_id) is state:
            state["stage"] = "writing"
            await publish("writing")

    try:
        if existing is None or estimated_summary_s is not None:
            await publish("summarizing")
        yield writing
    finally:
        if existing is None and _COMPACTING.get(session_id) is state:
            _COMPACTING.pop(session_id)
            await publish("done")


async def maybe_compact_history(
    session: dict[str, Any],
    config: dict,
    ctx_factory=None,
    force: bool = False,
    abort_event=None,
) -> dict | None:
    """Check threshold and compact. Returns stats dict or None.

    ``session`` is the server's in-memory session dict (needs "graph",
    "model", "project_slug", "session_id"). ``ctx_factory`` builds the
    SessionCtx for the E4 world re-injection text.

    ``force=True`` is the manual ``/compact`` path: explicit user intent, so
    it bypasses the token threshold AND the ``compaction_enabled`` auto flag.
    The interrupt guard below still applies — never rewrite state of a turn
    parked at a permission prompt.

    ``abort_event`` (asyncio.Event, turn path only): the cooperative stop
    signal. The summarizer call can run for minutes on a huge history —
    a user pressing ⏹ mid-compaction must not wait for it (2026-10-27,
    session 150bcced: stop at 10:35 took effect 10:37:09, seg_len=0).
    The LLM call races the event; on abort the call is cancelled, nothing
    is written, and None is returned so the turn proceeds to its (already
    pre-armed) TurnStopped close-out. force=True callers pass no event —
    an explicit /compact is intent to finish regardless.
    """
    from .world_state import context_settings

    settings = context_settings()
    if not force and not settings.get("compaction_enabled", True):
        return None

    graph = session["graph"]
    state = await graph.aget_state(config)
    if state is None or getattr(state, "next", None):
        return None  # nothing stored, or paused at an interrupt — leave alone
    messages = list((state.values or {}).get("messages", []))
    session_id = str(session.get("session_id") or "")
    if not force and breaker_open(session_id, settings):
        log.info(
            "compaction_skipped_breaker session=%s state=%s",
            session_id,
            breaker_state(session_id),
        )
        return None
    threshold = _effective_compact_threshold(settings, session)
    # 分子与 TopBar 圆环同口径（2026-11-07，会话 1a0c1d77：真实 491k 显示
    # 81% 却零触发）：优先取最近一次**对话调用**的全量 prompt（usage log 的
    # input_tokens，含缓存读写）——本地估算对工具输出/代码/JSON 低估 ~20%
    # （491k 真实 vs 392k 估算），按估算对比窗口×0.75 意味着真实占用 ~93%
    # 才触发，模型在此之前就可能 overflow。无 usage 记录（新会话/首 turn）
    # 时回退估算。force 路径（手动 /compact）本就绕过阈值，不查。
    current_tokens = (
        last_chat_input_tokens(session_id) if not force else estimate_messages_tokens(messages)
    )
    est_tokens = estimate_messages_tokens(messages)
    if current_tokens is None:
        current_tokens = est_tokens
        basis = "estimate"
    else:
        basis = "usage"
    # P0 外推充裕化（2026-11-21，技术方案 Raw/2026-11-21-turn中压缩）：
    # 当前未超但「再跑一个同规模 turn 就超」→ 也压（reason=forecast，
    # 前端可区分预防性压缩）。增量口径见 usage.last_turn_growth_tokens。
    # headroom 默认 8k：外推本身就是估算，留冗余防抖（压了又立刻真触发）。
    growth = last_turn_growth_tokens(session_id) if not force else None
    if growth is not None:
        growth = min(growth, threshold // 4)  # Bound sparse-history forecasts by session size.
    forecast_exceeded = bool(
        growth
        and current_tokens + growth
        >= threshold + int(settings.get("compact_forecast_headroom_tokens", 8192))
    )
    if not force and current_tokens < threshold and not forecast_exceeded:
        return None

    keep_turns = max(1, int(settings.get("compact_keep_turns", 3)))
    # 观测（2026-11-04）：自动压缩触发曾在 sidecar.log 零痕迹，排障全靠猜
    # （本日 890e49866 138k→71k 一案）。在决策点与完成点各打一条 INFO。
    # basis=usage|estimate 标明分子口径，直接对照圆环百分比。
    log.info(
        "compaction_triggered session=%s force=%s tokens=%d basis=%s est_tokens=%d threshold=%d forecast=%s growth=%d",
        session_id,
        force,
        current_tokens,
        basis,
        est_tokens,
        threshold,
        forecast_exceeded,
        growth or 0,
    )
    split = find_split_index(messages, keep_turns)
    if split <= 0:
        return None
    old, keep = messages[:split], messages[split:]

    if session.get("model") is None:
        return None

    # Mods tap (claude-code-mods-design.md §5.3 session.compact, P2): a chain
    # that answers {skip} aborts THIS compaction only — the next turn re-checks
    # the threshold. Raised only once compaction is actually decided (not on
    # every turn's threshold check); the 2s deadline keeps the turn path fast.
    from .mods.events import dispatch_session_compact

    if await dispatch_session_compact(
        session_id,
        tokens=int(estimate_messages_tokens(messages)),
        threshold=threshold,
        force=force,
        messages=len(messages),
    ):
        log.info("compaction skipped by mod session=%s force=%s", session_id, force)
        return None

    transcript = "\n".join(_msg_line(m) for m in old)
    # 停止信号已置位就直接放弃：压缩是优化，绝不拖着一个已被叫停的回合。
    if abort_event is not None and abort_event.is_set():
        log.info("compaction aborted before summary session=%s", session_id)
        return None
    turn_id = (config.get("configurable") or {}).get("turn_id")
    summary_input = [
        _summary_system_message(),
        HumanMessage(
            content=t(
                f"Summarize the following conversation:\n\n{transcript}",
                f"请总结以下对话记录:\n\n{transcript}",
            )
        ),
    ]
    input_chars = sum(len(message.content) for message in summary_input)
    estimate = await asyncio.to_thread(compaction_stats.predict, len(old), input_chars=input_chars)
    if abort_event is not None and abort_event.is_set():
        return None
    async with (
        compaction_activity(
            session_id, turn_id, reuse=force, estimated_summary_s=estimate
        ) as writing,
        compaction_stats.measure(len(old), input_chars) as summarized,
    ):
        # The model can change while waiting for the hook or publishing the status.
        model = session.get("model")
        if model is None:
            return None
        provider = session.get("model_provider") or ""
        model_name = session.get("model_name") or ""
        agent_id = session.get("agent_id") or None

        def _summarizer_failed(e: Exception) -> None:
            opened = note_compaction(session_id, "failed", settings, f"{type(e).__name__}: {e}")
            if opened:
                _announce_breaker(
                    (config.get("configurable") or {}).get("project_slug"), session_id, opened
                )

        if abort_event is None:
            try:
                summary_resp = await model.ainvoke(summary_input)
            except Exception as e:  # noqa: BLE001 — recorded, then reported as before
                _summarizer_failed(e)
                raise
        else:
            summary_task = asyncio.ensure_future(model.ainvoke(summary_input))
            stop_task = asyncio.ensure_future(abort_event.wait())
            try:
                await asyncio.wait({summary_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
                if not summary_task.done():
                    log.info("compaction aborted by stop session=%s", session_id)
                    return None
                try:
                    summary_resp = await summary_task
                except Exception as e:  # noqa: BLE001 — recorded, then reported as before
                    _summarizer_failed(e)
                    raise
            finally:
                stop_task.cancel()
                if not summary_task.done():
                    summary_task.cancel()

        summary = _parse_summary_output(str(getattr(summary_resp, "content", "") or "")).strip()
        if summary:
            summarized()
        else:
            opened = note_compaction(session_id, "empty", settings)
            if opened:
                _announce_breaker(
                    (config.get("configurable") or {}).get("project_slug"), session_id, opened
                )
        # 压缩摘要也是真金白银的模型调用：记入用量流水（source="compaction"，
        # 会话归属）。此前完全没记账——记账点挂在 _stream_graph 的消息流上，
        # 这里直连 model.ainvoke 绕过了它（2026-10-12 用户指出「压缩的也要
        # 算进去」）。best-effort：绝不影响压缩主流程。
        try:
            from . import usage_store
            from .usage import extract_usage

            u = extract_usage(summary_resp)
            if u:
                _cfg_slug = (config.get("configurable") or {}).get("project_slug") or "default"
                usage_store.record(
                    input_tokens=u["input_tokens"],
                    output_tokens=u["output_tokens"],
                    cache_read_tokens=u["cache_read_tokens"],
                    cache_creation_tokens=u["cache_creation_tokens"],
                    provider=provider,
                    model=model_name,
                    source="compaction",
                    session_id=session_id or None,
                    project_slug=_cfg_slug,
                    agent_id=agent_id,
                )
                log.info(
                    "compaction_usage_recorded session=%s in=%d out=%d",
                    session_id,
                    u["input_tokens"],
                    u["output_tokens"],
                )
        except Exception:  # noqa: BLE001
            log.debug("compaction_usage_record_failed session=%s", session_id, exc_info=True)
        if not summary:
            return None

        new_messages: list[BaseMessage] = [
            RemoveMessage(id=m.id) for m in messages if getattr(m, "id", None)
        ]
        summary_msg = HumanMessage(
            content=f"{SUMMARY_MSG_PREFIX}\n{summary_lead_in()}\n\n{summary}",
            id=f"summary_{uuid.uuid4().hex[:10]}",
        )
        new_messages.append(summary_msg)
        new_messages.extend(_copy_with_new_id(m) for m in keep)
        await writing()
        try:
            await graph.aupdate_state(config, {"messages": new_messages}, as_node="agent")
        except ValueError:
            # 写回竞态自愈（2026-11-21，会话 7978b…）：summarizer 是分钟级窗口，
            # 期间并发 turn 可能推进 checkpoint——旧快照构造的 RemoveMessage 引用
            # 的 id 在新 checkpoint 中不存在时，langgraph add_messages 的严格删除
            # 校验抛 ValueError（此前直接 compaction_failed：压缩白跑、摘要作废、
            # ERROR 撒日志吓人）。分两种情况：
            #   1) 批次其实已落盘（本例实况：writer 已 put 成功，branch 路由阶段
            #      重放应用才炸）→ summary id 已在最新 state，视为成功，绝不重放
            #      （重放会叠加重复摘要）；
            #   2) 快照漂移且未落盘 → 重读最新 state，全删当前消息 + 依序重建
            #      [summary] + keep 副本 + 并发消息副本（并发追加的消息不在旧
            #      快照、也不在摘要覆盖范围，复制到尾部保信息不丢），重试一次；
            #      再失败由调用方兜底（下 turn 再评估）。
            state2 = await graph.aget_state(config)
            if state2 is None or getattr(state2, "next", None):
                raise
            msgs2 = list((state2.values or {}).get("messages", []))
            ids2 = {getattr(m, "id", None) for m in msgs2}
            if summary_msg.id in ids2:
                log.info(
                    "compaction_race_already_applied session=%s msgs_after=%d",
                    session_id,
                    len(msgs2),
                )
            else:
                old_ids = {m.id for m in messages if getattr(m, "id", None)}
                if [getattr(m, "id", None) for m in msgs2] == [
                    getattr(m, "id", None) for m in messages
                ]:
                    raise  # 快照未漂移：同批次重放无意义，按失败上报
                # 审计 F（2026-11-21）：重试批次改为「全删 + 依序重建」。
                # 旧实现交集删除保留并发消息在原位、[summary, keep] 追加其后
                # ——落盘顺序变成 [并发消息, summary, keep]，摘要排到了最新消息
                # 之后：时序与正常压缩结果（summary 在最前）相反，后续
                # find_split_index / 尾窗语义都会把 keep 误当更旧内容。新时序
                # 依序追加 [summary] + keep 副本 + 并发消息副本（msgs2 中不在
                # 旧快照 id 集的，复制换新 id），与无竞态路径的产物一致。
                retry: list[BaseMessage] = [
                    RemoveMessage(id=m.id) for m in msgs2 if getattr(m, "id", None) is not None
                ]
                retry.append(summary_msg)
                retry.extend(_copy_with_new_id(m) for m in keep)
                retry.extend(
                    _copy_with_new_id(m)
                    for m in msgs2
                    if getattr(m, "id", None) is not None and m.id not in old_ids
                )
                await graph.aupdate_state(config, {"messages": retry}, as_node="agent")
                log.info(
                    "compaction_race_retried session=%s snapshot_msgs=%d current_msgs=%d",
                    session_id,
                    len(messages),
                    len(msgs2),
                )
                new_messages = retry
        log.info(
            "compaction_done session=%s old_msgs=%d new_msgs=%d est_tokens_after=%d",
            session_id,
            len(messages),
            len(new_messages),
            estimate_messages_tokens(new_messages),
        )

        # 熔断口径：压完仍不低于阈值 = 本次无效（保留窗口本身过大，再压也
        # 降不下来）。连续无效与失败同样计数，避免每轮重复一次昂贵摘要。
        opened = note_compaction(
            session_id,
            "ok" if estimate_messages_tokens(new_messages) < threshold else "ineffective",
            settings,
            f"est_after={estimate_messages_tokens(new_messages)} threshold={threshold}",
        )
        if opened:
            _announce_breaker(
                (config.get("configurable") or {}).get("project_slug"), session_id, opened
            )

        # P0（2026-11-21，会话 7978b…）：压缩成功后立即落一条上下文基线，堵
        # 「压完立即再压」——E3 阈值判定的 usage 口径（last_chat_input_tokens）
        # 取最近一条非 sideband 记录，压缩后到下个真实对话记录之间它仍是压缩
        # 前的巨值，紧接着的 turn（task 回传类自动 turn）E3 会立即再触发一次
        # 压缩：白跑摘要，还放大写回竞态窗口。context_baseline 不在
        # NON_CONTEXT_SOURCES，last_chat_input_tokens / TopBar 圆环（同分子）
        # 即时校正到压缩后水位。
        try:
            from . import usage_store

            usage_store.record(
                input_tokens=estimate_messages_tokens(new_messages),
                output_tokens=0,
                cache_read_tokens=0,
                cache_creation_tokens=0,
                provider="",
                model="",
                source="context_baseline",
                session_id=session_id or None,
                project_slug=str(
                    (config.get("configurable") or {}).get("project_slug") or "default"
                ),
                agent_id=None,
            )
        except Exception:  # noqa: BLE001 — 基线是辅助，失败不影响压缩结果
            log.debug("compaction_baseline_record_failed session=%s", session_id, exc_info=True)

        # E4 — re-assert the world after compression.
        reinject_text = None
        if ctx_factory is not None:
            reinject_text = render_reinjection(ctx_factory())

        return {
            "compacted_messages": len(old),
            "kept_messages": len(keep),
            "summary_chars": len(summary),
            "reinject": reinject_text,
        }


#: 熔断表容量上限留在本模块：note_compaction 的读侧在本模块命名空间，
#: 守卫测试 monkeypatch 的也是本模块属性。
_BREAKER_MAX_SESSIONS = 500


def note_compaction(
    session_id: str, outcome: str, settings: dict | None = None, detail: str = ""
) -> dict | None:
    """Record one compaction outcome. Returns the breaker state when it just opened."""
    from .world_state import context_settings

    sid = str(session_id or "")
    if not sid or outcome not in ("ok", "failed", "empty", "ineffective"):
        return None
    if outcome == "ok":
        _BREAKER.pop(sid, None)
        return None
    if len(_BREAKER) >= _BREAKER_MAX_SESSIONS and sid not in _BREAKER:
        # Bound the table: drop the oldest closed entry, never an open breaker.
        closed = [k for k, v in _BREAKER.items() if v.get("opened_at") is None]
        if not closed:
            return None
        _BREAKER.pop(min(closed, key=lambda k: _BREAKER[k]["since"]), None)
    state = _BREAKER.setdefault(
        sid, {"failures": 0, "opened_at": None, "reason": None, "detail": "", "since": time.time()}
    )
    state["failures"] += 1
    state["reason"] = outcome
    state["detail"] = detail[:200]
    limit, _ = _breaker_limits(settings or context_settings())
    if state["failures"] >= limit and state["opened_at"] is None:
        state["opened_at"] = time.time()
        log.warning(
            "compaction_breaker_open session=%s failures=%d reason=%s detail=%s",
            sid,
            state["failures"],
            outcome,
            state["detail"],
        )
        return dict(state)
    return None



def _midturn_tokens(messages: list) -> int | None:
    """Project from the latest AI usage and trailing tools, or signal a full estimate."""
    from .usage import extract_usage

    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, ToolMessage):
            continue
        if not isinstance(msg, AIMessage):
            break
        usage = extract_usage(msg)
        if usage and usage["input_tokens"] > 0:
            return (
                usage["input_tokens"]
                + usage["output_tokens"]
                + estimate_messages_tokens(messages[i + 1 :])
            )
        break  # Never reuse a stale measurement from an earlier step.
    return None


def _record_mid_turn_baseline(
    protected: list, tail: list, summary: str, session_id: str, cfg: dict
) -> None:
    """压后落一条 context_baseline 基线（input=压缩后 protected+tail+summary
    的估算，堵「压完立即又超软限」）。best-effort，绝不影响节点结果。

    必须在退出 compaction_activity 之前调用：done 事件一经推送，前端立刻
    按 GET /usage 重拉圆环（ChatStream 的 contextReload），而
    ``last_chat_input_tokens`` 只认 usage 日志——基线晚于 done 写入时，
    那次重拉读回的仍是压缩前的最后一条对话记录（2026-12-23 会话 7978b…
    实测：done→基线间隔 8ms，圆环压完仍显示 71%）。"""
    summary_msg = HumanMessage(content=("[compact] 前段对话已压缩摘要（turn 中自动压缩）：\n" + summary))
    try:
        from . import usage_store

        usage_store.record(
            input_tokens=estimate_messages_tokens(protected + tail + [summary_msg]),
            output_tokens=0,
            cache_read_tokens=0,
            cache_creation_tokens=0,
            provider="",
            model="",
            source="context_baseline",
            session_id=session_id or None,
            project_slug=str(cfg.get("project_slug") or "default"),
            agent_id=None,
        )
    except Exception:  # noqa: BLE001
        import logging as _logging

        _logging.getLogger("ginno_runtime.midcompact").debug(
            "mid_compact_baseline_record_failed", exc_info=True
        )


def compact_check_node_factory(model_getter):
    """turn 中压缩检查节点（P1，2026-11-21 mid-turn compaction 方案）。

    接在 tools→agent 之间，每轮工具循环检查（最近调用用量加工具结果，缺失时回退本地估算）；
    超软限（阈值−headroom）时对「历史轮次 + 当前 turn 前段」做摘要压缩、
    **保留当前 turn 尾窗**（工作记忆），以 RemoveMessage + 摘要消息的
    state 更新落地——add_messages reducer 语义天然串行，无 checkpoint
    双写者（这正是不复用 turn 外 maybe_compact_history 的原因：它直接
    aupdate_state，与本 graph run 并发冲突）。

    节流：每 turn ≤2 次（模块级 _MID_STATE 计数，见上方审计 B 注释）；
    触发后软限 ×1.25 抬升（防「压完立刻又超」循环）；2 次后放行让模型
    自然报错（保留可诊断性）。
    """
    import logging as _logging

    from .server_shared import _SESSIONS

    _mclog = _logging.getLogger("ginno_runtime.midcompact")

    # config 参数必须**不带注解**（或 Optional[RunnableConfig]）：langgraph
    # 的 RunnableCallable 只向无注解/正确注解的 config 参数注入配置——
    # 注解成 dict | None / RunnableConfig | None（PEP604 UnionType 不在
    # 其接受表内）时静默不注入（仅发 UserWarning），节点内 config 恒为
    # None，thread_id/session_id 全空（审计 C 的深层根因，2026-11-21
    # 集成测试实测定罪：_MID_STATE 落了个 "" key）。
    async def compact_check(state: dict, config=None) -> dict:
        from .world_state import context_settings as _cs

        settings = _cs()
        if not settings.get("compact_mid_turn", True):
            return {}
        messages = state.get("messages") or []
        # 审计 C（P1）：路由 id 读 thread_id——全仓 config 只有 thread_id /
        # project_slug，旧读法恒拿空 session_id，事件全被 _push_session_event
        # 的空 sid 早退丢掉。节流 key（审计 B）与阈值会话解析（审计 G①）
        # 复用同一个 id。
        _cfg = (config or {}).get("configurable") or {}
        session_id = str(_cfg.get("thread_id") or _cfg.get("session_id") or "")
        if breaker_open(session_id, settings):
            return {}  # 自动压缩已跳闸：本 turn 不再尝试（手动 /compact 仍可）
        # 审计 G①（P3）：软限阈值按本会话模型窗口收紧（与 turn 外
        # maybe_compact_history 同口径）——惰性取 server_shared 注册表，
        # 取不到回退 None（全局默认模型，原行为）。
        session_reg = _SESSIONS.get(session_id) or None
        threshold = _effective_compact_threshold(settings, session_reg)
        headroom = int(settings.get("compact_mid_headroom_tokens", 32768))
        count, boost = _MID_STATE.get(session_id, (0, 1.0))
        soft = (threshold - headroom) * boost
        usage_projection = _midturn_tokens(messages)
        projected = (
            usage_projection if usage_projection is not None else estimate_messages_tokens(messages)
        )
        margin = max(0, int(settings.get("compact_mid_trigger_margin_tokens", 8192)))
        if projected <= soft + margin:
            return {}
        if count >= int(settings.get("compact_mid_max_per_turn", 2)):
            return {}  # 放行兜底：保留模型自然报错的可诊断性
        failures = _MID_FAILURES.get(session_id, 0)
        # Retries allowed after the first failure (not total attempts): a transient
        # gateway error must not eat the success budget, but the turn must also
        # not loop on a summarizer that keeps timing out.
        retries = max(0, int(settings.get("compact_mid_max_retries_per_turn", 1)))
        last_failed = _MID_LAST_FAILURE_PROJECTED.get(session_id)
        retry_growth = max(1, int(settings.get("compact_mid_retry_growth_tokens", 8192)))
        if failures > retries:
            return {}
        if last_failed is not None and projected < last_failed + retry_growth:
            return {}

        # 尾窗切分：当前 turn 尾部 K 条原样保留（工作记忆）；system 类
        # 消息（world 注入）一律保留；其余进摘要。
        # 审计 A（P0，孤儿 ToolMessage）：切点回退——尾窗起点恰落在
        # ToolMessage 上时，其配对的 AIMessage(tool_calls) 会进摘要段被
        # 删，尾窗留下孤儿 ToolMessage（provider 校验 tool 消息必须跟随
        # 发起它的 assistant 消息）→ 下一次模型调用 400（已实测复现：
        # t0 在尾窗首位、a0 在窗外）。逐格回退直到边界不再落在
        # ToolMessage（ToolMessage 与 owner 一起进摘要段）；退到 0 说明
        # 全段是一条工具链，无可压缩内容，直接放行。
        keep_tail = max(4, int(settings.get("compact_mid_tail_messages", 12)))
        non_system = [m for m in messages if getattr(m, "type", "") != "system"]
        cut = max(0, len(non_system) - keep_tail)
        while cut > 0 and isinstance(non_system[cut], ToolMessage):
            cut -= 1
        if cut == 0:
            return {}
        protected = [m for m in messages if getattr(m, "type", "") == "system"]
        tail = non_system[cut:]
        old = non_system[:cut]

        # Mid-turn compaction uses a short prompt and bounded map-reduce batches.
        max_chars = max(20_000, int(settings.get("compact_summary_batch_chars", 180_000)))
        batches = _summary_batches(old, max_chars)
        if not batches:
            return {}
        # 压缩效果按压前、压后的本地估算比较。回退路径已算过压前历史。
        est = projected if usage_projection is None else estimate_messages_tokens(messages)
        responses: list[Any] = []
        try:
            model = model_getter()
            binding = _SESSIONS.get(session_id) or {}
            provider = binding.get("model_provider") or ""
            model_name = binding.get("model_name") or ""
            agent_id = binding.get("agent_id") or None
            async with (
                compaction_activity(session_id, _cfg.get("turn_id"), estimated_summary_s=0),
                compaction_stats.measure(
                    len(old), input_chars=sum(len(batch) for batch in batches)
                ) as summarized,
            ):
                for batch in batches:
                    responses.append(
                        await _invoke_compact_summary(
                            model, _compact_summary_prompt(batch), settings
                        )
                    )
                if len(responses) > 1:
                    combined = "\n\n--- historical segment ---\n\n".join(
                        str(getattr(response, "content", "") or "") for response in responses
                    )
                    reduced = await _invoke_compact_summary(
                        model,
                        _compact_summary_prompt(
                            "Combine these segment summaries into one concise continuation summary.\n\n"
                            + combined
                        ),
                        settings,
                    )
                    # Keep the map responses so every billed request is recorded.
                    responses.append(reduced)
                summary = str(getattr(responses[-1], "content", "") or "").strip()
                if summary:
                    summarized()
                    # 基线必须在退出 compaction_activity 之前落盘（done 事件
                    # 一发前端立刻重拉圆环），见 _record_mid_turn_baseline。
                    _record_mid_turn_baseline(protected, tail, summary, session_id, _cfg)
        except Exception as e:  # noqa: BLE001 — summary failure never breaks the turn
            _MID_FAILURES[session_id] = _MID_FAILURES.get(session_id, 0) + 1
            _MID_LAST_FAILURE_PROJECTED[session_id] = projected
            _mclog.warning(
                "mid_compact_summary_failed session=%s type=%s err=%s projected=%d soft=%d batches=%d",
                session_id or "?",
                type(e).__name__,
                str(e)[:300],
                projected,
                int(soft),
                len(batches),
                exc_info=True,
            )
            opened = note_compaction(session_id, "failed", settings, f"{type(e).__name__}: {e}")
            if opened:
                _announce_breaker(_cfg.get("project_slug"), session_id, opened)
            return {}
        if not summary:
            _MID_FAILURES[session_id] = _MID_FAILURES.get(session_id, 0) + 1
            _MID_LAST_FAILURE_PROJECTED[session_id] = projected
            note_compaction(session_id, "empty", settings)
            return {}

        _MID_FAILURES.pop(session_id, None)
        _MID_LAST_FAILURE_PROJECTED.pop(session_id, None)
        _MID_STATE[session_id] = (count + 1, boost * 1.25)
        _mclog.info(
            "mid_turn_compact session=%s est=%d projected=%d soft=%d dropped=%d kept_tail=%d batches=%d",
            session_id or "?",
            est,
            projected,
            int(soft),
            len(old),
            len(tail),
            len(batches),
        )
        try:
            from . import usage_store
            from .usage import extract_usage

            for response in responses:
                u = extract_usage(response)
                if u:
                    usage_store.record(
                        input_tokens=u["input_tokens"],
                        output_tokens=u["output_tokens"],
                        cache_read_tokens=u["cache_read_tokens"],
                        cache_creation_tokens=u["cache_creation_tokens"],
                        provider=provider,
                        model=model_name,
                        source="compaction",
                        session_id=session_id or None,
                        project_slug=str(_cfg.get("project_slug") or "default"),
                        agent_id=agent_id,
                    )
        except Exception:  # noqa: BLE001
            _mclog.debug("mid_compact_usage_record_failed", exc_info=True)

        drop = [RemoveMessage(id=m.id) for m in old if getattr(m, "id", None) is not None]
        summary_msg = HumanMessage(
            content=("[compact] 前段对话已压缩摘要（turn 中自动压缩）：\n" + summary)
        )
        # 熔断口径：压完几乎没降 = 无效（与 turn 外压缩同一计数）。
        after = estimate_messages_tokens(protected + tail + [summary_msg])
        opened = note_compaction(
            session_id,
            "ok" if after < est * 0.95 else "ineffective",
            settings,
            f"est_before={est} est_after={after}",
        )
        if opened:
            _announce_breaker(_cfg.get("project_slug"), session_id, opened)
        return {"messages": drop + [summary_msg]}

    return compact_check
