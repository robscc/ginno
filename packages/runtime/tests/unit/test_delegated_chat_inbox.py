"""P1 backend contract: cross-session inbox, event timestamps and the derived progress card."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager

import pytest

from ginno_runtime.delegated_chat import DelegatedChatService
from ginno_runtime.delegated_chat.coordinator import _iso

from test_delegated_chat_coordinator import (  # noqa: F401
    BINDING, OWNER, Clock, Driver, Shim, create, draft_fields, message, opened,
)

pytestmark = pytest.mark.unit
REFS = ["account:chat", "account:chat-2", "account:chat-3", "account:chat-4"]


class _AnyBindingShim(Shim):
    """Serves several bindings of one instance so several mandates can coexist in one ledger."""

    async def list_bindings(self):
        return [dict(BINDING, binding_ref=ref, account_label="账号", peer_label="王宁", capabilities=dict(self.caps))
                for ref in REFS]

    def capabilities(self, instance):
        return self.caps

    async def request(self, instance, method, params):
        self.requests.append((method, params))
        if method == "sync.head":
            return {"cursor": self.head}
        if method == "sync.open":
            if self.auto_ready:
                await self.event({"binding_ref": params["binding_ref"], "name": "sync.ready",
                                  "data": {"through": self.head}})
            return {"head": self.head}
        if method == "sync.ack":
            return {"acked": params["cursor"]}
        if method == "send.submit":
            self.sent.append(params)
            if self.submit:
                return await self.submit(params)
            return {"state": "accepted", "remote_id": f"remote:{len(self.sent)}"}
        return self.lookup

    async def event(self, frame, instance=BINDING["instance_id"]):
        await self.service.on_shim_event(instance, {"binding_ref": BINDING["binding_ref"], **frame})


@pytest.fixture
def any_runtime(tmp_path):
    clock, shim, driver = Clock(), _AnyBindingShim(), Driver()

    def _run(**options):
        return DelegatedChatService(tmp_path / "delegate.sqlite3", shim, driver, clock=clock, **options)

    @asynccontextmanager
    async def running(**options):
        service = _run(**options)
        shim.service = service
        async with service.lifespan():
            yield service

    return running, clock, shim, driver, _run


async def _phase(service, snapshot, name, session_id="owner"):
    async def check():
        current = await service.get(snapshot["id"], project_slug=OWNER["project_slug"], session_id=session_id)
        return current if current["phase"] == name else None
    for _ in range(100):
        if value := await check():
            return value
        await asyncio.sleep(0)
    pytest.fail("background work did not reach the expected state")


def _steps(snapshot):
    return {step["key"]: step["state"] for step in snapshot["progress"]["steps"]}


async def _act(service, snapshot, action, session_id="owner", **fields):
    return await service.action(snapshot["id"], **{**OWNER, "session_id": session_id}, request_id=action,
                                action=action, **fields)


async def _start(service, snapshot, session_id="owner"):
    ready = await _phase(service, snapshot, "ready", session_id)
    started = await _act(service, ready, "start", session_id, **draft_fields(ready))
    clock = service.clock
    clock.advance(2)  # past the quiet period so the opening message is dispatched
    return started


def _new(session_id, ref, request_id, **fields):
    return {**OWNER, "session_id": session_id, **BINDING, "binding_ref": ref, "request_id": request_id, **fields}


async def test_inbox_spans_sessions_and_classifies_each_mandate(any_runtime):
    running, clock, shim, driver, _ = any_runtime
    async with running() as service:
        review = await create(service)  # session owner: the opening draft waits for the owner
        created = _iso(clock.time)
        ready = await _phase(service, review, "ready")
        waiting = await _start(service, await create(service, **_new("owner-2", REFS[1], "create-2", goal="约周六", mode="auto")),
                               "owner-2")
        ended = await _start(service, await create(service, **_new("owner-3", REFS[2], "create-3")), "owner-3")
        ended = await _act(service, ended, "end", "owner-3")
        foreign = await create(service, **{**_new("owner", REFS[3], "create-4"), "project_slug": "other-project"})
        clock.advance(5)
        await shim.event(message(1, "周六方便吗？") | {"binding_ref": REFS[1]})
        clock.advance(5)
        waiting = await _phase(service, waiting, "waiting", "owner-2")

        inbox = await service.inbox("project")
        by_id = {item["id"]: item for item in inbox["items"]}
        assert set(by_id) == {ready["id"], waiting["id"], ended["id"]} and foreign["id"] not in by_id
        assert inbox["hidden"] == 0

        first = by_id[ready["id"]]
        assert first == {
            "id": ready["id"], "session_id": "owner", "instance_id": "shim", "account_label": "账号",
            "peer_label": "王宁", "goal": "确认评审", "phase": "ready", "bucket": "action",
            "needs_action": ["confirm_opening"], "has_pending_decision": False, "pending_delivery": None,
            "last_message": None, "summary": None, "created_at": created, "degraded": False,
        }
        second = by_id[waiting["id"]]
        assert (second["session_id"], second["goal"], second["bucket"], second["needs_action"]) == (
            "owner-2", "约周六", "active", [])
        assert second["phase"] == "waiting"
        assert second["last_message"]["author"] == "delegate" and second["last_message"]["text"] == "in:1"
        assert second["last_message"]["at"] > created
        done = by_id[ended["id"]]
        assert (done["phase"], done["bucket"], done["summary"]) == ("finished", "done", ended["summary"])
        assert inbox["items"][0]["id"] == waiting["id"]  # most recent message first

        for bucket, expected in (("action", {ready["id"]}), ("active", {waiting["id"]}), ("done", {ended["id"]})):
            assert {item["id"] for item in (await service.inbox("project", bucket=bucket))["items"]} == expected
        assert [item["id"] for item in (await service.inbox("other-project"))["items"]] == [foreign["id"]]


async def test_inbox_hides_mandates_whose_owner_cannot_be_verified_and_keeps_serving(any_runtime):
    running, clock, shim, driver, _ = any_runtime
    identities = {"owner": ("t1", None), "owner-2": ("t2", None), "owner-3": ("t3", None)}

    def identity(slug, sid):
        value = identities.get(sid)
        if value == "unreadable":
            raise OSError("permission denied")
        return value

    async with running(owner_identity=identity) as service:
        first = await create(service)
        second = await create(service, **_new("owner-2", REFS[1], "create-2"))
        third = await create(service, **_new("owner-3", REFS[2], "create-3"))
        identities.update({"owner-2": None, "owner-3": "unreadable"})  # deleted session / unreadable index
        clock.advance(1)
        inbox = await service.inbox("project")
        assert [item["id"] for item in inbox["items"]] == [first["id"]]
        assert inbox["hidden"] == 2 and second["id"] != third["id"]
        with pytest.raises(Exception):  # the single-mandate path still refuses; the inbox only hides
            await service.get(second["id"], "project", "owner-2")


async def test_inbox_entry_degrades_when_its_events_cannot_be_read(any_runtime, monkeypatch):
    running, clock, shim, driver, _ = any_runtime
    async with running() as service:
        first = await _phase(service, await _start(service, await create(service)), "waiting")
        second = await _phase(service, await _start(service, await create(service, **_new("owner-2", REFS[1], "create-2")),
                                                   "owner-2"), "waiting", "owner-2")
        broken = service.store.events

        def events(mandate, after=0):
            if mandate == first["id"]:
                raise sqlite3.OperationalError("disk I/O error")
            return broken(mandate, after)

        monkeypatch.setattr(service.store, "events", events)
        inbox = await service.inbox("project")
        by_id = {item["id"]: item for item in inbox["items"]}
        assert set(by_id) == {first["id"], second["id"]}
        degraded = by_id[first["id"]]
        assert degraded["degraded"] is True and degraded["last_message"] is None
        assert degraded["phase"] == "waiting" and degraded["bucket"] == "active" and degraded["needs_action"] == []
        assert by_id[second["id"]]["degraded"] is False and by_id[second["id"]]["last_message"]["text"] == "首句"
        # A broken stored row is skipped instead of failing the list.
        with sqlite3.connect(service.store.path) as db:
            db.execute("INSERT INTO mandates VALUES ('corrupt', 'project', 'owner', 'shim', 'account:chat-x', 0, 'not json')")
        assert {item["id"] for item in (await service.inbox("project"))["items"]} == set(by_id)


async def test_events_carry_the_write_time_and_legacy_rows_stay_null(any_runtime):
    running, clock, shim, driver, _ = any_runtime
    async with running() as service:
        ready = await _phase(service, await create(service), "ready")
        created = clock.time
        clock.advance(3)
        await _start(service, ready)
        events = (await service.get(ready["id"], **OWNER))["events"]
        assert events and events[0]["at"] == _iso(created)
        assert all(event["at"].endswith("+00:00") and _iso(created) <= event["at"] <= _iso(clock.time) for event in events)
        assert all(event["at"].endswith("+00:00") for event in events)
        # A row persisted by an older coordinator has no `at`; it must surface as null, never invented.
        with sqlite3.connect(service.store.path) as db:
            db.execute("INSERT INTO events(mandate, value) VALUES (?, ?)",
                       (ready["id"], json.dumps({"kind": "incoming", "text": "旧记录"})))
        legacy = [event for event in (await service.get(ready["id"], **OWNER))["events"] if event["text"] == "旧记录"]
        assert legacy == [{"seq": events[-1]["seq"] + 1, "kind": "incoming", "text": "旧记录"}]
        assert legacy[0].get("at") is None
        assert (await service.get(ready["id"], **OWNER))["created_at"] == _iso(created)


async def test_inbox_flags_send_verification_and_pending_decision(any_runtime):
    running, clock, shim, driver, _ = any_runtime
    async with running() as service:
        mandate = await opened(any_runtime, service, "auto")
        await _act(service, mandate, "take_over")
        shim.submit = lambda params: asyncio.sleep(0, result={"state": "unknown"})
        unknown = await _act(service, mandate, "owner_send", text="在吗")
        assert unknown["phase"] == "taken" and unknown["pending_delivery"]  # paused wins the phase
        entry = next(item for item in (await service.inbox("project"))["items"] if item["id"] == mandate["id"])
        assert entry["bucket"] == "action" and entry["needs_action"] == ["verify_send"]
        assert entry["phase"] == "taken" and entry["pending_delivery"] == unknown["pending_delivery"]
        assert entry["last_message"]["author"] == "delegate" and entry["last_message"]["text"] == "首句"

        other = await _start(service, await create(service, **_new("owner-2", REFS[1], "create-2", mode="auto")), "owner-2")
        driver.runner = _asking()
        await shim.event(message(1, "周六上午方便吗？") | {"binding_ref": REFS[1]})
        clock.advance(5)
        decision = await _phase(service, other, "decision", "owner-2")
        assert decision["pending_decision"]["source"] == "delegate"
        entry = next(item for item in (await service.inbox("project"))["items"] if item["id"] == other["id"])
        assert entry["has_pending_decision"] is True and entry["bucket"] == "action"
        assert entry["needs_action"] == ["decision"] and entry["phase"] == "decision"


def _asking(question="可以改到周六吗？"):
    async def turn(context, refresh, emit):
        snapshot = await refresh()
        return {"action": "ask_owner", "question": question, "evidence": [r["event_id"] for r in snapshot["records"]],
                "covered_ids": [r["event_id"] for r in snapshot["records"]], "covered_revision": snapshot["revision"]}
    return turn


@pytest.mark.parametrize("stage", ["ready", "waiting", "decision", "decided", "finished", "taken_back", "verify_send"])
async def test_progress_follows_the_mandate_stage(any_runtime, stage):
    running, clock, shim, driver, _ = any_runtime
    async with running() as service:
        mandate = await create(service, mode="auto")
        ready = await _phase(service, mandate, "ready")
        if stage == "ready":
            snapshot = ready
        else:
            await _start(service, ready)
            snapshot = await _phase(service, ready, "waiting")
            if stage in ("decision", "decided"):
                driver.runner = _asking()
                await shim.event(message(1, "周六上午方便吗？"))
                clock.advance(5)
                snapshot = await _phase(service, ready, "decision")
                if stage == "decided":
                    driver.runner = None
                    snapshot = await _act(service, snapshot, "owner_decide",
                                          decision_id=snapshot["pending_decision"]["id"], text="按周五")
            elif stage == "finished":
                snapshot = await _act(service, snapshot, "end")
            elif stage in ("taken_back", "verify_send"):
                snapshot = await _act(service, snapshot, "take_over")
                if stage == "verify_send":
                    shim.submit = lambda params: asyncio.sleep(0, result={"state": "unknown"})
                    snapshot = await _act(service, snapshot, "owner_send", text="在吗")
                    assert snapshot["pending_delivery"]
        expected = {
            "ready": {"open": "todo", "finish": "todo"},
            "waiting": {"open": "done", "finish": "todo"},
            "decision": {"open": "done", "peer_reply": "done", "decision": "blocked", "finish": "todo"},
            "decided": {"open": "done", "peer_reply": "done", "decision": "done", "finish": "todo"},
            "finished": {"open": "done", "finish": "done"},
            "taken_back": {"open": "done", "finish": "blocked"},
            "verify_send": {"open": "done", "finish": "blocked"},
        }[stage]
        assert _steps(snapshot) == expected
        assert snapshot["progress"]["latest_reply"] == (None if stage == "ready" else "首句")
        assert set(snapshot["progress"]) == {"steps", "latest_reply"}
        assert all(set(step) == {"key", "state"} for step in snapshot["progress"]["steps"])
        assert "progress" not in service.store.get(mandate["id"])  # derived only, never persisted
