"""Owner-side actions added for the observation window: send as self, one-off interjection, decide in place."""

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage

from ginno_runtime.delegated_chat import DelegatedChatConflict, DelegatedChatError
from ginno_runtime.delegated_chat.coordinator import DelegatedChatRefused
from ginno_runtime.delegated_chat.feedback import Feedback
from ginno_runtime.delegated_chat.feedback_contract import Command
from ginno_runtime.delegated_chat.turns import _candidate
from test_delegated_chat_coordinator import OWNER, act, candidate, create, draft_fields, message, opened, phase, until  # noqa: F401
from test_delegated_chat_coordinator import runtime as runtime

pytestmark = pytest.mark.unit
DECISION = {
    "plan": "按原计划约周五 16:00", "proposal": "对方希望改到周六上午", "recommendation": "可以接受，但请对方确认具体时间",
    "options": [
        {"id": "sat", "label": "同意改到周六，请对方确认具体时间", "consequence": "代聊将回复对方接受周六并约定时间"},
        {"id": "fri", "label": "婉拒改期，坚持周五 16:00", "consequence": "代聊将婉拒并再次提议周五"},
    ],
}


def events_pushed(events, mandate_id):
    return [event for event in events if event.get("mandate_id") == mandate_id]


def asking(decision=DECISION, question="可以改到周六吗？"):
    async def turn(context, refresh, emit):
        snapshot = await refresh()
        return {"action": "ask_owner", "question": question, "decision": decision, "evidence": [r["event_id"] for r in snapshot["records"]],
                "covered_ids": [r["event_id"] for r in snapshot["records"]], "covered_revision": snapshot["revision"]}
    return turn


async def taken(runtime, service, mode="auto"):
    mandate = await opened(runtime, service, mode)
    await act(service, mandate, "take_over")
    return await phase(service, mandate, "taken")


async def test_owner_send_relays_exact_text_only_while_taken_over_and_consumes_the_batch(runtime):
    running, clock, shim, driver, events = runtime
    async with running() as service:
        mandate = await opened(runtime, service)
        with pytest.raises(DelegatedChatRefused) as refused:
            await act(service, mandate, "owner_send", text="提前插话")
        assert refused.value.code == "NOT_TAKEN_OVER"
        for bad in ({"text": "   "}, {"text": "x" * 4001}):
            with pytest.raises(DelegatedChatError):
                await act(service, mandate, "owner_send", **bad)
        await shim.event(message(1, "周五可以吗？"))
        review = await phase(service, mandate, "review")
        assert [params["text"] for params in shim.sent] == ["首句"]
        assert review["can_owner_send"] is False and review["pending_decision"] is None

        taken_over = await act(service, review, "take_over")
        assert taken_over["phase"] == "taken" and taken_over["draft"] is None and taken_over["can_owner_send"] is True
        await shim.event(message(2, "那就周五下午吧"))
        calls = len(driver.calls)
        notifications = len(events)
        sent = await act(service, taken_over, "owner_send", key="send-1", text="  我来回复：周五下午可以  ")
        assert sent["phase"] == "taken" and sent["can_owner_send"] is True and sent["pending_delivery"] is None
        await asyncio.sleep(0)  # owner notifications are scheduled as tasks
        assert len(events) > notifications and events[-1]["type"] == "delegated_chat.updated"
        assert [params["text"] for params in shim.sent] == ["首句", "我来回复：周五下午可以"]
        assert len(driver.calls) == calls, "owner text must not pass through the model"
        assert set(shim.sent[1]) == {"binding_ref", "send_key", "text"}
        outgoing = [event for event in sent["events"] if event["kind"] == "outgoing"][-1]
        assert (outgoing["author"], outgoing["status"], outgoing["draft_id"], outgoing["send_key"]) == (
            "owner", "accepted", None, shim.sent[1]["send_key"])
        assert outgoing["ref_ids"] == ["in:1", "in:2"] and service.store.get(mandate["id"])["records"] == []

        # Same request_id replays the stored outcome without a second delivery; a different payload conflicts.
        replay = await act(service, taken_over, "owner_send", key="send-1", text="  我来回复：周五下午可以  ")
        assert replay["phase"] == "taken" and len(shim.sent) == 2
        with pytest.raises(DelegatedChatConflict):
            await act(service, taken_over, "owner_send", key="send-1", text="另一句话")
        await act(service, taken_over, "owner_send", key="send-2", text="另一句")
        assert len(shim.sent) == 3 and service.store.get(mandate["id"])["records"] == []

        # The answered batch is merged: resuming does not re-answer it, and the model sees the owner's words.
        await act(service, taken_over, "resume")
        resumed = await phase(service, mandate, "waiting")
        assert len(shim.sent) == 3 and resumed["can_owner_send"] is False
        await shim.event(message(3, "好的，周五见"))
        clock.advance(5)
        await phase(service, mandate, "review")
        last = driver.calls[-1]
        assert [record["event_id"] for record in last["records"]] == ["in:3"]
        assert last["public_history"][-2:] == [
            {"author": "owner", "text": "我来回复：周五下午可以", "send_key": shim.sent[1]["send_key"]},
            {"author": "owner", "text": "另一句", "send_key": shim.sent[2]["send_key"]}]
        assert [item["text"] for item in last["public_history"] if item.get("author") == "peer"] == ["周五可以吗？", "那就周五下午吧"]
        assert [params["after"] for method, params in shim.requests if method == "sync.open"][-1] == 3


