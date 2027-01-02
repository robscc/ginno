"""messages_ui 回放分泡边界回归：turn 触发器不焊进旧气泡。

背景（用户反馈 2026-11-18，会话 1a0c1d77 实锤）：`[task finished]` 回执
（ginno_task_event）与空闲时唤醒父会话的子代理结果都是**新 turn 的
触发器**，但回放分组把它们 append 进当前 assistant 累积器且不 flush——
新 turn 的内容全部焊进上一 turn 的气泡（实例：111 块巨无霸，两个已完成
turn 的产出合体，第二 turn 连用户气泡都没有）。live 视图本就是新气泡起
步，回放必须同构：触发器先 flush，再挂 pending_bands 到新气泡头部。
"""

from langchain_core.messages import AIMessage, HumanMessage

from ginno_runtime.api.messages_ui import _messages_to_ui


def _bubbles(ui):
    return [m for m in ui if m.get("role") == "assistant"]


def test_task_event_receipt_starts_new_bubble():
    """[task finished] 回执后的 ai 内容必须是**新气泡**，回执挂其头部。"""
    h1 = HumanMessage(content="派活：修 X", id="u1")
    a1 = AIMessage(content="第一轮完成 ✅", id="a1")
    te = HumanMessage(
        content='[task finished] "watch" (t_1) exit 0',
        id="te1",
        additional_kwargs={"ginno_task_event": {
            "task": "t_1", "kind": "exit", "title": "watch", "exit": 0, "dur": "1m",
        }},
    )
    a2 = AIMessage(content="收尾汇报 ✅", id="a2")
    ui = _messages_to_ui([h1, a1, te, a2], None)

    bubbles = _bubbles(ui)
    assert len(bubbles) == 2, f"应拆成 2 个 assistant 气泡，实际 {len(bubbles)}"
    texts1 = [b.get("text") for b in bubbles[0]["blocks"] if b.get("kind") == "text"]
    texts2 = [b.get("text") for b in bubbles[1]["blocks"] if b.get("kind") == "text"]
    assert any("第一轮" in t for t in texts1)
    assert any("收尾汇报" in t for t in texts2)
    # 回执块挂在新气泡头部（与 live 视图一致），旧气泡不含回执。
    assert bubbles[1]["blocks"][0].get("kind") == "task_event"
    assert all(b.get("kind") != "task_event" for b in bubbles[0]["blocks"])


def test_idle_task_keeps_live_turn_between_user_turns_after_compaction():
    from ginno_runtime.api.sessions.history import address_rows
    from ginno_runtime.compaction import _copy_with_new_id

    receipt = HumanMessage(id="wake", content="done", additional_kwargs={
        "ginno_task_events": [{"task": "t1", "kind": "finished"}, {"task": "t2", "kind": "finished"}],
    })
    for _ in range(3):
        rows = _messages_to_ui([
            HumanMessage(id="first", content="start"), AIMessage(content="before"),
            receipt, AIMessage(content="report"),
            HumanMessage(id="next", content="next"), AIMessage(content="after"),
        ], None)
        address_rows(rows)
        assert [b["turnId"] for b in _bubbles(rows)] == ["first", "wake", "next"]
        receipt = _copy_with_new_id(receipt)


def test_autonomous_goal_has_own_turn_id_and_page_boundary():
    from ginno_runtime.api.messages_ui import starts_ui_turn
    from ginno_runtime.goals.templates import render_continuation, render_objective_updated

    goal = {"objective": "Review the report"}
    update = HumanMessage(id="edit", content=render_objective_updated(goal))
    trigger = HumanMessage(id="keep_1", content=render_continuation(goal),
                           response_metadata={"ginno_original_turn_id": "goal-turn"})
    starts = set()
    ui = _messages_to_ui([
        HumanMessage(id="earlier", content="hello"), AIMessage(id="a0", content="same"),
        update, trigger, AIMessage(id="a1", content="same"),
        HumanMessage(id="later", content="more"), AIMessage(id="a2", content="same"),
    ], None, turn_starts=starts)
    assert [row.get("turnId") for row in _bubbles(ui)] == [None, "goal-turn", None]
    assert starts_ui_turn(trigger) and not starts_ui_turn(update)
    assert starts == {0, 3, 5}


