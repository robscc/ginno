"""Multi-contact mandates: one draft/approval/decision, N independent contact threads.

Each additional contact keeps its own cursor, reply counter and delivery envelope. Sends fan out
only through the approved draft path, so every existing "zero sends without authorization"
guarantee carries over to the other contacts.
"""

import asyncio

import pytest

from ginno_runtime.delegated_chat import DelegatedChatConflict, DelegatedChatError, DelegatedChatNotFound
from ginno_runtime.delegated_chat.coordinator import DelegatedChatRefused
from test_delegated_chat_coordinator import (
    BINDING,
    OWNER,
    Clock,
    Driver,
    act,
    candidate,
    draft_fields,
    phase,
    until,
)

pytestmark = pytest.mark.unit
OTHERS = ["account:li", "account:zhao"]
PEERS = {BINDING["binding_ref"]: "王宁", "account:li": "李雷", "account:zhao": "赵四"}


def target(ref):
    return {"binding_ref": ref}


class MultiShim:
    """One instance, several direct chats; cursors and replay queues are per binding."""

    def __init__(self):
        self.requests = []
        self.sent = []
        self.caps = {"replay": True, "typing": True}
        self.heads = {}
        self.replay = {}
        self.submit = None
        self.ready = {}

    async def start(self):
        pass

    async def close(self):
        pass

    async def list_bindings(self):
        return [{"instance_id": "shim", "binding_ref": ref, "account_label": "账号", "peer_label": PEERS[ref],
                 "capabilities": dict(self.caps)} for ref in PEERS]

    def capabilities(self, instance):
        assert instance == BINDING["instance_id"]
        return self.caps

    async def request(self, instance, method, params):
        assert instance == BINDING["instance_id"]
        assert not self.service.store.db.in_transaction
        ref = params["binding_ref"]
        self.requests.append((method, ref))
        if method == "sync.head":
            return {"cursor": self.heads.get(ref, 0)}
        if method == "sync.open":
            head = self.heads.get(ref, 0)
            for frame in self.replay.get(ref, []):
                if frame["cursor"] > params["after"]:
                    await self.event(ref, frame)
            if self.ready.get(ref, True):
                await self.event(ref, {"name": "sync.ready", "data": {"through": head}})
            return {"head": head}
        if method == "sync.ack":
            return {"acked": params["cursor"]}
        assert method == "send.submit", method
        self.sent.append(params)
        if self.submit:
            return await self.submit(params)
        return {"state": "accepted", "remote_id": f"remote:{len(self.sent)}"}

    async def event(self, ref, frame):
        if "cursor" in frame:
            self.heads[ref] = max(self.heads.get(ref, 0), frame["cursor"])
        await self.service.on_shim_event(BINDING["instance_id"], {"binding_ref": ref, **frame})

    def texts(self, ref):
        return [item["text"] for item in self.sent if item["binding_ref"] == ref]

    def keys(self, ref):
        return [item["send_key"] for item in self.sent if item["binding_ref"] == ref]


def message(ref, cursor, text, *, author="peer", **details):
    return {"name": "message", "event_id": f"in:{cursor}", "cursor": cursor,
            "data": {"author": author, "text": text, **details}}


@pytest.fixture
def runtime(tmp_path):
    clock, shim, driver, events = Clock(), MultiShim(), Driver(), []
    from contextlib import asynccontextmanager

    from ginno_runtime.delegated_chat import DelegatedChatService

    @asynccontextmanager
    async def running(**options):
        service = DelegatedChatService(tmp_path / "delegate.sqlite3", shim, driver, clock=clock,
                                       on_owner_event=events.append, **options)
        shim.service = service
        async with service.lifespan():
            yield service

    return running, clock, shim, driver, events


async def create(service, key="create", **overrides):
    fields = dict(OWNER, **BINDING, request_id=key, goal="约周五评审", scope="只谈时间",
                  contacts=[target(ref) for ref in OTHERS])
    return await service.create(**(fields | overrides))


def incoming(snapshot, contact=None):
    return [event for event in snapshot["events"] if event["kind"] == "incoming"
            and (contact is None or event.get("contact") == contact)]