async def test_owner_send_carries_the_approved_cursor_on_confirmation_channels(runtime):
    running, clock, shim, driver, _ = runtime
    shim.caps["requires_confirmation"] = True
    async with running() as service:
        opening = await phase(service, await create(service), "ready")
        await act(service, opening, "start", **draft_fields(opening))
        clock.advance(2)
        waiting = await phase(service, opening, "waiting")
        assert waiting["phase"] == "waiting" and not waiting["can_owner_send"]
        await shim.event(message(1, "周六上午方便吗？"))
        clock.advance(5)
        review = await phase(service, opening, "review")
        await act(service, review, "take_over")
        taken_over = await phase(service, opening, "taken")
        sent = await act(service, taken_over, "owner_send", text="我来回")
        assert shim.sent[1] == {"binding_ref": BINDING_REF, "send_key": shim.sent[1]["send_key"], "text": "我来回",
                                "approved_cursor": 1}
        assert sent["phase"] == "taken" and sent["draft"] is None
        assert service.store.get(opening["id"])["records"] == []


BINDING_REF = "account:chat"


async def test_owner_send_refusals_carry_codes_and_unknown_result_blocks_further_sends(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await taken(runtime, service)
        shim.submit = lambda params: asyncio.sleep(0, result={"state": "unknown"})
        unknown = await act(service, mandate, "owner_send", text="在吗")
        assert unknown["pending_delivery"] == {"send_key": shim.sent[-1]["send_key"], "text": "在吗"}
        assert unknown["can_owner_send"] is False
        with pytest.raises(DelegatedChatRefused) as busy:
            await act(service, unknown, "owner_interject", text="再一句")
        assert busy.value.code == "SEND_IN_PROGRESS"
        shim.submit = None
        await act(service, unknown, "verify_delivery", expected_revision=unknown["revision"],
                  send_key=shim.sent[-1]["send_key"], verification="not_sent")
        current = await service.get(mandate["id"], **OWNER)
        assert current["phase"] == "taken" and current["can_owner_send"] is True
        offline = service.store.get(mandate["id"])
        offline["sync"] = "offline"
        service.store.save(offline)
        with pytest.raises(DelegatedChatRefused) as not_ready:
            await act(service, current, "owner_send", key="offline", text="离线时")
        assert not_ready.value.code == "CHANNEL_NOT_READY"
        assert len(shim.sent) == 2


@pytest.mark.parametrize("outcome", ["accepted", "failed_before_accept", "unknown"])
async def test_owner_interject_sends_once_then_resumes_or_stays_taken_on_failure(runtime, outcome):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await taken(runtime, service)
        shim.submit = (lambda params: {"state": outcome}) if outcome != "accepted" else None
        result = await act(service, mandate, "owner_interject", text="这句我自己回")
        assert shim.sent[-1]["text"] == "这句我自己回" and len(driver.calls) == 1
        replay = await act(service, mandate, "owner_interject", key="owner_interject", text="这句我自己回")
        assert len(shim.sent) == 2 and replay["phase"] == result["phase"]
        if outcome == "accepted":
            resumed = await phase(service, mandate, "waiting")
            assert resumed["can_owner_send"] is False
            kinds = [(event["kind"], event.get("author")) for event in resumed["events"]]
            assert ("outgoing", "owner") in kinds and ("owner_resume", "owner") in kinds
            await shim.event(message(1, "收到，谢谢"))
            clock.advance(5)
            await phase(service, mandate, "waiting")
            assert [params["text"] for params in shim.sent][-1] == "in:1"
        else:
            current = await service.get(mandate["id"], **OWNER)
            assert current["phase"] == "taken"
            assert not any(event["kind"] == "owner_resume" for event in current["events"])
            assert any(event["kind"] == "receipt" for event in current["events"])


async def test_pending_decision_is_structured_and_answerable_exactly_once(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        driver.runner = asking()
        await shim.event(message(1, "周六上午方便吗？"))
        clock.advance(5)
        decision = await phase(service, mandate, "decision")
        pending = decision["pending_decision"]
        seq = [event for event in decision["events"] if event["kind"] == "decision"][-1]["seq"]
        assert pending == {
            "id": f"delegate:{seq}", "source": "delegate", "question": "可以改到周六吗？", "refs": [],
            "plan": DECISION["plan"], "proposal": DECISION["proposal"], "recommendation": DECISION["recommendation"],
            "options": DECISION["options"], "quotes": [{"event_id": "in:1", "text": "周六上午方便吗？"}],
        }
        assert decision["question"] == "可以改到周六吗？"
        driver.runner = None
        for bad in ({"decision_id": "delegate:0", "option_id": "sat"}, {"decision_id": pending["id"]},
                    {"decision_id": pending["id"], "option_id": "sat", "text": "其他"},
                    {"decision_id": pending["id"], "option_id": "nope"}):
            with pytest.raises(DelegatedChatError):
                await act(service, decision, "owner_decide", **bad)
        assert [params["text"] for params in shim.sent] == ["首句"]
        answered = await act(service, decision, "owner_decide", key="decide-1", decision_id=pending["id"], option_id="sat")
        assert answered["pending_decision"] is None and answered["question"] is None
        record = [event for event in answered["events"] if event["kind"] == "owner_decision"][-1]
        assert (record["author"], record["surface"], record["option_id"], record["decision_id"]) == ("owner", "panel", "sat", pending["id"])
        assert record["text"] == DECISION["options"][0]["label"]
        replay = await act(service, decision, "owner_decide", key="decide-1", decision_id=pending["id"], option_id="sat")
        assert replay["pending_decision"] is None
        with pytest.raises(DelegatedChatConflict):
            await act(service, decision, "owner_decide", key="decide-2", decision_id=pending["id"], option_id="fri")
        with pytest.raises(DelegatedChatConflict):
            await act(service, decision, "owner_decide", key="decide-3", decision_id=pending["id"], text="其他方案")
        clock.advance(5)
        await phase(service, mandate, "waiting")
        assert driver.calls[-1]["guidance"] == [DECISION["options"][0]["label"]]
        assert "question" not in driver.calls[-1]
        assert [params["text"] for params in shim.sent][-1] == "in:1"


async def test_free_text_decision_and_legacy_question_without_structured_fields(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        driver.runner = asking(decision=None)
        await shim.event(message(1, "周六上午方便吗？"))
        clock.advance(5)
        decision = await phase(service, mandate, "decision")
        pending = decision["pending_decision"]
        assert pending["source"] == "delegate" and pending["options"] == []
        assert pending["plan"] is None and pending["proposal"] is None and pending["recommendation"] is None
        assert pending["quotes"] == [{"event_id": "in:1", "text": "周六上午方便吗？"}]
        answered = await act(service, decision, "owner_decide", decision_id=pending["id"], text="  问对方周日是否可以  ")
        assert answered["pending_decision"] is None
        record = [event for event in answered["events"] if event["kind"] == "owner_decision"][-1]
        assert record["text"] == "问对方周日是否可以" and record["option_id"] is None
        with pytest.raises(DelegatedChatError):
            await act(service, decision, "owner_decide", key="long", decision_id=pending["id"], text="长" * 601)


@pytest.mark.parametrize("panel_first", [True, False])
async def test_decide_shares_the_session_answer_path_in_both_orders(runtime, panel_first):
    running, clock, shim, driver, _ = runtime

    async def question_assess(context):
        rows = context["new_observations"]
        if any(row["kind"] == "incoming" for row in rows):
            return {"reason": "对方提出新要求", "question": "是否同意改到周六？"}
        return {"reason": "无动作"}

    async with running(feedback_factory=lambda service: Feedback(service, question_assess)) as service:
        mandate = await opened(runtime, service, "review", feedback={"report": "all"})
        await shim.event(message(1, "周六上午方便吗？"))
        clock.advance(3)

        async def pending():
            row = await service.get(mandate["id"], **OWNER)
            return row["pending_decision"] or None

        decision = await until(pending)
        assert decision["source"] == "session" and decision["question"] == "是否同意改到周六？"
        assert decision["options"] == [] and decision["plan"] is None and decision["quotes"] == []
        answer = Command(kind="answer", ref=decision["id"], text="同意周六")
        if panel_first:
            await act(service, {"id": mandate["id"]}, "owner_decide", decision_id=decision["id"], text="同意周六")
            with pytest.raises(DelegatedChatConflict):
                await service.feedback_action(mandate["id"], **OWNER, request_id="session-late", command=answer)
            surface = "panel"
        else:
            await service.feedback_action(mandate["id"], **OWNER, request_id="session-first", command=answer)
            with pytest.raises(DelegatedChatConflict):
                await act(service, {"id": mandate["id"]}, "owner_decide", decision_id=decision["id"], text="同意周六")
            surface = "session"
        current = await service.get(mandate["id"], **OWNER)
        assert current["pending_decision"] is None and current["feedback"]["question"] is None
        record = [event for event in current["events"] if event["kind"] == "owner_decision"]
        assert [(row["surface"], row["text"]) for row in record] == [(surface, "同意周六")]
        assert [row["text"] for row in service.store.feedback(mandate["id"], states=("pending", "read", "assessment"))
                if row["kind"] == "owner_answer"] == ["同意周六"]


async def test_late_peer_message_lifts_pending_decision_and_invalidates_id(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        driver.runner = asking()
        await shim.event(message(1, "周六上午方便吗？"))
        clock.advance(5)
        decision = await phase(service, mandate, "decision")
        driver.runner = None
        await shim.event(message(2, "或者周五下午也行"))
        clock.advance(5)
        lifted = await phase(service, mandate, "waiting")
        assert lifted["pending_decision"] is None
        with pytest.raises(DelegatedChatConflict):
            await act(service, decision, "owner_decide", decision_id=decision["pending_decision"]["id"], text="周五")


@pytest.mark.parametrize("action", ["ask_owner", "reply"])
async def test_turn_candidate_normalizes_optional_decision_block(action):
    ids = {"covered_ids": ["in:1"], "covered_revision": 1}
    base = {"action": action, "evidence": ["in:1"]}
    raw = {"decision": {"plan": "原计划", "proposal": "对方提议", "recommendation": "建议", "options": [
        {"id": "Sat!", "label": "非法 id", "consequence": "丢弃"},
        {"id": "ok", "label": " 同意 ", "consequence": "继续"},
        {"id": "ok", "label": "重复 id", "consequence": "丢弃"},
        {"id": "bare", "label": "无后果说明"},
        "bad",
    ]}}
    raw.update({"question": "可以吗？"} if action == "ask_owner" else {"text": "草稿"})
    result = _candidate(AIMessage(content=json.dumps({**base, **raw})), {"in:1"}, 1)
    if action == "ask_owner":
        assert result["decision"] == {"plan": "原计划", "proposal": "对方提议", "recommendation": "建议", "options": [
            {"id": "ok", "label": "同意", "consequence": "继续"}, {"id": "bare", "label": "无后果说明", "consequence": ""}]}
    else:
        assert "decision" not in result
    broken = {"action": "ask_owner", "question": "可以吗？", "evidence": [], "decision": {"options": "nope", "plan": 7}}
    assert "decision" not in _candidate(AIMessage(content=json.dumps(broken)), {"in:1"}, 1)
