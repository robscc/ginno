"""代聊 P2 ⑫ 智能跟进提醒：只提醒用户，到期不外发；到期/未到期/一次/已回复/结案。"""

import asyncio

import pytest

from ginno_runtime.delegated_chat import DelegatedChatConflict, DelegatedChatError
from ginno_runtime.delegated_chat import followup
from ginno_runtime.delegated_chat.coordinator import _needs_action

from test_delegated_chat_coordinator import (  # noqa: F401
    OWNER, act, message, opened,
)
from test_delegated_chat_coordinator import runtime as _runtime

runtime = _runtime  # shared fixture: fake clock, fake shim, scripted driver

pytestmark = pytest.mark.unit
REMIND_AFTER = 3600  # seconds after the last unanswered outgoing message


async def reminders(snapshot):
    return [event for event in snapshot["events"] if event["kind"] == "followup_reminder"]


async def replied(service, mandate_id):
    """Wait until the peer frame is journalled (what cancels/clears the reminder)."""
    for _ in range(100):
        state = service.store.get(mandate_id)
        if state["in_seq"] >= 1 and not state["turn_id"] and not state["needs_turn"]:
            return
        await asyncio.sleep(0)
    pytest.fail("peer message was not journalled")


async def settle():
    """Let every already-scheduled asyncio callback run (fake clock never waits on wall time)."""
    for _ in range(20):
        await asyncio.sleep(0)


