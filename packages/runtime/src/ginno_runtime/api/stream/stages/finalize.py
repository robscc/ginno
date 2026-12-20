"""finalize 阶段 — 段末收尾、parked 退出、final 消息落盘、异常路径（批次 5-2）。

复制自 legacy ``engine._stream_graph`` 的对应段（原行号见各函数 docstring）。

``handle_turn_error`` 返回 ``True`` 表示 steer-continue / auto-retry 分支
已递归接管本轮（legacy 在 except 块内 ``return``——编排器据此 return，
其后 finally 照常执行，与 legacy 的 Python 语义一致）。

finally 清理的栈化（批次 5-3）：legacy 的 finally 块拆成 6 个
``AsyncExitStack`` 条目（E1-E6，见 run.py 入口）。压栈序 = 资源获取序，
弹出序（LIFO）= legacy finally 的逐行清理序——登记与获取钉在同一行
邻域，新增资源不再依赖「记得去 finally 补配对」的纪律（三次泄漏事故
的结构病根治点）。本模块只保留各条目的**释放函数**：

============  ==========================  ===========================
条目          释放内容                    legacy engine.py 行号
============  ==========================  ===========================
E6 _close_coalescer            coal.close    1746-1749
E5 _cancel_keepalive           _ka.cancel    1658-1661
E4 _cancel_stop_waiter         waiter.cancel 1662-1663
E3 _release_stop_entry         TURN_STOP.pop 1666-1668
E2 _release_turn_registration  条件收尾组    1669-1760
E1 ask_budget token reset（编排器内联登记，run.py）            121-126
============  ==========================  ===========================
"""

from __future__ import annotations

import asyncio

from .. import engine as eng
from .... import model_timing
from ..outcome import TurnOutcome
from .ctx import StreamTurnCtx


async def post_stream_flush(ctx: StreamTurnCtx) -> None:
    """legacy engine.py:1153-1181 — attach 尾片 flush、TODO 关联、changed 帧。"""
    # Release whatever the attach-tag filter held back: a completed tag
    # becomes its chip, and an unterminated "<attach_ref ..." fragment is
    # plain prose that must still reach the bubble.
    _tail, _tail_refs = ctx._attach_filter.flush()
    from .streamio import _emit_attach_tags

    await _emit_attach_tags(ctx, _tail_refs)
    if _tail:
        ctx.turn_text.append(_tail)
        ctx.seg_text.append(_tail)
        await ctx.safe_send(ctx.emit("token.delta", {"content": _tail}))
    # Auto-associate this session with every TODO the turn created or
    # touched — the TODO panel surfaces these sessions as jump targets.
    # Gated on an actual todo_* tool call so unrelated edits don't count.
    if ctx.session_id and any(
        (nm or "").startswith("todo_") for nm, _args in ctx.tool_args_by_id.values()
    ):
        # 变量名用 todo（不用 t）：同函数上游的步数预警分支用 t() 作
        # i18n 翻译函数，遮蔽会在触发预警时 UnboundLocalError（issue #5）。
        for todo in eng.todo_store.touched_since(ctx._pre_turn_todos):
            if todo.get("id") and ctx.session_id not in (todo.get("session_ids") or []):
                eng.todo_store.link_session(todo["id"], ctx.session_id)
    # refresh the right-panel TODO list after every turn (the agent may
    # have mutated it via the todo_* tools); the checkbox path is optimistic
    # and doesn't need this.
    await ctx.safe_send(ctx.emit("todos.changed", {}))
    await ctx.safe_send(ctx.emit("workflows.changed", {}))
    await ctx.safe_send(ctx.emit("artifacts.changed", {}))
    # skills too: a turn may have installed/uninstalled skills (the
    # install_skills tool — or even bash), and the slash menu / next
    # turn's skills index must reflect it without a manual refresh.
    await ctx.safe_send(ctx.emit("skills.changed", {}))