def test_mid_turn_task_receipt_preserves_order_and_index_boundary():
    from ginno_runtime.api.messages_ui import starts_ui_turn
    from ginno_runtime.server_shared import steer_messages

    receipt, = steer_messages([{
        "steer_id": "task-ready", "turn_id": "u1", "text": "ready",
        "extra_kwargs": {"ginno_task_event": {"task": "t_1", "kind": "healthy"}},
    }])
    messages = [HumanMessage(content="start", id="u1"), AIMessage(content="before", id="a1"), receipt]
    for tail in ([], [AIMessage(content="after", id="a2")]):
        starts = set()
        ui = _messages_to_ui(messages + tail, None, turn_starts=starts)
        assert [row["id"] for row in ui] == ["u1", "a1"]
        assert starts == {0}
        assert [b["kind"] for b in ui[1]["blocks"]] == ["text", "task_event"] + ["text"] * len(tail)
    assert not starts_ui_turn(receipt)


def test_repeated_compaction_keeps_background_card_and_task_receipts():
    from langchain_core.messages import ToolMessage

    from ginno_runtime.compaction import _copy_with_new_id
    from ginno_runtime.server_shared import steer_messages

    messages = [
        HumanMessage(id="u", content="run"),
        AIMessage(id="a", content="", tool_calls=[{"name": "bash", "args": {}, "id": "call"}]),
        ToolMessage(id="result", tool_call_id="call", name="bash", content="running",
                    additional_kwargs={"ginno_background_task": "t1", "unrelated": True}),
        *steer_messages([{
            "steer_id": f"task-{kind}", "turn_id": "u", "text": kind,
            "extra_kwargs": {"ginno_task_event": {"task": "t1", "kind": kind}},
        } for kind in ("healthy", "finished")]),
        AIMessage(id="done", content="completed"),
    ]
    for _ in range(5):
        messages = [_copy_with_new_id(m) for m in messages]
        assert "unrelated" not in messages[2].additional_kwargs
        user, reply = _messages_to_ui(messages, None)
        assert user["turnId"] == "u"
        tool, ready, finished, text = reply["blocks"]
        assert tool["backgroundTaskId"] == ready["taskId"] == finished["taskId"] == "t1"
        assert (ready["ev"], finished["ev"], text["text"]) == ("healthy", "finished", "completed")


def test_subagent_result_starts_new_bubble():
    """子代理结果回传后的 ai 内容必须是新气泡（同 task_event 契约）。"""
    h1 = HumanMessage(content="开工", id="u1")
    a1 = AIMessage(content="已派出子代理", id="a1")
    sr = HumanMessage(
        content="<ginno_subagent_result session='s1'>报告全文</ginno_subagent_result>",
        id="sr1",
        additional_kwargs={"ginno_subagent_result": {"session": "s1"}},
    )
    a2 = AIMessage(content="汇总子代理产出 ✅", id="a2")
    ui = _messages_to_ui([h1, a1, sr, a2], None)

    bubbles = _bubbles(ui)
    assert len(bubbles) == 2
    texts2 = [b.get("text") for b in bubbles[1]["blocks"] if b.get("kind") == "text"]
    assert any("汇总" in t for t in texts2)


def test_mid_turn_reports_keep_injection_order_in_one_bubble():
    from ginno_runtime.server_shared import steer_messages

    reports = steer_messages([{
        "steer_id": "subagent-child-1", "turn_id": "u1",
        "text": ('<ginno_subagent_result session="child">ok</ginno_subagent_result>'
                 '<ginno_plan_update plan="pl1">updated</ginno_plan_update>'),
        "extra_kwargs": {"ginno_subagent_result": "child"},
    }])
    bubbles = _bubbles(_messages_to_ui([
        HumanMessage(content="start", id="u1"), AIMessage(content="before", id="a1"),
        *reports, AIMessage(content="after", id="a2"),
    ], None))
    assert len(bubbles) == 1
    assert [block["kind"] for block in bubbles[0]["blocks"]] == [
        "text", "subagent_result", "plan_update", "text",
    ]


def test_steer_band_still_merges_into_same_bubble():
    """回归护栏：真正的 mid-turn steer 仍并入当前气泡（§3.5 契约不变）。"""
    h1 = HumanMessage(content="开始", id="u1")
    a1 = AIMessage(content="步骤一", id="a1")
    st = HumanMessage(
        content="补充要求：改用方案 B",
        id="st1",
        additional_kwargs={"ginno_steer": {"steer_id": "s1", "text": "补充要求：改用方案 B"}},
    )
    a2 = AIMessage(content="吸收 steer 后继续 ✅", id="a2")
    ui = _messages_to_ui([h1, a1, st, a2], None)

    bubbles = _bubbles(ui)
    assert len(bubbles) == 1, "steer 是 mid-turn 注入，不得拆泡"
    kinds = [b.get("kind") for b in bubbles[0]["blocks"]]
    assert "steer" in kinds