async def test_no_reminder_configured_creates_no_task_and_writes_nothing(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        sent_before, requests_before = len(shim.sent), len(shim.requests)
        assert service.followup.task is None and mandate["followup"] is None
        clock.advance(REMIND_AFTER * 3)
        await settle()
        assert service.followup.task is None
        current = await service.get(mandate["id"], **OWNER)
        assert await reminders(current) == [] and current["followup"] is None
        assert (len(shim.sent), len(shim.requests)) == (sent_before, requests_before)
        inbox = await service.inbox("project")
        assert inbox["items"][0]["needs_action"] == []


async def test_configured_but_not_due_does_not_remind(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        armed = await act(service, mandate, "set_followup", remind_after=REMIND_AFTER)
        assert armed["followup"] == {"remind_after": REMIND_AFTER, "reminded_at": None, "pending": False}
        assert service.followup.task is not None
        sent_before, requests_before = len(shim.sent), len(shim.requests)
        clock.advance(REMIND_AFTER - 1)
        await settle()
        current = await service.get(mandate["id"], **OWNER)
        assert await reminders(current) == [] and current["followup"]["pending"] is False
        assert (len(shim.sent), len(shim.requests)) == (sent_before, requests_before)
        assert (await service.inbox("project"))["items"][0]["needs_action"] == []


async def test_due_reminds_once_in_inbox_and_never_sends(runtime):
    running, clock, shim, driver, events = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        await act(service, mandate, "set_followup", remind_after=REMIND_AFTER)
        await act(service, mandate, "set_followup", key="set_followup-retry", remind_after=REMIND_AFTER)
        sent_before, requests_before = len(shim.sent), len(shim.requests)
        notified_before = len(events)
        clock.advance(REMIND_AFTER)
        await settle()
        for _ in range(3):  # repeated scans must not repeat the reminder
            assert service.followup.scan() is None
            await settle()

        current = await service.get(mandate["id"], **OWNER)
        notes = await reminders(current)
        assert [note["text"] for note in notes] == [followup.TEXT]
        assert current["followup"] == {"remind_after": REMIND_AFTER, "reminded_at": notes[0]["at"], "pending": True}
        assert len({note["seq"] for note in notes}) == 1
        assert sum(item["type"] == "delegated_chat.updated" for item in events) > notified_before

        item = next(item for item in (await service.inbox("project"))["items"] if item["id"] == mandate["id"])
        assert item["needs_action"] == ["followup"] and item["bucket"] == "action"
        assert item["last_message"]["author"] == "delegate"  # the reminder is not a chat message

        assert len(shim.sent) == sent_before
        assert [method for method, _ in shim.requests[requests_before:]] == []
        assert not any(turn.get("followup") for turn in driver.calls)


async def test_peer_reply_before_due_cancels_the_reminder(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        await act(service, mandate, "set_followup", remind_after=REMIND_AFTER)
        clock.advance(5)
        await shim.event(message(1, "周五可以。"))
        await replied(service, mandate["id"])
        clock.advance(REMIND_AFTER)  # the delegate's answer to the reply is only `quiet` seconds old
        await settle()
        current = await service.get(mandate["id"], **OWNER)
        assert await reminders(current) == [] and current["followup"]["pending"] is False
        # The setting now applies to the delegate's latest unanswered message instead.
        clock.advance(REMIND_AFTER)
        await settle()
        current = await service.get(mandate["id"], **OWNER)
        assert len(await reminders(current)) == 1 and current["followup"]["pending"] is True


async def test_reply_after_the_reminder_clears_it(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        await act(service, mandate, "set_followup", remind_after=REMIND_AFTER)
        clock.advance(REMIND_AFTER)
        await settle()
        assert (await service.get(mandate["id"], **OWNER))["followup"]["pending"] is True
        assert (await service.inbox("project"))["items"][0]["needs_action"] == ["followup"]
        clock.advance(5)
        await shim.event(message(1, "周五可以。"))
        await replied(service, mandate["id"])
        current = await service.get(mandate["id"], **OWNER)
        assert len(await reminders(current)) == 1 and current["followup"]["pending"] is False
        assert "followup" not in (await service.inbox("project"))["items"][0]["needs_action"]


async def test_closed_mandate_is_never_reminded(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        await act(service, mandate, "set_followup", remind_after=REMIND_AFTER)
        await act(service, mandate, "end")
        clock.advance(REMIND_AFTER)
        await settle()
        assert service.followup.task is None
        current = await service.get(mandate["id"], **OWNER)
        assert await reminders(current) == []
        with pytest.raises(DelegatedChatConflict):
            await act(service, mandate, "set_followup", key="closed", remind_after=REMIND_AFTER)


async def test_clearing_and_validation(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        await act(service, mandate, "set_followup", remind_after=REMIND_AFTER)
        cleared = await act(service, mandate, "set_followup", key="clear", remind_after=None)
        assert cleared["followup"] is None and service.followup.task is None
        for bad in (59, followup.MAX_REMIND_AFTER + 1, 3600.0, True):
            with pytest.raises(DelegatedChatError):
                await act(service, mandate, "set_followup", key=f"bad-{bad!r}", remind_after=bad)
        await act(service, mandate, "set_followup", key="ok", remind_after=followup.MIN_REMIND_AFTER)
        assert (await service.get(mandate["id"], **OWNER))["followup"]["remind_after"] == 60


async def test_restart_rearms_a_pending_reminder(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        await act(service, mandate, "set_followup", remind_after=REMIND_AFTER)
        mandate_id = mandate["id"]
    clock.advance(REMIND_AFTER)
    async with running() as service:
        await settle()
        current = await service.get(mandate_id, **OWNER)
        assert len(await reminders(current)) == 1 and current["followup"]["pending"] is True
        assert service.followup.scan() is None  # already reminded: nothing left to arm


def test_pending_requires_a_later_chat_event():
    config = {"remind_after": 60, "reminded_at": 5.0, "reminded_out_seq": 3}
    state = {"terminal": None, "followup_reminder": config}
    chat = [{"seq": 1, "kind": "outgoing"}, {"seq": 3, "kind": "outgoing"}]
    assert followup.pending(state, chat) is True
    assert followup.awaiting_reply(chat) is None  # no `at` on the record: never due
    for kind in ("incoming", "outgoing", "self"):
        assert followup.pending(state, chat + [{"seq": 4, "kind": kind}]) is False
    assert followup.pending({**state, "terminal": "finished"}, chat) is False
    assert followup.pending({"followup_reminder": {"remind_after": 60, "reminded_at": None}}, chat) is False
    assert _needs_action({"terminal": None, "send_unknown": False, "followup_reminder": config},
                         {"pending_decision": None, "pending_delivery": None, "phase": "waiting",
                          "events": chat}) == ["followup"]