def _capture_input(ctx: StreamTurnCtx) -> tuple[str | None, str | None]:
    """Match the user row explicitly, never an injected context or an assistant delta."""
    from langchain_core.messages import HumanMessage
    from ....memory.capture import _plain_user_text

    messages = (ctx.input_state or {}).get("messages") or []
    for message in messages:
        if ctx.ui_turn_id and isinstance(message, HumanMessage) and message.id == ctx.ui_turn_id:
            text = _plain_user_text(message.content)
            if text and text.strip():
                return ctx.ui_turn_id, text
    return None, None


async def finalize_completed(ctx: StreamTurnCtx) -> None:
    """legacy engine.py:1182-1433 — 正常完成分支(not saw_interrupt)。"""
    # Prose stranded behind muted narration (see _ZAI_MUTED) is only
    # for the memory pool — the live bubble already showed everything
    # before the first dump.
    for _frags in ctx._ZAI_MUTED.values():
        _prose = eng.server_tools.split_narration("".join(_frags))[0]
        if _prose.strip():
            ctx.turn_text.append(_prose)
    _final_text = "".join(ctx.turn_text)
    # Citation framework: parse/validate the trailing block against the
    # turn's registered sources, record the usage ledger. Runs before
    # memory capture so the block can be stripped from the pool text.
    _sources: list[dict] = []
    try:
        _sources = await eng._process_turn_citations(
            ctx.session_id, ctx.turn_id, _final_text
        )
    except Exception:
        eng._log.exception(
            "citations_failed session=%s turn=%s", ctx.session_id, ctx.turn_id
        )
    # Capture sanitized assistant text for memory summarization (P2).
    # Also reused as the desktop notification body below (the web shell
    # shows a turn-done notification when the user looked away).
    # Gate 1: `capture` config (revived) + verified-citation quality
    # signal travels with the entry for evidence-weighted distilling.
    from ....knowledge.citations import strip_citation_block

    _clean_text = strip_citation_block(_final_text)
    if ctx.turn_text:
        from ....knowledge.config import load_knowledge_config

        _mem_cfg = load_knowledge_config()
        if _mem_cfg.capture and ctx.memory_mode == "native":
            # 采集去向由 MemoryScope 决定：个人 → 绑定智能体私有池；团队 →
            # 候选文件；off / 策略关闭 / 身份不明 → 零写入。旧「无身份落全局池
            # + 全局自动提炼」路径已收回：证据不足不采集、不写入。
            from ....memory.capture import capture_turn, maybe_auto_distill_private
            from ....memory.scope import resolve_scope

            _cited = any(source.get("status") == "verified" for source in _sources)
            _scope = resolve_scope(ctx.session_id, actor_agent_id=ctx.agent_id, memory_mode=ctx.memory_mode)
            # 来源证据（记忆 P1 §9.5）：带上这条回复所答的用户行 id 与原文——采集时就定下可信配对，
            # 自动提炼不再靠时间窗 / 文本相似度猜；没有它们（非回合入口）就不配对。
            _user_row_id, _user_text = _capture_input(ctx)
            if _scope.passive_capture and capture_turn(
                _scope, ctx.session_id, _clean_text, cited=_cited, turn_id=ctx.turn_id,
                user_message_id=_user_row_id, user_text=_user_text,
            ):
                # 全自动（capture=auto-save × write_target=agent × 个人会话 × 全局自动提炼开着）：这一回合交给
                # 后台回合循环，短延迟合批后经 p1_core.automate_turns 提炼并直接落本人私有记忆（可撤销）。
                # 自动写入只有这一条路——池阈值路径在全自动下不再自动应用草稿，也不阻塞本回合。
                # 其余策略：私有池到阈值 → 只生成本人的待审草稿（write_target=review 永不自动应用）；
                # 团队候选不自动提炼。
                try:
                    if _scope.auto_save and _user_row_id and _mem_cfg.auto_summarize:
                        from ....memory.capture import queue_auto_turn

                        queue_auto_turn(_scope, ctx.session_id, _user_row_id)
                    elif _mem_cfg.auto_summarize and await asyncio.to_thread(maybe_auto_distill_private, _scope, _mem_cfg):
                        from ....server_shared import _push_global_event

                        await _push_global_event("memory.changed", {"draft": True})
                except Exception:  # noqa: BLE001 — hygiene must never break a turn
                    eng._log.exception("private_auto_distill_failed session=%s", ctx.session_id)
    # Capture and template analysis may scan the observations on disk.
    # Offload those operations, then run the LLM observer on the turn loop.
    from ....instincts import capture_correction_signal, maybe_analyze, maybe_run_observer

    _turn_fields = (ctx.config or {}).get("configurable") or {}
    _utext = str(_turn_fields.get("user_text") or "")
    _project_slug = str(_turn_fields.get("project_slug") or "")
    _session_id = ctx.session_id
    # P12：本能采样/分析/归因都绑定到固定 session.agent_id（ctx.agent_id 由
    # 服务端从执行上下文派生）。身份不明（空）→ 采样、分析、归因全部跳过。
    _instinct_agent = ctx.agent_id or ""
    _instinct_turn = str(_turn_fields.get("turn_id") or ctx.turn_id or "")

    def _capture_instincts() -> None:
        _corr = capture_correction_signal(
            _utext, _instinct_agent, _session_id, turn_id=_instinct_turn,
        )
        try:
            from ....instincts.capture import note_injection_feedback

            note_injection_feedback(
                _utext, _instinct_agent, session_id=_session_id, turn_id=_instinct_turn,
                had_correction=bool(_corr),
            )
        except Exception:
            pass
        maybe_analyze(_instinct_agent, _project_slug, _session_id)

    maybe_run_observer(_instinct_agent, _session_id, prepare=_capture_instincts)
    # LLM subject title (title_gen): armed by _touch_session_title on
    # the first invoke, fired by the first turn that completes without
    # an interrupt. Background + best-effort — failure keeps the
    # truncated placeholder and retries on the next completed turn.
    if _clean_text.strip():
        from ....title_gen import spawn_title_gen

        _found = eng._find_meta(ctx.session_id)
        if _found and _found[0].get("title_llm_pending"):
            eng._session_meta_patch(
                ctx.slug, ctx.session_id, {"title_assistant": _clean_text[:2000]}
            )
            spawn_title_gen(ctx.session_id, ctx.turn_id)
    eng._log.info(
        "turn_done session=%s turn=%s status=completed text_len=%d",
        ctx.session_id, ctx.turn_id, len("".join(ctx.turn_text)),
    )
    # Session unread inbox (session_unread.py): completed turns make
    # the session unread unless the user is watching — the frontend
    # clears it via POST /api/sessions/{id}/seen. Only this explicit
    # terminal branch (not the finally leg: retry/interrupt parking
    # traverse it too) and not paused_at_interrupt / TurnStopped.
    eng.note_turn_finished(ctx.slug, ctx.session_id)
    # Goal lifecycle finish (2026-11-16): a COMPLETE goal archives
    # itself at the turn's explicit terminal branch — the achievement
    # chip stays visible through the completing turn, then the record
    # moves to goals-history.jsonl and the chip clears. Retry/interrupt
    # parking never reach this branch, so an unfinished goal is never
    # archived by a transient turn failure.
    try:
        from ...sessions import _GOAL_DRIVERS, _archive_complete_goal
        from ....goals import store as _goal_store

        _g = _goal_store.get_goal(ctx.slug, ctx.session_id)
        if (
            _g
            and _g.get("status") == _goal_store.STATUS_COMPLETE
            and ctx.session_id not in _GOAL_DRIVERS
        ):
            # User-turn path: no driver owns this session → archive
            # here. Goal-turn path: turn_done fires BEFORE the driver's
            # account_turn, so the driver archives after accounting
            # (the terminating turn's usage must land in history).
            await _archive_complete_goal(ctx.slug, ctx.session_id)
    except Exception:  # noqa: BLE001 — 钩子绝不带崩 turn
        eng._log.exception("goal_archive_hook_failed session=%s", ctx.session_id)
    # AgentTeam 成员 turn 终态钩子（backlog P0-7/P1-2/P1-3）：回帖 +
    # 状态回流 + 放行排队的**唯一触发源**。非团队成员会话内部 no-op。
    try:
        from ....teams.lifecycle import spawn_settled as _team_settled

        _team_settled(ctx.session_id, ctx.turn_id)
    except Exception:  # noqa: BLE001 — 钩子绝不带崩 turn
        eng._log.exception(
            "team_settle_hook_spawn_failed session=%s", ctx.session_id
        )
    # Empty text (tool-only turn) → the UI falls back to a generic body.
    # Mods turn.complete (claude-code-mods-design.md §5.3/§15.7):
    # detached dispatch BEFORE message.end; observe-only in P0.
    try:
        from ....mods.events import spawn_turn_complete

        spawn_turn_complete(
            ctx.session_id,
            ctx.ui_turn_id,
            answer=_clean_text,
            duration_ms=int((eng.time.monotonic() - ctx._mods_t0) * 1000),
            is_aborted=False,
            reason="answer",
        )
    except Exception:
        eng._log.exception(
            "mods_turn_complete_failed session=%s", ctx.session_id
        )
    # 渠道会话的无 tap 收口补推（2026-10-30 keep_edc84fe53d 事故）：
    # 调度器开的头 turn（子代理回传 / worker digest·result / 任务
    # 完成注入）没有 ChannelTap 挂流，回复只落会话，IM 侧订阅的消息
    # 永远收不到。channel 类型会话且流上无 tap 时经适配器主动推送
    # （有 tap 的正常渠道轮由 tap 翻译，函数内部自行去重）。
    # spawn_bg：企微/钉钉 HTTP 不能挡 message.end 帧。
    if _clean_text.strip():
        from ....channels.base import relay_channel_reply

        eng.spawn_bg(relay_channel_reply(ctx.session_id, _clean_text))
    # turn-meta（turn 右下角耗时+token 显示）：
    # ① message.end payload 带权威值（前端 live 值定格）；
    # ② 落 session 的 turns.jsonl（history 投影按最后 AI 消息 id 对齐，
    #    reload 后仍在）。best-effort——meta 永不阻断 turn 收尾。
    try:
        _tm = {
            "turn_id": ctx.turn_id,
            "message_id": ctx._last_ai_id,
            "elapsed_s": round(eng.time.monotonic() - ctx._mods_t0, 1),
            "input_tokens": ctx._turn_usage["input_tokens"],
            "output_tokens": ctx._turn_usage["output_tokens"],
            # 明细（2026-12-12）：input_tokens 是各次调用完整提示词的累计
            # （上下文 × 调用次数），不是上下文大小——明细另记
            # context_tokens。老记录缺少这些键，前端按「只有累计值」显示。
            "context_tokens": ctx._turn_usage.get("last_input_tokens", 0),
            "calls": int(ctx._turn_usage.get("calls", 0)),
            "cache_read_tokens": ctx._turn_usage["cache_read_tokens"],
            "reasoning_tokens": ctx._turn_usage["reasoning_tokens"],
            "ts": int(eng.time.time()),
        }
        if ctx._turn_usage.get("cache_creation_tokens"):
            _tm["cache_creation_tokens"] = ctx._turn_usage["cache_creation_tokens"]
        if _sources:
            _tm["sources"] = _sources
        _tf = eng.paths.session_files_dir(ctx.slug, ctx.session_id) / "turns.jsonl"
        _tf.parent.mkdir(parents=True, exist_ok=True)
        with _tf.open("a", encoding="utf-8") as _f:
            _f.write(eng.json.dumps(_tm, ensure_ascii=False) + "\n")
    except Exception:
        eng._log.debug(
            "turn_meta_write_failed session=%s", ctx.session_id, exc_info=True
        )
    await ctx._coal.flush()
    request = ctx.reasoning_summary.current
    if request is not None and request.receiving:
        request.take_delta(receiving=False)
    summaries = ctx.reasoning_summary.snapshots()
    await ctx.safe_send(
        ctx.emit(
            "message.end",
            {
                "text": _clean_text.strip()[:200],
                "meta": _tm,
                **({"reasoning_summaries": summaries} if summaries else {}),
                # turn 发起者标记（interactive/schedule/subagent）：
                # 前端据此跳过非交互 turn 的 OS 通知（完成通知由
                # schedule-run/workflow-run 通道统一发，防双弹）。
                "origin": (ctx.config.get("configurable") or {}).get(
                    "ginno_turn_origin", "interactive"
                ),
            },
        )
    )
    # ── linked 完成推送（2026-11-06 用户实录：c79b49cd 手动挂载
    # 16aef0a3，后者 turn 完成后前者毫无感知——「订阅」的核心价值
    # 缺失）。向所有 incoming 订阅方（watch/assign/手动挂载）广播
    # linked.done；schedule/subagent origin 已有专属通知通道，跳过
    # 防双弹。订阅方前端弹 OS 通知（📡 前缀）+ 点击直达本会话。
    _origin = (ctx.config.get("configurable") or {}).get(
        "ginno_turn_origin", "interactive"
    )
    if _origin in ("interactive", "deliver"):
        try:
            from ....session_links import linked_report

            _inc = (linked_report(ctx.session_id) or {}).get("incoming") or []
            if _inc:
                _t = _clean_text.strip()[:160]
                # worker 语义修正（2026-11-10）：turn 完成 ≠ 任务完成
                # ——worker 会话处理完一段进入 waiting/继续 working 时，
                # 订阅方不该收到「已完成」。投影 live_status 给前端
                # 选文案；投影失败不带键（前端按普通完成显示）。
                _wst: str | None = None
                try:
                    from ....worker_bus.registry import project_status

                    _fm = eng._find_meta(ctx.session_id)
                    if _fm:
                        _wst = project_status(ctx.session_id, _fm[0])
                except Exception:
                    _wst = None
                payload = {
                    "session_id": ctx.session_id,
                    "text": _t,
                    "origin": _origin,
                    "worker_status": _wst,
                }
                eng.spawn_bg(_push_linked_done(_inc, payload, ctx.turn_id))
        except Exception:
            pass  # 推送失败不影响本会话收口