def test_receipt_before_any_ai_renders_standalone_then_attaches():
    """会话以回执开场的边界：无旧泡可 flush，回执随新气泡渲染不丢。"""
    te = HumanMessage(
        content="[task finished] t_9 exit 0",
        id="te0",
        additional_kwargs={"ginno_task_event": {
            "task": "t_9", "kind": "exit", "title": "bg", "exit": 0, "dur": "2m",
        }},
    )
    a1 = AIMessage(content="被回执唤起的首个回复", id="a9")
    ui = _messages_to_ui([te, a1], None)

    bubbles = _bubbles(ui)
    assert len(bubbles) == 1
    assert bubbles[0]["blocks"][0].get("kind") == "task_event"


def test_coalesced_plan_and_subagent_returns_keep_order():
    combined = HumanMessage(
        id="batched-returns",
        content=('Below are the returns from 2 subagents:\n\n'
                 '<ginno_plan_update plan="pl_demo">Build done</ginno_plan_update>\n\n'
                 '<ginno_subagent_result session="s_demo">Result done</ginno_subagent_result>'),
        additional_kwargs={"ginno_subagent_result": "plan-pl_demo,s_demo"},
    )
    bubbles = _bubbles(_messages_to_ui([combined, AIMessage(content="ack")], None))
    assert bubbles[0]["blocks"] == [
        {"kind": "plan_update", "planId": "pl_demo", "text": "Build done"},
        {"kind": "subagent_result", "sessionId": "s_demo", "goal": "", "summary": "Result done"},
        {"kind": "text", "text": "ack"},
    ]


def test_recovery_turn_survives_compaction_and_history_addressing():
    from ginno_runtime.api.sessions.history import address_rows
    from ginno_runtime.compaction import _copy_with_new_id

    def compact(mid):
        return _copy_with_new_id(_copy_with_new_id(mid))

    def receipt(mid, marker):
        return HumanMessage(content="[lastwords]", id=mid, additional_kwargs={
            "ginno_lastwords": marker,
            "ginno_task_event": {"task": "lastwords-test", "kind": "lastwords"},
        })

    marker = {"recovery_id": "r"}
    rows = _messages_to_ui([
        compact(HumanMessage(content="start", id="turn-a")), AIMessage(content="before"),
        compact(receipt("lw-auto", marker)), AIMessage(content="after"),
        receipt("keep_old", marker), AIMessage(content="again"),
        receipt("keep_notify", {"reason": "quit"}), AIMessage(content="notification"),
        HumanMessage(content="next", id="turn-b"), AIMessage(content="done"),
    ], "dev")
    address_rows(rows)
    assert rows[0]["id"].startswith("keep_")
    bubbles = _bubbles(rows)
    assert [b["turnId"] for b in bubbles] == ["turn-a", "lw-auto", "keep_old", "turn-a", "turn-b"]
    assert bubbles[2]["blocks"][0]["legacyResume"]
    assert "legacyResume" not in bubbles[3]["blocks"][0]


def test_legacy_double_restart_matches_the_prior_turn_even_after_compaction():
    from ginno_runtime.compaction import _copy_with_new_id
    from ginno_runtime.lastwords_restore import _source_id

    sid = "s-legacy"
    rid = _source_id({"session_id": sid, "turn_id": "original"})

    def receipt(mid, **extra):
        return HumanMessage(content="[lastwords]", id=mid, additional_kwargs={
            "ginno_lastwords": {"session_id": sid, "reason": "dev-swap", **extra},
            "ginno_task_event": {"task": "lastwords-s-legacy", "kind": "lastwords"},
        })

    messages = [HumanMessage(id="original", content="question"), AIMessage(content="first"),
                receipt("lw-one", recovery_id=rid), AIMessage(content="second"),
                receipt(f"lastwords-{rid}"), receipt("lw-two", recovery_id=rid), AIMessage(content="third")]
    rows = _messages_to_ui([_copy_with_new_id(_copy_with_new_id(m)) for m in messages], "dev", session_id=sid)
    notice, continued = _bubbles(rows)[-1]["blocks"][:2]
    assert notice["recovery"] == {"sourceTurnId": "lw-one", "recoveryId": rid}
    assert continued["recovery"] == {**notice["recovery"], "resumeTurnId": "lw-two"}
    unrelated = [HumanMessage(id="different", content="new"), AIMessage(content="other"), *messages[4:]]
    rows = _messages_to_ui(unrelated, "dev", session_id=sid)
    assert all("recovery" not in block for block in _bubbles(rows)[-1]["blocks"])
