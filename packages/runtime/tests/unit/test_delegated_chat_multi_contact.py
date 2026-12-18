"""Multi-contact mandates serialize independent one-recipient drafts and confirmations."""

import asyncio

import pytest

from ginno_runtime.delegated_chat import DelegatedChatConflict, DelegatedChatError, DelegatedChatNotFound
from ginno_runtime.delegated_chat.coordinator import DelegatedChatRefused
from ginno_runtime.delegated_chat.references import public_source
from test_delegated_chat_coordinator import (
    BINDING,
    OWNER,
    Clock,
    Driver,
    act,
    candidate,
    draft_fields as single_fields,
    phase,
    until,
)

pytestmark = pytest.mark.unit
OTHERS = ["account:li", "account:zhao"]
PEERS = {BINDING["binding_ref"]: "王宁", "account:li": "李雷", "account:zhao": "赵四"}


def draft_fields(snapshot):
    fields = single_fields(snapshot)
    if snapshot.get("contacts"):
        fields["recipient_ref"] = snapshot["draft"]["recipient_ref"]
    return fields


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
        for override in ({"text": None}, {"text": "改动"}, {"expected_revision": None}, {"draft_id": "old"},
                         {"recipient_ref": OTHERS[0]}, {"recipient_ref": None}):
            with pytest.raises(DelegatedChatConflict):
                await act(service, ready, "start", **(draft_fields(ready) | override))
        with pytest.raises(DelegatedChatConflict):
            await act(service, ready, "guide_from_session", source_message_id="private", text="other",
                      expected_revision=ready["revision"])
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
        assert [item["binding_ref"] for item in shim.sent] == [BINDING["binding_ref"]]


async def test_opening_only_sends_to_confirmed_recipient_and_never_repeats(runtime):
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
        assert len(shim.sent) == 1
        assert [len(shim.keys(ref)) for ref in PEERS] == [1, 0, 0]
        assert shim.sent[0]["text"] == "首句"
        assert [ref for method, ref in shim.requests if method == "sync.ack"] == [BINDING["binding_ref"]]
        outgoing = [event for event in waiting["events"] if event["kind"] == "outgoing"]
        assert [(event["text"], event["contact"]) for event in outgoing] == [("首句", 0)]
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
            ("赵四：周五不行", 2), ("李雷：周五可以", 1), ("李雷：下午都行", 1), ("赵四：周六呢？", 2), ("王宁：听你们安排", 0)]
        state = service.store.get(ready["id"])
        assert [row["contact"] for row in state["records"]] == [2, 2]
        assert [row["contact"] for row in state["queued"]] == [1, 1, 0]
        assert state["contacts"][1]["in_seq"] == 2 and state["contacts"][0]["in_seq"] == 2 and state["in_seq"] == 1
        for pos, ref, ids in [(2, "account:zhao", ["contact2:in:1", "contact2:in:2"]),
                              (1, "account:li", ["contact1:in:1", "contact1:in:2"]),
                              (0, BINDING["binding_ref"], ["contact0:in:1"])]:
            review = await phase(service, ready, "review")
            assert review["draft"]["contact"] == pos and review["draft"]["recipient_ref"] == ref
            assert review["draft"]["covered_ids"] == ids
            assert seen[-1]["binding_ref"] == ref
            assert [row["event_id"] for row in seen[-1]["records"]] == ids
            assert [row["text"] for row in seen[-1]["public_history"]] == (["首句"] if pos == 0 else [])
            await act(service, review, "approve", key=f"reply-{pos}", **draft_fields(review))
            clock.advance(2)
        await phase(service, review, "waiting")
        assert [item["text"] for item in shim.sent] == ["首句", "contact2:in:1 + contact2:in:2",
                                                      "contact1:in:1 + contact1:in:2", "contact0:in:1"]
        assert [len(shim.keys(ref)) for ref in PEERS] == [2, 1, 1]
        assert len({row["send_key"] for row in shim.sent}) == 4
        # Reply ids of different bindings never collide even though both are "in:1".
        assert service.store.has_gap(state) is False