def _linked_done_targets(incoming: list[dict]) -> list[dict]:
    """收尾提醒的接收方 = 没有订阅登记的 incoming(派活方等)。有登记的
    订阅方走 on_turn_settled_hook 的 worker.progress / 终态回传——此前
    同一回合结束会同时弹回复提醒 + 进度提示 + 注入消息(2026-12-04 去重)。"""
    return [w for w in incoming
            if isinstance(w, dict) and w.get("id") and not w.get("subscriptions")]


async def _push_linked_done(incoming: list[dict], payload: dict, turn_id: str) -> None:
    # Keep subscriber WebSocket timeouts off the turn's exit path.
    for watcher in _linked_done_targets(incoming):
        try:
            await eng._push_session_event(str(watcher["id"]), "linked.done", payload, turn_id)
        except Exception:
            eng._log.debug("linked_done_send_failed session=%s", watcher["id"], exc_info=True)


# --------------------------------------------------------------------------- #
# 栈条目释放函数（E2-E6）—— 登记点见 run.py/_setup_identity/_setup_io。
# 顺序契约：弹出序（LIFO）= legacy finally 逐行清理序；AsyncExitStack 保证
# 任一条目抛异常不阻断其余条目——比 legacy finally 的段间依赖更健壮。
# --------------------------------------------------------------------------- #