async def test_single_contact_snapshot_and_sends_are_unchanged(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        ready = await phase(service, await create(service, contacts=None), "ready")
        assert "contacts" not in ready
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        waiting = await phase(service, ready, "waiting")
        assert "contacts" not in waiting
        assert [ref for _, ref in shim.requests if _ == "sync.open"] == [BINDING["binding_ref"]]
        assert len(shim.sent) == 1 and shim.sent[0]["binding_ref"] == BINDING["binding_ref"]
        assert "contacts" not in service.store.get(ready["id"])


async def test_create_validates_contacts_and_refuses_held_or_unknown_bindings(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        for bad in ({"binding_ref": "account:nobody"}, {"binding_ref": BINDING["binding_ref"]}, {}):
            with pytest.raises((DelegatedChatError, DelegatedChatNotFound)):
                await create(service, key=f"bad-{list(bad.values())}", contacts=[bad])
        with pytest.raises(DelegatedChatError, match="distinct"):
            await create(service, key="dup", contacts=[target("account:li"), target("account:li")])
        with pytest.raises(DelegatedChatError):
            await create(service, key="many", contacts=[target(f"account:c{i}") for i in range(9)])
        await create(service)
        # Every additional binding is held against other mandates, like the primary one.
        with pytest.raises(DelegatedChatConflict, match="active mandate"):
            await create(service, binding_ref="account:zhao", contacts=None, session_id="someone-else", key="again")
        assert service._bound_contact("shim", "account:zhao")[1] == 2
        assert service._bound_contact("shim", "account:none") == (None, None)


async def test_without_authorization_nothing_is_sent_to_any_contact(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        assert len(ready["contacts"]) == 3
        assert [(row["binding_ref"], row["peer_label"], row["sending"], row["pending_delivery"])
                for row in ready["contacts"]] == [(ref, PEERS[ref], False, None) for ref in PEERS]
        assert sorted(ref for method, ref in shim.requests if method == "sync.open") == sorted(PEERS)
        clock.advance(10)
        await asyncio.sleep(0)
        assert shim.sent == []
        # A modified approval is refused and sends nothing.
        with pytest.raises(DelegatedChatConflict):
            await act(service, ready, "approve", "approve", expected_revision=ready["revision"],
                      draft_id=ready["draft"]["id"], text=ready["draft"]["text"] + "改动")
        # Ending before approval still sends nothing.
        await act(service, ready, "end")
        clock.advance(10)
        assert shim.sent == []
    sent, shim.sent = shim.sent, []
    assert sent == []
    async with running() as service:
        # In automatic mode the opening still needs the owner's start; nothing goes to any contact before it.
        automatic = await phase(service, await create(service, key="auto", mode="auto"), "ready")
        clock.advance(10)
        assert shim.sent == []
        await act(service, automatic, "start", **draft_fields(automatic))
        clock.advance(2)
        await phase(service, automatic, "waiting")
        assert sorted(item["binding_ref"] for item in shim.sent) == sorted(PEERS)


async def test_fan_out_sends_exactly_one_envelope_per_contact_and_never_repeats(runtime):
    running, clock, shim, driver, _ = runtime
    shim.caps.update(requires_confirmation=True, send_idempotency=True)

    async def submit(params):
        # The cursor the shim re-checks is the contact's own, not the primary's.
        assert params["approved_cursor"] == 0
        await shim.event(params["binding_ref"], {"name": "send.receipt", "cursor": shim.heads.get(params["binding_ref"], 0) + 1,
                                                 "event_id": f"sent:{len(shim.sent)}",
                                                 "data": {"state": "accepted", "send_key": params["send_key"],
                                                          "remote_id": f"remote:{len(shim.sent)}"}})
        return {"state": "accepted", "remote_id": f"remote:{len(shim.sent)}"}

    shim.submit = submit
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        assert shim.sent == []
        fields = draft_fields(ready)
        await act(service, ready, "start", key="approve-1", **fields)
        clock.advance(2)
        waiting = await phase(service, ready, "waiting")
        # A replay of the same approval neither sends again nor conflicts.
        replay = await act(service, ready, "start", key="approve-1", **fields)
        assert replay["phase"] == waiting["phase"]
        assert len(shim.sent) == 3
        for ref in PEERS:
            assert len(shim.keys(ref)) == len(set(shim.keys(ref))) == 1
        assert len({item["send_key"] for item in shim.sent}) == 3
        assert {item["text"] for item in shim.sent} == {"首句"}
        assert sorted(ref for method, ref in shim.requests if method == "sync.ack") == sorted(PEERS)
        outgoing = [event for event in waiting["events"] if event["kind"] == "outgoing"]
        assert [(event["text"], event.get("contact")) for event in outgoing] == [
            ("首句", None), ("首句", 1), ("首句", 2)]
        assert all(row["sending"] is False and row["pending_delivery"] is None for row in waiting["contacts"])
        assert service.store.get(ready["id"])["records"] == []


async def test_crossed_replies_are_attributed_to_their_own_contact_thread(runtime):
    running, clock, shim, driver, _ = runtime
    seen = []

    async def runner(context, refresh, emit):
        seen.append(context)
        return candidate(await refresh())

    driver.runner = runner
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        waiting = await phase(service, ready, "waiting")
        # Replies arrive crossed: contact 2 first, then contact 1 twice, then contact 2 again.
        await shim.event("account:zhao", message("account:zhao", 1, "赵四：周五不行"))
        await shim.event("account:li", message("account:li", 1, "李雷：周五可以"))
        await shim.event("account:li", message("account:li", 2, "李雷：下午都行"))
        await shim.event("account:zhao", message("account:zhao", 2, "赵四：周六呢？"))
        await shim.event(BINDING["binding_ref"], message(BINDING["binding_ref"], 1, "王宁：听你们安排"))
        review = await phase(service, ready, "review")
        assert [(event["text"], event.get("contact")) for event in incoming(review)] == [
            ("赵四：周五不行", 2), ("李雷：周五可以", 1), ("李雷：下午都行", 1), ("赵四：周六呢？", 2), ("王宁：听你们安排", None)]
        state = service.store.get(ready["id"])
        assert [(record.get("peer"), record["in_seq"]) for record in state["records"]] == [
            ("赵四", 1), ("李雷", 1), ("李雷", 2), ("赵四", 2), (None, 1)]
        assert [record["event_id"] for record in state["records"]][:2] == ["contact2:in:1", "contact1:in:1"]
        assert state["contacts"][1]["in_seq"] == 2 and state["contacts"][0]["in_seq"] == 2 and state["in_seq"] == 1
        # The model sees every reply once, labelled with the contact who sent it.
        context = seen[-1]
        assert [(record.get("peer"), record["text"]) for record in context["records"]] == [
            ("赵四", "赵四：周五不行"), ("李雷", "李雷：周五可以"), ("李雷", "李雷：下午都行"),
            ("赵四", "赵四：周六呢？"), (None, "王宁：听你们安排")]
        # The follow-up reply fans out to all three contacts; each contact has exactly two envelopes.
        await act(service, review, "approve", key="second", **draft_fields(review))
        clock.advance(2)
        await phase(service, review, "waiting")
        for ref in PEERS:
            assert len(shim.keys(ref)) == 2
            assert shim.texts(ref)[1] == " + ".join(record["event_id"] for record in state["records"])
        # Reply ids of different bindings never collide even though both are "in:1".
        assert service.store.has_gap(state) is False


async def test_one_decision_card_for_the_whole_mandate(runtime):
    running, clock, shim, driver, _ = runtime
    decision = {"options": [{"id": "sat", "label": "改到周六", "consequence": "回复三人周六"},
                            {"id": "fri", "label": "坚持周五", "consequence": "婉拒赵四"}]}

    async def ask(context, refresh, emit):
        snapshot = await refresh()
        if not context["guidance"] and any(record["text"].startswith("赵四") for record in snapshot["records"]):
            return {"action": "ask_owner", "question": "赵四想改周六，改吗？", "decision": decision,
                    "evidence": [record["event_id"] for record in snapshot["records"]],
                    "covered_ids": [record["event_id"] for record in snapshot["records"]],
                    "covered_revision": snapshot["revision"]}
        return candidate(snapshot)

    driver.runner = ask
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        await shim.event("account:li", message("account:li", 1, "李雷：可以"))
        await shim.event("account:zhao", message("account:zhao", 1, "赵四：周六行吗"))
        decision_at = await phase(service, ready, "decision")
        assert decision_at["pending_decision"] is not None
        assert decision_at["pending_decision"]["question"] == "赵四想改周六，改吗？"
        assert decision_at["pending_decision"]["quotes"] == [{"event_id": "contact1:in:1", "text": "李雷：可以"},
                                                             {"event_id": "contact2:in:1", "text": "赵四：周六行吗"}]
        asked = [event for event in decision_at["events"] if event["kind"] == "decision" and "ref_ids" in event]
        assert len(asked) == 1 and "contact" not in asked[0]
        assert all(row["pending_delivery"] is None for row in decision_at["contacts"])
        before = len(shim.sent)
        settled = await act(service, decision_at, "owner_decide", decision_id=decision_at["pending_decision"]["id"],
                            option_id="sat")
        assert settled["pending_decision"] is None
        clock.advance(2)
        # The answer becomes guidance; the resulting draft is approved once and still fans out to all three.
        follow_up = await phase(service, settled, "review")
        assert follow_up["pending_decision"] is None
        await act(service, follow_up, "approve", key="follow-up", **draft_fields(follow_up))
        clock.advance(2)
        await phase(service, follow_up, "waiting")
        assert len(shim.sent) == before + 3
        assert [len({key for key in shim.keys(ref)}) for ref in PEERS] == [2, 2, 2]
        assert len({event["seq"] for event in settled["events"] if event["kind"] == "owner_decision"}) == 1


async def test_contact_with_unknown_result_blocks_further_sends_until_verified(runtime):
    running, clock, shim, driver, _ = runtime

    async def submit(params):
        if params["binding_ref"] == "account:li":
            return {"state": "unknown"}
        return {"state": "accepted", "remote_id": f"remote:{len(shim.sent)}"}

    shim.submit = submit
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)

        async def pending():
            snapshot = await service.get(ready["id"], **OWNER)
            return snapshot if snapshot["contacts"][1]["pending_delivery"] else None

        current = await until(pending)
        assert current["pending_delivery"] is None, "the mandate-level card stays with the primary"
        assert current["contacts"][1]["sending"] is True and current["contacts"][2]["sending"] is False
        assert service.inbox  # smoke: the inbox path still builds
        inbox = await service.inbox("project")
        assert inbox["items"][0]["needs_action"] == ["verify_send"]
        assert current["contacts"][1]["pending_delivery"]["send_key"] == shim.keys("account:li")[0]
        # A new reply drafts again but cannot send while a contact's envelope is unresolved.
        await shim.event(BINDING["binding_ref"], message(BINDING["binding_ref"], 1, "王宁：好的"))
        review = await phase(service, current, "review")
        assert review["phase"] == "review" and len(shim.sent) == 3
        taken = await act(service, review, "take_over")
        assert taken["can_owner_send"] is False
        with pytest.raises(DelegatedChatRefused) as refused:
            await act(service, taken, "owner_send", text="我来")
        assert refused.value.code == "SEND_IN_PROGRESS"
        await act(service, taken, "resume")
        running_state = await service.get(ready["id"], **OWNER)
        await act(service, running_state, "verify_delivery", key="verify", expected_revision=running_state["revision"],
                  send_key=shim.keys("account:li")[0], verification="not_sent")
        assert [event["text"] for event in (await service.get(ready["id"], **OWNER))["events"]
                if event["kind"] == "delivery_verified"] == ["你已核实未发送"]
        # li did not get the message; the others did. Nothing is re-sent to li.
        assert shim.texts("account:li") == ["首句"] and len(shim.sent) == 3


async def test_primary_refused_before_accept_skips_the_other_contacts(runtime):
    running, clock, shim, driver, _ = runtime
    shim.caps["requires_confirmation"] = True

    async def submit(params):
        assert params["binding_ref"] == BINDING["binding_ref"], "contacts are only tried after the primary"
        return {"state": "failed_before_accept"}

    shim.submit = submit
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        error = await phase(service, ready, "error")
        assert shim.sent == [item for item in shim.sent if item["binding_ref"] == BINDING["binding_ref"]]
        assert [event["text"] for event in error["events"] if event["kind"] == "receipt"][1:] == ["主会话未发出，已跳过这位联系人"] * 2
        assert [event.get("contact") for event in error["events"] if event["kind"] == "receipt"] == [None, 1, 2]

        async def released():
            snapshot = await service.get(ready["id"], **OWNER)
            return snapshot if all(row["sending"] is False for row in snapshot["contacts"]) else None

        assert len((await until(released))["contacts"]) == 3


async def test_owner_send_while_taken_over_targets_the_primary_contact_only(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        waiting = await phase(service, ready, "waiting")
        taken = await act(service, waiting, "take_over")
        sent = await act(service, taken, "owner_send", text="我来说一句")
        assert sent["phase"] == "taken"
        assert shim.sent[-1]["binding_ref"] == BINDING["binding_ref"] and len(shim.sent) == 4
        assert [shim.texts(ref)[-1] for ref in OTHERS] == ["首句", "首句"]


async def test_contact_cursor_gap_pauses_the_mandate_until_resumed(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        # A frame beyond the next contiguous cursor leaves a gap on contact 2's thread only.
        await shim.event("account:zhao", message("account:zhao", 3, "赵四：跳号"))
        review = await phase(service, ready, "waiting")
        assert service.store.get(ready["id"])["contacts"][1]["cursor"] == 0
        assert service.store.get(ready["id"])["contacts"][1]["sync"] == "ready"
        assert incoming(review, 2) == []
        # The contact cannot be used for sending; the mandate is blocked, not silently skipping it.
        assert service._contacts_settled(service.store.get(ready["id"])) is False
        await shim.event("account:zhao", message("account:zhao", 1, "赵四：一"))
        await shim.event("account:zhao", message("account:zhao", 2, "赵四：二"))
        async def settled():
            return service._contacts_settled(service.store.get(ready["id"])) or None

        assert await until(settled) is True
        snapshot = await service.get(ready["id"], **OWNER)
        assert [event["text"] for event in incoming(snapshot, 2)] == ["赵四：一", "赵四：二", "赵四：跳号"]
        assert service.store.get(ready["id"])["contacts"][1]["cursor"] == 3