async def test_decision_quotes_and_guidance_stay_with_the_asking_contact(runtime):
    running, clock, shim, driver, _ = runtime
    decision = {"options": [{"id": "sat", "label": "改到周六", "consequence": "回复赵四周六"},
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
        await shim.event("account:zhao", message("account:zhao", 1, "赵四：周六行吗"))
        await shim.event("account:li", message("account:li", 1, "李雷：可以"))
        decision_at = await phase(service, ready, "decision")
        assert decision_at["pending_decision"] is not None
        assert decision_at["pending_decision"]["question"] == "赵四想改周六，改吗？"
        assert decision_at["pending_decision"]["quotes"] == [{"event_id": "contact2:in:1", "text": "赵四：周六行吗"}]
        asked = [event for event in decision_at["events"] if event["kind"] == "decision" and "ref_ids" in event]
        assert len(asked) == 1 and "contact" not in asked[0]
        assert all(row["pending_delivery"] is None for row in decision_at["contacts"])
        before = len(shim.sent)
        with pytest.raises(DelegatedChatConflict):
            await act(service, decision_at, "owner_decide", decision_id="delegate:old", option_id="sat")
        settled = await act(service, decision_at, "owner_decide", decision_id=decision_at["pending_decision"]["id"],
                            option_id="sat")
        assert settled["pending_decision"] is None
        clock.advance(2)
        follow_up = await phase(service, settled, "review")
        assert follow_up["pending_decision"] is None
        await act(service, follow_up, "approve", key="follow-up", **draft_fields(follow_up))
        clock.advance(2)
        li = await phase(service, ready, "review")
        assert li["draft"]["recipient_ref"] == "account:li"
        assert driver.calls[-1]["guidance"] == []
        assert len(shim.sent) == before + 1
        assert [len({key for key in shim.keys(ref)}) for ref in PEERS] == [1, 0, 1]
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

        await phase(service, ready, "waiting")
        await shim.event("account:li", message("account:li", 1, "李雷：可以"))
        review = await phase(service, ready, "review")
        await act(service, review, "approve", **draft_fields(review))
        clock.advance(2)

        async def pending():
            snapshot = await service.get(ready["id"], **OWNER)
            return snapshot if snapshot["contacts"][1]["pending_delivery"] else None

        current = await until(pending)
        assert current["pending_delivery"] is None, "the mandate-level card stays with the primary"
        assert current["contacts"][1]["sending"] is True and current["contacts"][2]["sending"] is False
        inbox = await service.inbox("project")
        entry = inbox["items"][0]
        assert entry["needs_action"] == ["verify_send"] and entry["last_message"]["contact"] == 1
        assert [peer["delivery_status"] for peer in entry["contacts"]] == ["accepted", "unknown", "idle"]
        assert all("pending_delivery" not in peer for peer in entry["contacts"])
        assert [e["contact"] for e in service.store.events(ready["id"]) if e.get("status") == "unknown"] == [1]
        assert current["contacts"][1]["pending_delivery"]["send_key"] == shim.keys("account:li")[0]
        # New input is durable but cannot advance while the previous outcome is unknown.
        await shim.event(BINDING["binding_ref"], message(BINDING["binding_ref"], 1, "王宁：好的"))
        review = await phase(service, current, "unknown")
        assert service.store.get(ready["id"])["queued"][0]["text"] == "王宁：好的"
        assert len(shim.sent) == 2
        taken = await act(service, review, "take_over")
        assert taken["can_owner_send"] is False
        with pytest.raises(DelegatedChatRefused) as refused:
            await act(service, taken, "owner_send", text="我来")
        assert refused.value.code == "SEND_IN_PROGRESS"
        await act(service, taken, "resume")
        running_state = await service.get(ready["id"], **OWNER)
        await act(service, running_state, "verify_delivery", key="verify", expected_revision=running_state["revision"],
                  send_key=shim.keys("account:li")[0], recipient_ref=OTHERS[0], verification="not_sent")
        assert [event["text"] for event in (await service.get(ready["id"], **OWNER))["events"]
                if event["kind"] == "delivery_verified"] == ["你已核实未发送"]
        assert shim.texts("account:li") == ["contact1:in:1"] and len(shim.sent) == 2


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
        assert len(shim.sent) == 1 and shim.sent[0]["binding_ref"] == BINDING["binding_ref"]
        assert [event["text"] for event in error["events"] if event["kind"] == "receipt"] == ["外部渠道明确未接受"]
        assert [peer["delivery_status"] for peer in error["contacts"]] == ["failed_before_accept", "idle", "idle"]
        assert [e["contact"] for e in service.store.events(ready["id"]) if e["kind"] == "receipt"] == [0]
        assert all(not shim.keys(ref) for ref in OTHERS)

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
        for command in ("owner_send", "owner_interject"):
            for override in ({"recipient_ref": None}, {"recipient_ref": OTHERS[0]}, {"expected_revision": -1}):
                fields = {"recipient_ref": BINDING["binding_ref"], "expected_revision": taken["revision"], **override}
                with pytest.raises(DelegatedChatRefused):
                    await act(service, taken, command, text="我来说一句", **fields)
        assert len(shim.sent) == 1
        sent = await act(service, taken, "owner_send", text="我来说一句", recipient_ref=BINDING["binding_ref"],
                         expected_revision=taken["revision"])
        assert sent["phase"] == "taken"
        assert shim.sent[-1]["binding_ref"] == BINDING["binding_ref"] and len(shim.sent) == 2
        assert [shim.texts(ref) for ref in OTHERS] == [[], []]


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


async def test_legacy_multicast_approval_is_quarantined_on_restart(runtime):
    running, clock, shim, driver, _ = runtime
    shim.caps.update(auto_start_cursor=True, auto_reply_cursor=True, send_idempotency=True)
    async with running() as service:
        with pytest.raises(DelegatedChatError):
            await create(service, mode="full_auto")
        ready = await phase(service, await create(service, mode="auto"), "ready")
        assert not ready["can_authorize_automatic"]
        with pytest.raises(DelegatedChatConflict):
            await act(service, ready, "authorize_automatic", expected_revision=ready["revision"])
        await act(service, ready, "start", **draft_fields(ready))
        with service.store.transaction():
            legacy = service.store.get(ready["id"])
            del legacy["recipient"], legacy["queued"]
            for item in (legacy["draft"], legacy["approval"]):
                for key in ("contact", "instance_id", "recipient_ref"):
                    del item[key]
            legacy["approval"]["contact_cursors"] = [0, 0]
            legacy["public_history"] = [{"text": "mixed"}]
            service.store.save(legacy)
    async with running() as service:
        taken = await phase(service, ready, "taken")
        assert "重新创建" in taken["pause_reason"] and not taken["can_owner_send"]
        for action in ("resume", "owner_send", "owner_interject", "regenerate", "approve", "preview"):
            with pytest.raises(DelegatedChatConflict):
                await act(service, taken, action, text="unsafe")
        await shim.event(OTHERS[0], message(OTHERS[0], 1, "B"))
        clock.advance(5)
        await act(service, taken, "end")
        assert not shim.sent and len(driver.calls) == 1


async def test_restart_queued_drafts_reconfirm_and_takeover_cannot_switch_recipient(runtime):
    running, clock, shim, driver, _ = runtime
    shim.caps.update(requires_confirmation=True)
    async with running() as service:
        ready = await phase(service, await create(service, profile={"samples": "primary-only"}), "ready")
        await shim.event(OTHERS[0], message(OTHERS[0], 1, "private-B"))
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        review = await phase(service, ready, "review")
        await shim.event(OTHERS[1], message(OTHERS[1], 1, "private-C"))
        with pytest.raises(DelegatedChatConflict):
            await act(service, review, "preview", trial="试说", profile=review["profile"])
        assert not driver.previews
        await act(service, review, "preview", trial="试说")
        assert driver.previews[-1][2]["samples"] == ""
        seq = incoming(review, 1)[0]["seq"]
        assert public_source(review, seq)["contact"] == PEERS[OTHERS[0]]
        for index in (None, -1, 3, True):
            event = dict(incoming(review, 1)[0], contact=index)
            assert public_source(dict(review, events=[event]), seq) is None
    async with running() as service:
        review = await phase(service, ready, "review")
        taken = await act(service, review, "take_over")
        assert not taken["can_owner_send"]
        for action in ("owner_send", "owner_interject"):
            with pytest.raises(DelegatedChatRefused):
                await act(service, taken, action, text="private-B", expected_revision=taken["revision"],
                          recipient_ref=BINDING["binding_ref"])
        assert len(shim.sent) == 1
        await act(service, taken, "resume")
        fresh = await phase(service, ready, "review")
        assert fresh["draft"]["recipient_ref"] == OTHERS[0]
        with pytest.raises(DelegatedChatConflict):
            await act(service, review, "approve", **draft_fields(review))
        edited = await act(service, fresh, "edit", **(draft_fields(fresh) | {"text": "only-B"}))
        with pytest.raises(DelegatedChatConflict):
            await act(service, fresh, "approve", **draft_fields(fresh))
        await act(service, edited, "approve", **draft_fields(edited))
        clock.advance(2)
        next_draft = await phase(service, ready, "review")
        assert next_draft["draft"]["recipient_ref"] == OTHERS[1]
        assert shim.texts(OTHERS[0]) == ["only-B"] and shim.sent[-1]["approved_cursor"] == 1
        assert shim.texts(OTHERS[1]) == [] and shim.texts(BINDING["binding_ref"]) == ["首句"]
        assert "private-B" not in str(driver.calls[-1]) and "primary-only" not in str(driver.calls[-1])


async def test_wait_advances_queue_and_unknown_never_retries_across_restart(runtime):
    running, clock, shim, driver, _ = runtime
    shim.caps.update(send_idempotency=True, auto_reply_cursor=True)

    async def answer(context, refresh, emit):
        if context["binding_ref"] == OTHERS[0]:
            return candidate(await refresh(), action="wait", facts=["private-B"])
        return candidate(await refresh())

    async def unknown(params):
        return {"state": "unknown"}

    driver.runner = answer
    async with running() as service:
        ready = await phase(service, await create(service, mode="auto"), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        shim.submit = unknown
        for ref, text in zip(OTHERS, ("private-B", "private-C"), strict=True):
            await shim.event(ref, message(ref, 1, text))
        clock.advance(2)
        current = await phase(service, ready, "unknown")
        assert "private-B" not in str(driver.calls[-1])
        assert shim.sent[-1]["binding_ref"] == OTHERS[1] and shim.sent[-1]["auto_reply_cursor"] == 1
        key = current["contacts"][2]["pending_delivery"]["send_key"]
        await shim.event(OTHERS[0], {"name": "send.receipt", "cursor": 2, "event_id": "wrong",
                                     "data": {"state": "accepted", "send_key": key}})
        assert (await service.get(ready["id"], **OWNER))["phase"] == "unknown"
    async with running() as service:
        async def synced():
            state = service.store.get(ready["id"])
            return state["sync"] == "ready" and service._contacts_settled(state)

        await until(synced)
        clock.advance(3)
        await service._recover_delivery(service.store.get(ready["id"]))
        assert [len(shim.keys(ref)) for ref in PEERS] == [1, 0, 1]
        assert (await service.get(ready["id"], **OWNER))["phase"] == "unknown"


async def test_owner_tool_never_attributes_all_recent_messages_to_primary(runtime, monkeypatch):
    from ginno_runtime.delegated_chat import owner_tool

    running, clock, shim, _, _ = runtime
    async with running() as service:
        monkeypatch.setattr(owner_tool, "service", lambda: service)
        monkeypatch.setattr(owner_tool, "owner_identity", lambda *_: "host")
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        for ref in PEERS:
            await shim.event(ref, message(ref, 1, f"only-{ref}"))
        read = next(tool for tool in owner_tool.build_owner_tools(**OWNER) if tool.name == "read_delegated_chat")
        config = {"configurable": {"thread_id": OWNER["session_id"], "turn_id": "reader", "delegated_chat_owner_turn": True}}
        assert "only-" not in await read.ainvoke({"mandate_id": ready["id"]}, config=config)
        for ref, name in PEERS.items():
            result = await read.ainvoke({"contact": name}, config=config)
            assert [key for key in PEERS if f"only-{key}" in result] == [ref]


async def test_multipart_reconfirmation_keeps_recipient_even_with_another_sender_waiting(runtime):
    running, clock, shim, driver, _ = runtime
    parts = ["B-only-1", "B-only-2"]

    async def reply(context, refresh, emit):
        if context["binding_ref"] == OTHERS[0]:
            return candidate(await refresh(), parts=parts)
        return candidate(await refresh())

    async def submit(params):
        return {"state": "unknown" if params["text"] == parts[0] else "accepted"}

    driver.runner, shim.submit = reply, submit
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        await shim.event(OTHERS[0], message(OTHERS[0], 1, "B-only"))
        draft = await phase(service, ready, "review")
        await act(service, draft, "approve", parts=parts, **draft_fields(draft))
        clock.advance(2)
        unknown = await phase(service, ready, "unknown")
        await shim.event(OTHERS[1], message(OTHERS[1], 1, "C-only"))
        remaining = await act(service, unknown, "verify_delivery", verification="sent", recipient_ref=OTHERS[0],
                              send_key=shim.keys(OTHERS[0])[0], expected_revision=unknown["revision"])
        assert remaining["draft"]["text"] == parts[1] and remaining["draft"]["recipient_ref"] == OTHERS[0]
        with pytest.raises(DelegatedChatConflict):
            await act(service, remaining, "approve", key="wrong", **(draft_fields(remaining) | {"recipient_ref": OTHERS[1]}))
        with pytest.raises(DelegatedChatConflict):
            await act(service, remaining, "approve", **draft_fields(remaining))  # old request id
        assert shim.texts(OTHERS[0]) == parts[:1]
        await act(service, remaining, "approve", key="confirm-rest", **draft_fields(remaining))
        clock.advance(2)
        review = await phase(service, ready, "review")
        assert review["draft"]["recipient_ref"] == OTHERS[1] and "B-only" not in str(driver.calls[-1])
        assert shim.texts(OTHERS[0]) == parts and not shim.texts(OTHERS[1])


@pytest.mark.parametrize("multi", [False, True])
async def test_editing_reviewed_parts_to_one_never_approves_a_send(runtime, multi):
    running, clock, shim, driver, _ = runtime
    target_ref = OTHERS[0] if multi else BINDING["binding_ref"]

    async def reply(context, refresh, emit):
        current = await refresh()
        return candidate(current, parts=["one", "two"]) if current["records"] else candidate(current)

    driver.runner = reply
    async with running() as service:
        ready = await phase(service, await create(service, mode="auto", **({} if multi else {"contacts": None})), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        await shim.event(target_ref, message(target_ref, 1, "incoming"))
        original = await phase(service, ready, "review")
        assert original["draft"]["parts"] == ["one", "two"]
        before = list(shim.sent)
        if multi:
            for command in ("edit", "guide"):
                for peer in (None, OTHERS[1]):
                    with pytest.raises(DelegatedChatConflict):
                        await act(service, original, command, key=f"bad-{command}-{peer}",
                                  **(single_fields(original) | {"text": "wrong peer", "recipient_ref": peer}))
            assert not service.store.get(ready["id"])["contacts"][0].get("guidance")
        saved = await act(service, original, "edit", **(draft_fields(original) | {"text": "edited"}))
        clock.advance(5)
        for _ in range(10):
            await asyncio.sleep(0)
        assert shim.sent == before
        assert saved["phase"] == "review" and not saved["draft"].get("parts")
        assert not saved["draft"]["approved"] and saved["draft"]["id"] != original["draft"]["id"]
        with pytest.raises(DelegatedChatConflict):
            await act(service, original, "approve", key="old-approval", parts=["one", "two"], **draft_fields(original))
        with pytest.raises(DelegatedChatConflict):
            await act(service, saved, "approve", key="wrong-peer", **(draft_fields(saved) | {"recipient_ref": OTHERS[1]}))
        assert shim.sent == before
        await act(service, saved, "approve", **draft_fields(saved))
        clock.advance(2)
        await phase(service, ready, "waiting")
        assert len(shim.sent) == len(before) + 1
        assert (shim.sent[-1]["binding_ref"], shim.sent[-1]["text"]) == (target_ref, "edited")


async def test_closed_legacy_copies_verify_independently_and_reject_stale_windows(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        mid = ready["id"]
        with service.store.transaction():
            state = service.store.get(mid)
            del state["recipient"], state["queued"]
            original = service.store.delivery(shim.sent[0]["send_key"])
            original.pop("recipient")
            for i, peer in enumerate(state["contacts"], 1):
                key = f"copy-{i}"
                service.store.add_delivery(dict(original, send_key=key, contact=i, binding_ref=peer["binding_ref"],
                                                text=f"exact {i}", state="unknown", remote_id=None))
                peer.update(active_send=key, send_unknown=True)
                service.store.event(mid, "receipt", "旧回执", send_key=key, status="unknown")
            service.store.save(state)
        ended = await act(service, ready, "end")
        assert [p["pending_delivery"] for p in ended["contacts"]] == [None, {"send_key": "copy-1", "text": "exact 1"},
                                                                     {"send_key": "copy-2", "text": "exact 2"}]
        assert [e["contact"] for e in ended["events"] if e["text"] == "旧回执"] == [1, 2]
        assert (await service.inbox("project"))["items"][0]["bucket"] == "action"
        first = dict(expected_revision=ended["revision"], send_key="copy-1", recipient_ref=OTHERS[0], verification="sent")
        second = dict(first, send_key="copy-2", recipient_ref=OTHERS[1], verification="not_sent")
        for i, change in enumerate(({"send_key": "copy-2"}, {"recipient_ref": None}, {"recipient_ref": OTHERS[1]})):
            with pytest.raises(DelegatedChatConflict):
                await act(service, ended, "verify_delivery", f"wrong-{i}", **(first | change))
        one = await act(service, ended, "verify_delivery", "one", **first)
        assert one["contacts"][2]["pending_delivery"] and one["revision"] > ended["revision"]
        with pytest.raises(DelegatedChatConflict):
            await act(service, ended, "verify_delivery", "stale", **second)
        final = await act(service, one, "verify_delivery", "two", **dict(second, expected_revision=one["revision"]))
        assert [p["delivery_status"] for p in final["contacts"]] == ["accepted", "owner_verified_sent", "owner_verified_not_sent"]
        assert [(e["contact"], e["status"]) for e in final["events"] if e["kind"] == "delivery_verified"] == [
            (1, "sent"), (2, "not_sent")]
        assert (await service.inbox("project"))["items"][0]["bucket"] == "done"
        assert len(shim.sent) == 1


async def test_secondary_rejection_is_not_attributed_to_successful_primary(runtime):
    running, clock, shim, _, _ = runtime

    async def reject(params):
        assert params["binding_ref"] == OTHERS[0]
        return {"state": "failed_before_accept"}

    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        shim.submit = reject
        await shim.event(OTHERS[0], message(OTHERS[0], 1, "第二位来信"))
        draft = await phase(service, ready, "review")
        await act(service, draft, "approve", **draft_fields(draft))
        clock.advance(2)
        error = await phase(service, ready, "error")
        assert [row["delivery_status"] for row in error["contacts"]] == ["accepted", "failed_before_accept", "idle"]
        assert [(e["contact"], e["send_key"]) for e in service.store.events(ready["id"])
                if e["kind"] == "receipt"] == [(1, shim.sent[1]["send_key"])]
        assert len(shim.sent) == 2