async def _close_coalescer(ctx: StreamTurnCtx) -> None:
    """【栈条目 E6】legacy engine.py:1746-1749 — 合帧器收尾（finally 首位）。

    flush 残留 + 取消定时器（幂等；异常路径也清）。最后压栈 → 最先弹出，
    与 legacy finally 的第一句对位。
    """
    try:
        await ctx._coal.close()
    except Exception:  # noqa: BLE001
        pass


def _cancel_keepalive(ctx: StreamTurnCtx) -> None:
    """【栈条目 E5】legacy engine.py:1658-1661 — keepalive 任务取消。"""
    try:
        ctx._ka.cancel()
    except Exception:  # noqa: BLE001
        pass


def _cancel_stop_waiter(ctx: StreamTurnCtx) -> None:
    """【栈条目 E4】legacy engine.py:1662-1663 — stop 等待任务取消。"""
    if ctx.stop_waiter is not None and not ctx.stop_waiter.done():
        ctx.stop_waiter.cancel()


def _release_stop_entry(ctx: StreamTurnCtx) -> None:
    """【栈条目 E3】legacy engine.py:1666-1668 — _TURN_STOP 弹出。

    A parked-at-interrupt turn no longer needs the stop event either —
    the WS `stop` handler heals parked turns directly (no live stream).
    【注册表写入点②】_TURN_STOP pop(legacy finally 第一处注册表操作)。
    """
    eng._TURN_STOP.pop(ctx.session_id, None)


async def _release_turn_registration(ctx: StreamTurnCtx) -> None:
    """【栈条目 E2】legacy engine.py:1669-1760 — 条件收尾组（整段保序平移）。

    Ended or errored (not paused at an interrupt): unregister so a client
    `turn_state` query reports "not running". A turn parked at a
    permission/version-propose/ask_user interrupt stays registered — its
    resume hasn't happened yet.
    【注册表写入点④】_RUNNING_TURNS/_RUNNING_TURNS_AT pop + _PENDING_* 清。

    栈化注意：major-B 的 `_user_stopped` 在 legacy 是 TURN_STOP.pop **之前**
    捕获；栈弹出序 E3 → E2，本函数执行时 dict 条目已移除——但 ctx.stop_evt
    仍持同一 Event 对象，is_set() 读值不变（pop 只动 dict 不动事件），语义
    等价。
    """
    from .... import server_shared as shared

    # major-B: a set event here means the USER stopped this turn (the
    # TurnStopped unwind, or a stop landing during retry backoff). The
    # reconcile below must not spawn result-redelivery wakes ahead of the
    # stopped finalize on such a turn.
    _user_stopped = ctx.stop_evt.is_set()
    # Latency side channel (observation only, not a registry write): a turn
    # segment ends here whether it completed or parked, and the next segment
    # must not bill the time in between as inter-step overhead.
    model_timing.clear(ctx.session_id)
    if not ctx.saw_interrupt:
        eng._RUNNING_TURNS.pop(ctx.session_id, None)
        eng._RUNNING_TURNS_AT.pop(ctx.session_id, None)
        shared._LIVE_TURN_CTX.pop(ctx.session_id, None)
        eng._EXEC_TURN_TASKS.pop((ctx.session_id, ctx.ui_turn_id), None)
        # AgentTeam：error / 用户 stop 收尾也走这里（显式 completed 分支
        # 之外的那条腿）。同样触发终态钩子——否则成员出错时主会话永远
        # 等不到回帖。与 completed 分支的重复触发由 turn_id 去重兜住。
        try:
            from ....teams.lifecycle import spawn_settled as _team_settled

            _team_settled(ctx.session_id, ctx.turn_id)
        except Exception:  # noqa: BLE001
            eng._log.exception(
                "team_settle_hook_spawn_failed session=%s", ctx.session_id
            )
        # CancelledError 可以早于 lifespan 的 shutdown 标记。只有已知终态
        # （包括显式 Stop）能清掉本次执行的遗言。
        try:
            from ....lastwords import note_turn_end

            outcome = TurnOutcome.STOPPED if _user_stopped else ctx.outcome
            note_turn_end(ctx.session_id, ctx.turn_id, outcome=outcome, interrupted=outcome is None)
        except Exception:  # noqa: BLE001
            pass
        # 图片 turn 基线退役（image-emit-universal）：终态清除——下一 turn
        # 重新快照。parked turn 走 else 分支保留，resume 段的 agent lift
        # 还要 diff 停车前工具产出的图。
        shared._TURN_IMAGE_BASELINE.pop(ctx.session_id, None)
        eng._PENDING_RESUME.discard(ctx.session_id)
        eng._PENDING_KIND.pop(ctx.session_id, None)
        # Steering entries live exactly one turn segment (steering-design
        # §3.2, §6). Clearing on the SAME gate as the unregistering above is
        # load-bearing: the client sends `steer` and the resume
        # back-to-back, and that steer can land while this segment is still
        # draining its generator — i.e. before this line runs. A parked exit
        # must therefore KEEP the stash for the resumed segment to absorb
        # (e2e test_steer_at_a_permission_card_redirects_the_turn catches the
        # version that cleared here unconditionally). Dropping an unabsorbed
        # entry is safe because the client re-sends it (design §3.3).
        #
        # EXCEPT the scheduler's own injections (steer entries tagged
        # ``ginno_subagent_result``): nothing ever re-sends those, so one
        # landing after this turn's LAST agent superstep drain would be
        # lost. Hand them back to the scheduler for a wake-turn redelivery
        # first (major-1 reconciliation; the settle hook re-checks for
        # entries a raced wake restashed).
        # EXCEPT on a user-stopped turn (major-B): a redelivery wake spawned
        # by the plain reconcile wins the just-freed turn lock AHEAD of this
        # job's settle hook — it opens a GHOST turn (fresh stop event,
        # _RUNNING_TURNS re-set), the settle hook then bounces off the
        # _RUNNING_TURNS guard, the stopped finalize never runs, and the
        # ghost turn's settle marks the stopped session done and injects it
        # upward. Finalize the stopped subagent FIRST; the reconcile below
        # then redelivers only what can still absorb it (a now-terminal
        # parent refuses its wakes; a main conversation keeps the major-1
        # redelivery untouched).
        if _user_stopped:
            try:
                from ....subagent_scheduler import on_turn_stopped

                await on_turn_stopped(ctx.session_id)
            except Exception:
                eng._log.exception(
                    "subagent_stop_finalize_failed session=%s", ctx.session_id
                )
        try:
            from ....subagent_scheduler import reconcile_stash_injections

            reconcile_stash_injections(ctx.session_id)
        except Exception:
            eng._log.exception(
                "subagent_reconcile_failed session=%s", ctx.session_id
            )
        # 渠道来源的未吸收 steer 不清场（steer_keep_channel）：turn 已
        # 收尾、注入无下家，run_channel_turn 尾部排水后由 adapter 补投
        # 为后续 turn——「已追加」的回执不能是空头支票。
        shared.steer_keep_channel(ctx.session_id)
        # The uncommitted-drain record is either retired by the commit or
        # committed by the heal (both ran above) — never left behind.
        shared.steer_clear_inflight(ctx.session_id)
        shared.notify_turn_settled(ctx.session_id)
    else:
        # Parked: the interrupt fires after the agent commit, so a pending
        # drain should not exist — but if one ever did, the resumed segment
        # re-runs the node that drains, so hand it back rather than dropping
        # the user's message on the floor.
        shared.steer_restash_inflight(ctx.session_id)
        # AgentTeam：turn 停在 interrupt → 让 blocked 实时冒泡到成员面板 /
        # 团队行 / Dock（backlog P1-2）。**不回帖**——此刻产出是半截话，
        # 回它等于骗主会话（P0-7 前半）。一处覆盖三种 interrupt。
        try:
            from ....teams.lifecycle import spawn_parked as _team_parked

            _team_parked(ctx.session_id)
        except Exception:  # noqa: BLE001
            eng._log.exception(
                "team_park_hook_spawn_failed session=%s", ctx.session_id
            )
    if ctx.ws_closed:
        eng._log.info(
            "turn_client_gone session=%s turn=%s (no live client socket at the "
            "last send; turn completed server-side)",
            ctx.session_id,
            ctx.turn_id,
        )
