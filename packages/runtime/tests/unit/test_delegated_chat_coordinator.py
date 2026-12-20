import asyncio
from contextlib import asynccontextmanager

import pytest

from ginno_runtime.delegated_chat import (
    DelegatedChatConflict,
    DelegatedChatError,
    DelegatedChatNotFound,
    DelegatedChatService,
)

pytestmark = pytest.mark.unit
OWNER = {"project_slug": "project", "session_id": "owner"}
BINDING = {"instance_id": "shim", "binding_ref": "account:chat"}


class Clock:
    def __init__(self):
        self.time = 100.0
        self.sleepers = {}

    def now(self):
        return self.time

    async def sleep(self, seconds):
        if seconds <= 0:
            return
        waiter = asyncio.get_running_loop().create_future()
        self.sleepers[waiter] = self.time + seconds
        try:
            await waiter
        finally:
            self.sleepers.pop(waiter)

    def advance(self, seconds):
        self.time += seconds
        for waiter, deadline in self.sleepers.items():
            if deadline <= self.time and not waiter.done():
                waiter.set_result(None)


class Shim:
    def __init__(self):
        self.requests = []
        self.sent = []
        self.caps = {"replay": True, "typing": True}
        self.head = 0
        self.replay = []
        self.submit = None
        self.lookup = {"state": "unknown"}
        self.auto_ready = True

    async def start(self):
        pass

    async def close(self):
        pass

    async def list_bindings(self):
        return [dict(BINDING, account_label="账号", peer_label="王宁", capabilities=dict(self.caps))]

    def capabilities(self, instance):
        assert instance == BINDING["instance_id"]
        return self.caps

    async def request(self, instance, method, params):
        assert instance == BINDING["instance_id"]
        assert params["binding_ref"] == BINDING["binding_ref"]
        assert not self.service.store.db.in_transaction
        self.requests.append((method, params))
        if method == "sync.head":
            return {"cursor": self.head}
        if method == "sync.open":
            for frame in self.replay:
                if frame["cursor"] > params["after"]:
                    await self.event(frame)
            if self.auto_ready:
                await self.event({"name": "sync.ready", "data": {"through": self.head}})
            return {"head": self.head}
        if method == "sync.ack":
            state = self.service.store.bound(instance, params["binding_ref"])
            assert state["cursor"] == params["cursor"]
            return {"acked": params["cursor"]}
        if method == "send.submit":
            self.sent.append(params)
            if self.submit:
                return await self.submit(params)
            return {"state": "accepted", "remote_id": f"remote:{len(self.sent)}"}
        assert method == "send.lookup"
        return self.lookup

    async def event(self, frame, instance=BINDING["instance_id"]):
        if "cursor" in frame and instance == BINDING["instance_id"]:
            self.head = max(self.head, frame["cursor"])
        await self.service.on_shim_event(instance, {"binding_ref": BINDING["binding_ref"], **frame})


def message(cursor, text, *, author="peer", **details):
    return {"name": "message", "event_id": f"in:{cursor}", "cursor": cursor,
            "data": {"author": author, "text": text, **details}}


def candidate(context, text=None, **fields):
    ids = [record["event_id"] for record in context["records"]]
    return {"action": "reply", "text": text or " + ".join(ids) or "首句", "evidence": ids,
            "covered_ids": ids, "covered_revision": context["revision"], **fields}


class Driver:
    def __init__(self):
        self.calls = []
        self.previews = []
        self.distills = []
        self.runner = None

    async def run(self, context, refresh, emit):
        self.calls.append(context)
        if self.runner:
            return await self.runner(context, refresh, emit)
        return candidate(await refresh())

    async def preview(self, context, trial, profile):
        self.previews.append((context, trial, profile))
        return "试说"

    async def distill(self, samples):
        self.distills.append(samples)
        return "提炼"


@pytest.fixture
def runtime(tmp_path):
    clock, shim, driver, events = Clock(), Shim(), Driver(), []

    @asynccontextmanager
    async def running(**options):
        service = DelegatedChatService(tmp_path / "delegate.sqlite3", shim, driver, clock=clock,
                                       on_owner_event=events.append, **options)
        shim.service = service
        async with service.lifespan():
            yield service

    return running, clock, shim, driver, events


async def until(check):
    for _ in range(100):
        if value := await check():
            return value
        await asyncio.sleep(0)
    pytest.fail("background work did not reach the expected state")


async def phase(service, snapshot, name):
    async def check():
        current = await service.get(snapshot["id"], **OWNER)
        return current if current["phase"] == name else None
    return await until(check)


async def create(service, **overrides):
    fields = dict(OWNER, **BINDING, request_id="create", goal="确认评审", scope="只谈时间和地点")
    return await service.create(**(fields | overrides))


async def act(service, snapshot, action, key=None, **fields):
    return await service.action(snapshot["id"], **OWNER, request_id=key or action, action=action, **fields)


def draft_fields(snapshot):
    return {"expected_revision": snapshot["revision"], "draft_id": snapshot["draft"]["id"],
            "text": snapshot["draft"]["text"]}


async def test_create_opening_draft_requires_explicit_start(runtime):
    running, clock, shim, driver, events = runtime
    async with running() as service:
        opening = await create(service, mode="auto")
        ready = await phase(service, opening, "ready")
        assert [method for method, _ in shim.requests] == ["sync.head", "sync.open"]
        assert len(driver.calls) == 1
        assert driver.calls[0]["records"] == []
        assert driver.calls[0]["opening"] is True
        clock.advance(10)
        assert shim.sent == []
        await act(service, ready, "start", **draft_fields(ready))
        waiting = await phase(service, ready, "waiting")
        assert [item["text"] for item in shim.sent] == ["首句"]
        assert [item["text"] for item in waiting["events"] if item["kind"] == "outgoing"] == ["首句"]
        assert events and all(item == {**OWNER, "type": "delegated_chat.updated",
                                       "mandate_id": opening["id"]} for item in events)


@pytest.mark.parametrize("second_result", ["accepted", "unknown", "late_receipt", "failed_before_accept"])
async def test_multipart_approval_sends_each_exact_message_and_pauses_on_uncertainty(runtime, second_result):
    from ginno_runtime.delegated_chat.coordinator import DelegatedBindingInUse

    running, clock, shim, driver, _ = runtime
    shim.caps.update(requires_confirmation=True, send_idempotency=True)
    parts = ["对了，想确认下", "周五下午四点评审", "你方便吗？"]

    async def draft(context, refresh, emit):
        return candidate(await refresh(), parts=parts)

    async def submit(params):
        assert params["approved_cursor"] == shim.head
        status = second_result if len(shim.sent) == 2 else "accepted"
        result = {"state": "unknown" if status == "late_receipt" else status}
        if status == "accepted":
            result["remote_id"] = f"remote:{len(shim.sent)}"
            await shim.event({"name": "send.receipt", "cursor": shim.head + 1,
                              "event_id": f"sent:{len(shim.sent)}", "data": {**result, "send_key": params["send_key"]}})
        return result

    driver.runner, shim.submit = draft, submit
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        assert ready["draft"]["parts"] == parts and not shim.sent
        with pytest.raises(DelegatedChatConflict, match="approved text differs"):
            await act(service, ready, "start", "wrong-split", **draft_fields(ready), parts=list(reversed(parts)))
        await act(service, ready, "start", **draft_fields(ready), parts=parts)
        clock.advance(2)

        async def advanced_to(count):
            state = await service.get(ready["id"], **OWNER)
            return state if (state["draft"] or {}).get("sent_parts") == count else None

        await until(lambda: advanced_to(1))
        assert [item["text"] for item in shim.sent] == parts[:1]
        clock.advance(2)
        if second_result == "unknown":
            current = await phase(service, ready, "unknown")
            with pytest.raises(DelegatedBindingInUse) as conflict:
                await create(service, session_id="next-owner", request_id="rebind")
            assert conflict.value.replace_token is None
            clock.advance(10)
            assert [item["text"] for item in shim.sent] == parts[:2]
            current = await act(service, current, "verify_delivery", expected_revision=current["revision"],
                                send_key=current["pending_delivery"]["send_key"], verification="sent")
            assert current["phase"] == "review" and current["draft"]["text"] == parts[2]
        elif second_result == "failed_before_accept":
            review = await phase(service, ready, "review")
            assert review["draft"]["parts"] == parts[1:] and not review["draft"]["approved"]
            assert [item["text"] for item in shim.sent] == parts[:2]
        else:
            if second_result == "late_receipt":
                await phase(service, ready, "unknown")
                assert len(shim.sent) == 2
                await shim.event({"name": "send.receipt", "cursor": shim.head + 1, "event_id": "late:2",
                                  "data": {"state": "accepted", "send_key": shim.sent[1]["send_key"],
                                           "remote_id": "remote:2"}})
            await until(lambda: advanced_to(2))
            clock.advance(2)
            finished = await phase(service, ready, "waiting")
            assert [row["text"] for row in finished["events"] if row["kind"] == "outgoing"] == parts
            assert [row["text"] for row in shim.sent] == parts
            assert len({row["send_key"] for row in shim.sent}) == 3


async def test_peer_message_revokes_the_rest_of_an_approved_series(runtime):
    running, clock, shim, driver, _ = runtime
    parts = ["第一条", "第二条"]

    async def draft(context, refresh, emit):
        return candidate(await refresh(), parts=parts)

    driver.runner = draft
    async with running() as service:
        ready = await phase(service, await create(service, mode="auto"), "ready")
        await act(service, ready, "start", **draft_fields(ready), parts=parts)
        clock.advance(2)

        async def first_sent():
            state = await service.get(ready["id"], **OWNER)
            return state if (state["draft"] or {}).get("sent_parts") == 1 else None

        await until(first_sent)
        await shim.event(message(1, "周五我没空。"))
        review = await phase(service, ready, "review")
        clock.advance(10)
        assert review["draft"]["id"] != ready["draft"]["id"] and not review["draft"]["approved"]
        assert [row["text"] for row in shim.sent] == parts[:1]


async def test_approved_draft_submits_when_quiet_period_ends_during_the_check(runtime, monkeypatch):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        ready = await phase(service, await create(service, mode="auto"), "ready")
        clock.advance(service.quiet_seconds - 0.25)
        original = service._can_submit

        def check_at_boundary(state, **options):
            eligible = original(state, **options)
            if state["started"] and clock.now() < service._quiet_at(state):
                assert not eligible
                clock.advance(0.25)
            return eligible

        monkeypatch.setattr(service, "_can_submit", check_at_boundary)
        await act(service, ready, "start", **draft_fields(ready))
        await phase(service, ready, "waiting")
        assert [sent["text"] for sent in shim.sent] == ["首句"]


async def opened(runtime, service, mode="review", **options):
    _, clock, _, _, _ = runtime
    ready = await phase(service, await create(service, mode=mode, **options), "ready")
    await act(service, ready, "start", **draft_fields(ready))
    clock.advance(2)
    return await phase(service, ready, "waiting")


async def test_required_confirmation_is_bound_to_each_dws_send_and_cursor(runtime):
    running, clock, shim, _, _ = runtime
    shim.caps["requires_confirmation"] = True
    async with running() as service:
        with pytest.raises(DelegatedChatError, match="逐条确认"):
            await create(service, mode="auto", request_id="auto")
        opening = await phase(service, await create(service), "ready")
        assert opening["requires_confirmation"] is True
        shim.caps.pop("requires_confirmation")
        assert (await service.get(opening["id"], **OWNER))["requires_confirmation"] is True
        with pytest.raises(DelegatedChatError, match="逐条确认"):
            await act(service, opening, "set_mode", mode="auto")
        assert not shim.sent
        await act(service, opening, "start", **draft_fields(opening))
        clock.advance(2)
        await phase(service, opening, "waiting")
        assert shim.sent[0]["approved_cursor"] == 0
        await shim.event(message(1, "还要确认地点"))
        draft = await phase(service, opening, "review")
        clock.advance(5)
        assert len(shim.sent) == 1
        await act(service, draft, "approve", **draft_fields(draft))
        await phase(service, opening, "waiting")
        assert [p["approved_cursor"] for p in shim.sent] == [0, 1]


async def test_live_confirmation_requirement_surfaces_review_on_an_automatic_mandate(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        opening = await opened(runtime, service, mode="auto")
        assert opening["requires_confirmation"] is False
        shim.caps["requires_confirmation"] = True
        await shim.event(message(1, "还要确认地点"))
        draft = await phase(service, opening, "review")
        assert draft["mode"] == "auto" and draft["requires_confirmation"] is True
        clock.advance(5)
        assert len(shim.sent) == 1
        await act(service, draft, "approve", **draft_fields(draft))
        await phase(service, opening, "waiting")
        assert shim.sent[1]["approved_cursor"] == 1


async def test_revoked_auto_opt_in_keeps_saved_mandate_in_review(runtime):
    running, clock, shim, _, _ = runtime
    shim.caps.update(requires_confirmation=True, auto_reply_cursor=True)
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")
        assert shim.sent[0]["approved_cursor"] == 0

    shim.caps.pop("auto_reply_cursor")
    async with running() as service:
        await phase(service, mandate, "waiting")
        await shim.event(message(1, "启用状态撤回后收到"))
        draft = await phase(service, mandate, "review")
        assert draft["requires_confirmation"] is True
        clock.advance(20)
        assert len(shim.sent) == 1
        await act(service, draft, "approve", **draft_fields(draft))
        await phase(service, mandate, "waiting")
        assert shim.sent[1]["approved_cursor"] == 1 and "auto_reply_cursor" not in shim.sent[1]


async def test_cursor_auto_needs_approved_opening_and_never_retries_unknown_reply(runtime):
    running, clock, shim, _, _ = runtime
    shim.caps.update(requires_confirmation=True, auto_reply_cursor=True, send_lookup=True, send_idempotency=True)
    async with running() as service:
        [binding] = await service.list_bindings()
        assert binding["capabilities"]["requires_confirmation"] is False
        opening = await phase(service, await create(service, mode="auto"), "ready")
        assert shim.sent == []
        await act(service, opening, "start", **draft_fields(opening))
        clock.advance(2)
        await phase(service, opening, "waiting")
        assert shim.sent[0]["approved_cursor"] == 0
        assert "auto_reply_cursor" not in shim.sent[0]

        async def unknown(_params):
            return {"state": "unknown"}

        shim.submit = unknown
        await shim.event(message(1, "请确认时间"))
        clock.advance(20)
        pending = await phase(service, opening, "unknown")
        assert len(shim.sent) == 2
        assert shim.sent[1]["auto_reply_cursor"] == 1
        assert "approved_cursor" not in shim.sent[1]
        key = pending["pending_delivery"]["send_key"]
        initial_epoch = service.store.delivery(key).get("lookup_epoch")

    async with running() as service:
        async def looked_up():
            return service.store.delivery(key).get("lookup_epoch") not in (None, initial_epoch)

        await until(looked_up)
        assert len(shim.sent) == 2
        assert not service.store.delivery(key)["retried"]


@pytest.mark.parametrize("mode", ["review", "auto"])
async def test_steer_then_append_replies_once_to_open_batch(runtime, mode):
    running, clock, shim, driver, _ = runtime
    queried, steered, release_tools, release_append = (asyncio.Event() for _ in range(4))
    seen = []

    async def turn(context, refresh, emit):
        if not queried.is_set():
            seen.append(await refresh())
            queried.set()
            await release_tools.wait()
            await emit("tool", "授权日程：服务端 16:00，竹厅")
            updated = await refresh()
            seen.append(updated)
            steered.set()
            return candidate(updated, "服务端 16:00")
        await release_append.wait()
        updated = await refresh()
        seen.append(updated)
        return candidate(updated, "服务端周五 16:00，在竹厅。")

    async with running() as service:
        mandate = await opened(runtime, service, mode)
        shim.sent.clear()
        driver.runner = turn
        await shim.event(message(1, "客户端几点？"))
        await queried.wait()
        await shim.event(message(2, "是服务端。"))
        release_tools.set()
        await steered.wait()
        previous = await phase(service, mandate, "review" if mode == "review" else "settling")
        if mode == "review":
            await act(service, previous, "approve", "early", **draft_fields(previous))
        await shim.event(message(3, "会议室在哪？"))
        assert shim.sent == []
        if mode == "review":
            with pytest.raises(DelegatedChatConflict):
                await act(service, previous, "approve", "stale", **draft_fields(previous))
            replay = await act(service, previous, "approve", "early", **draft_fields(previous))
            assert not replay["draft"]
        release_append.set()
        latest = await phase(service, mandate, "review" if mode == "review" else "settling")
        if mode == "review":
            await asyncio.gather(act(service, latest, "approve", "approved", **draft_fields(latest)),
                                 act(service, latest, "approve", "approved", **draft_fields(latest)),
                                 act(service, latest, "approve", "second-click", **draft_fields(latest)))
        clock.advance(2)
        done = await phase(service, mandate, "waiting")
        assert len(driver.calls) == 3
        assert [len(call["records"]) for call in seen] == [1, 2, 3]
        assert [record["text"] for record in seen[-1]["records"]] == ["客户端几点？", "是服务端。", "会议室在哪？"]
        assert seen[-1]["facts"] == ["授权日程：服务端 16:00，竹厅"]
        assert len({call["execution_id"] for call in driver.calls}) == 1
        assert [item["text"] for item in shim.sent] == ["服务端周五 16:00，在竹厅。"]
        outgoing = [item for item in done["events"] if item["kind"] == "outgoing"][-1]
        assert outgoing["ref_ids"] == ["in:1", "in:2", "in:3"]
        assert outgoing["send_key"] == shim.sent[0]["send_key"]
        deltas = [(event["kind"], event["ref_ids"]) for event in done["events"]
                  if event["kind"] in ("steering", "append")]
        assert deltas == [("steering", ["in:2"]), ("append", ["in:3"])]
        revoked = [event for event in done["events"] if event["kind"] == "draft_revoked"]
        assert [(event["draft_id"], event["reason"]) for event in revoked] == [(previous["draft"]["id"], "incoming")]
        assert outgoing["draft_id"] == latest["draft"]["id"]


async def test_late_steer_after_final_request_forces_one_append(runtime):
    running, clock, shim, driver, _ = runtime
    final_request, allow_finish = asyncio.Event(), asyncio.Event()

    async def turn(context, refresh, emit):
        snapshot = await refresh()
        if not final_request.is_set():
            final_request.set()
            await allow_finish.wait()
            return candidate(snapshot, "旧稿")
        return candidate(snapshot, "合并稿")

    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        driver.runner = turn
        await shim.event(message(1, "问题一"))
        await final_request.wait()
        await shim.event(message(2, "问题二"))
        await shim.event(message(3, "问题三"))
        clock.advance(10)
        assert len(shim.sent) == 1
        allow_finish.set()
        waiting = await phase(service, mandate, "waiting")
        assert [item["text"] for item in shim.sent] == ["首句", "合并稿"]
        assert [len(call["records"]) for call in driver.calls] == [0, 1, 3]
        assert waiting["events"][-1]["ref_ids"] == ["in:1", "in:2", "in:3"]


async def test_typing_extends_quiet_without_model_or_revision_change(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        typing = {"name": "typing", "data": {"active": True, "ttl_ms": 6000}}
        await shim.event(typing)
        clock.advance(1)
        await shim.event(typing)
        assert len(driver.calls) == 1
        await shim.event(message(1, "几点？"))
        awaiting = await phase(service, mandate, "settling")
        assert awaiting["wait_reason"] == "typing"
        clock.advance(1)
        await shim.event(typing)
        after_typing = await service.get(mandate["id"], **OWNER)
        assert after_typing["revision"] == awaiting["revision"]
        assert after_typing["draft"] == awaiting["draft"]
        clock.advance(7)
        await asyncio.sleep(0)
        assert len(shim.sent) == 1
        assert len(driver.calls) == 2
        assert (await service.get(mandate["id"], **OWNER))["wait_reason"] == "silence"
        clock.advance(1)
        await phase(service, mandate, "waiting")
        assert len(shim.sent) == 2
        assert len(driver.calls) == 2


@pytest.mark.parametrize("author", ["self_manual", "self_unknown"])
async def test_self_message_pauses_during_turn_and_resume_replays(runtime, author):
    running, clock, shim, driver, _ = runtime
    in_turn, release_turn = asyncio.Event(), asyncio.Event()

    async def turn(context, refresh, emit):
        snapshot = await refresh()
        if not in_turn.is_set():
            in_turn.set()
            await release_turn.wait()
        return candidate(snapshot)

    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        driver.runner = turn
        await shim.event(message(1, "几点？"))
        await in_turn.wait()
        await shim.event(message(2, "我已经接手", author=author))
        await phase(service, mandate, "taken")
        await shim.event(message(3, "也请确认房间。"))
        clock.advance(20)
        release_turn.set()
        assert len(shim.sent) == 1
        assert len(driver.calls) == 2
        await act(service, mandate, "resume")
        awaiting = await phase(service, mandate, "waiting")
        assert [item["text"] for item in shim.sent] == ["首句", "in:1 + in:3"]
        assert [item["author"] for item in awaiting["events"] if item["kind"] == "self"] == [author]
        assert [params["after"] for method, params in shim.requests if method == "sync.open"] == [0, 3]


async def test_expiry_while_paused_releases_binding_and_never_reopens(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, expires_at=110)
        await shim.event(message(1, "问题"))
        review = await phase(service, mandate, "review")
        await act(service, review, "approve", **draft_fields(review))
        await act(service, mandate, "take_over")
        clock.advance(8)
        expired = await phase(service, mandate, "expired")
        assert not expired["draft"]
        with pytest.raises(DelegatedChatConflict):
            await act(service, expired, "resume")
        await shim.event(message(2, "过期后到达"))
        assert len(shim.sent) == 1
        assert len(driver.calls) == 2
        replacement = await create(service, request_id="replacement")
        assert replacement["id"] != expired["id"]


async def test_inbox_contiguous_ack_account_guard_and_echo_dedup(runtime):
    running, _, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service)
        await shim.event(message(1, "冒充来信"), instance="another-account")
        await shim.event(message(2, "后一个"))
        assert [method for method, _ in shim.requests].count("sync.ack") == 0
        assert len(driver.calls) == 1
        await shim.event(message(1, "前一个"))
        review = await phase(service, mandate, "review")
        await shim.event(message(1, "重复"))
        await shim.event(message(3, "首句", author="self_echo", remote_id="remote:1"))
        await shim.event({"name": "send.receipt", "cursor": 4, "event_id": "receipt-4",
                          "data": {"send_key": shim.sent[0]["send_key"], "state": "unknown"}})
        current = await service.get(mandate["id"], **OWNER)
        assert current["revision"] == review["revision"]
        assert current["draft"] == review["draft"]
        assert len(driver.calls) == 2
        assert [item["text"] for item in current["events"] if item["kind"] == "incoming"] == ["前一个", "后一个"]
        assert [params["cursor"] for method, params in shim.requests if method == "sync.ack"] == [2, 2, 3, 4]
        assert [item["text"] for item in current["events"] if item["kind"] == "outgoing"] == ["首句"]


async def test_scope_profiles_preview_and_edit_exact_body(runtime, tmp_path):
    running, clock, shim, driver, _ = runtime
    resource = tmp_path.resolve() / "agenda.txt"
    resource.write_text("议程")
    approved_paths = []

    async def validate(project, session, paths):
        approved_paths.append((project, session, paths))
        return [str(resource)] if paths == ["agenda.txt"] else []

    local = {"name": "本次", "traits": "简明", "samples": "时间？"}
    contact = {**local, "name": "联系人"}
    default = {**local, "name": "默认"}
    alternate = {**BINDING, "binding_ref": "account:other", "account_label": "账号", "peer_label": "另一个人"}
    shim.list_bindings = lambda: asyncio.sleep(0, result=[dict(BINDING, account_label="账号", peer_label="王宁"),
                                                          alternate])
    request = shim.request

    async def shim_request(instance, method, params):
        if params["binding_ref"] == alternate["binding_ref"] and method == "sync.head":
            return {"cursor": 0}
        return await request(instance, method, params)

    shim.request = shim_request
    async with running(validate_resources=validate) as service:
        with pytest.raises(DelegatedChatError):
            await create(service, resources=["forbidden.txt"])
        ready = await phase(service, await create(service, profile=local, resources=["agenda.txt"]), "ready")
        assert approved_paths[-1] == (OWNER["project_slug"], OWNER["session_id"], ["agenda.txt"])
        assert driver.calls[0]["resources"] == [str(resource)]
        assert driver.calls[0]["scope"] == "只谈时间和地点"
        assert driver.calls[0]["profile"] == local
        with pytest.raises(DelegatedChatNotFound):
            await service.get(ready["id"], OWNER["project_slug"], "imposter")
        with pytest.raises(DelegatedChatConflict):
            await create(service, request_id="other-owner", session_id="imposter")
        with pytest.raises(DelegatedChatConflict):
            await create(service, goal="换个任务")
        assert (await create(service, profile=local, resources=["agenda.txt"]))["id"] == ready["id"]
        trial = {"trial": "几点？", "profile": contact}
        assert await act(service, ready, "preview", **trial) == {"text": "试说"}
        assert await act(service, ready, "preview", **trial) == {"text": "试说"}
        assert await act(service, ready, "distill", samples=local["samples"]) == {"text": "提炼"}
        assert driver.distills == [local["samples"]]
        assert len(driver.previews) == 1 and driver.previews[0][1:] == ("几点？", contact)
        assert len(driver.calls) == 1 and shim.sent == []
        await act(service, ready, "set_profile", "default", profile=default, save_as="default")
        await act(service, ready, "set_profile", "contact", profile=contact, save_as="contact")
        current = await phase(service, ready, "ready")
        assert current["profile"] == driver.calls[-1]["profile"] == contact
        body = "  周五开会？\n竹厅。  "
        edited = await act(service, current, "edit", **(draft_fields(current) | {"text": body}))
        assert edited["draft"]["id"] != current["draft"]["id"]
        with pytest.raises(DelegatedChatConflict):
            await act(service, edited, "start", "wrong", **(draft_fields(edited) | {"text": body.strip()}))
        clock.advance(2)
        await act(service, edited, "start", **draft_fields(edited))
        await phase(service, ready, "waiting")
        assert [item["text"] for item in shim.sent] == [body]
        await act(service, ready, "end")
        same_peer = await create(service, request_id="contact-profile")
        other_peer = await create(service, request_id="default-profile", binding_ref=alternate["binding_ref"])
        assert same_peer["profile"] == contact
        assert other_peer["profile"] == default


@pytest.mark.parametrize("outcome", ["no-capability", "lookup-only", "lookup-accepted", "idempotent"])
async def test_restart_during_dispatch_reconciles_without_blind_resend(runtime, outcome):
    running, clock, shim, driver, _ = runtime
    dispatched = asyncio.Event()
    if outcome in ("lookup-only", "lookup-accepted", "idempotent"):
        shim.caps["send_lookup"] = True
    if outcome == "idempotent":
        shim.caps["send_idempotency"] = True
    if outcome == "lookup-accepted":
        shim.lookup = {"state": "accepted", "remote_id": "already-accepted"}

    async def crash_after_handoff(params):
        delivery = shim.service.store.delivery(params["send_key"])
        assert delivery["state"] == "dispatching"
        dispatched.set()
        await asyncio.Future()

    shim.submit = crash_after_handoff
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await dispatched.wait()
        original = shim.sent[0].copy()
        assert not any(item["kind"] == "outgoing" for item in (await service.get(ready["id"], **OWNER))["events"])
        # Exercise reading an aggregate written without the optional defaults.
        state = service.store.get(ready["id"])
        del state["opened"], state["sync_generation"]
        with service.store.transaction():
            service.store.save(state)

    shim.submit = None
    async with running() as restarted:
        status = "waiting" if outcome in ("lookup-accepted", "idempotent") else "unknown"
        if outcome == "idempotent":
            clock.advance(2)
            # The attempt waits for the new connection's local quiet window.
        if outcome == "lookup-only":
            async def lookup_finished():
                delivery = restarted.store.delivery(original["send_key"])
                return "lookup_epoch" in delivery and ready["id"] not in restarted._jobs
            await until(lookup_finished)
        current = await phase(restarted, ready, status)
        assert [frame for frame in shim.sent] == [original] * (2 if outcome == "idempotent" else 1)
        lookups = [params for method, params in shim.requests if method == "send.lookup"]
        envelope = {key: original[key] for key in ("send_key", "binding_ref")}
        assert lookups == ([] if outcome == "no-capability" else [envelope])
        outgoing = [item for item in current["events"] if item["kind"] == "outgoing"]
        assert len(outgoing) == (1 if status == "waiting" else 0)
        assert len(driver.calls) == 1
        assert (await restarted.list(**OWNER)) == [current]
        assert restarted.store.get(current["id"])["execution_id"] == driver.calls[0]["execution_id"]


async def test_replay_new_later_message_blocks_even_idempotent_retry(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        shim.caps.update(send_idempotency=True, send_lookup=True)
        await shim.event(message(1, "先问第一件事"))
        await phase(service, mandate, "settling")

        async def unknown(params):
            assert not service.store.db.in_transaction
            await shim.event(message(2, "又问第二件事"))
            return {"state": "unknown"}

        shim.submit = unknown
        clock.advance(2)
        await phase(service, mandate, "unknown")
        assert len(shim.sent) == 2
        original = shim.sent[-1]
        await service.on_shim_disconnect("shim")
        shim.replay = [message(1, "先问第一件事"), message(2, "又问第二件事"), message(3, "再问第三件事")]
        shim.head = 3
        shim.lookup = {"state": "accepted", "remote_id": "found-remote"}
        shim.submit = None
        await service.on_shim_reconnect("shim")
        after_lookup = await phase(service, mandate, "settling")
        assert after_lookup["draft"]["covered_ids"] == ["in:2", "in:3"]
        assert len(shim.sent) == 2
        assert [params["after"] for method, params in shim.requests if method == "sync.open"] == [0, 2]
        assert [params["send_key"] for method, params in shim.requests if method == "send.lookup"] == [
            original["send_key"], original["send_key"],
        ]
        clock.advance(2)
        await phase(service, mandate, "waiting")
        assert [item["text"] for item in shim.sent] == ["首句", "in:1", "in:2 + in:3"]
        assert [len(call["records"]) for call in driver.calls] == [0, 1, 2]


async def test_restart_without_replay_pauses_and_terminal_remains_closed(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        await shim.event(message(1, "尚未回答"))
        await phase(service, mandate, "settling")

    shim.caps["replay"] = False
    async with running() as service:
        taken = await phase(service, mandate, "taken")
        clock.advance(10)
        assert len(shim.sent) == 1
        assert len(driver.calls) == 2
        assert "离线" in taken["pause_reason"]
        await act(service, mandate, "end")

    async with running() as service:
        finished = await phase(service, mandate, "finished")
        await shim.event(message(2, "已经结束"))
        assert await service.get(finished["id"], **OWNER) == finished
        assert len(shim.sent) == 1


async def test_failed_before_accept_keeps_batch_and_regenerate_mints_key(runtime):
    running, clock, shim, driver, _ = runtime

    async def refused(params):
        await shim.event(message(2, "后来追加"))
        return {"state": "failed_before_accept"}

    async with running() as service:
        mandate = await opened(runtime, service)
        await shim.event(message(1, "最早的问题"))
        old = await phase(service, mandate, "review")
        shim.submit = refused
        await act(service, old, "approve", "before-fail", **draft_fields(old))
        clock.advance(2)
        failed = await phase(service, mandate, "error")
        assert len(shim.sent) == 2
        assert [item["text"] for item in failed["events"] if item["kind"] == "outgoing"] == ["首句"]
        shim.submit = None
        await act(service, failed, "regenerate")
        review = await phase(service, mandate, "review")
        assert review["draft"]["covered_ids"] == ["in:1", "in:2"]
        await act(service, review, "approve", "after-fail", **draft_fields(review))
        clock.advance(2)
        await phase(service, mandate, "waiting")
        assert [item["text"] for item in shim.sent] == ["首句", "in:1", "in:1 + in:2"]
        assert len({item["send_key"] for item in shim.sent}) == 3
        assert len(driver.calls) == 3


async def test_reconnect_waits_for_ready_and_replay_invalidates_approved_draft(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service)
        await shim.event(message(1, "第一条"))
        review = await phase(service, mandate, "review")
        await act(service, review, "approve", **draft_fields(review))
        await service.on_shim_disconnect("shim")
        shim.auto_ready = False
        shim.head = 2
        await service.on_shim_reconnect("shim")

        async def open_response_received():
            state = service.store.get(mandate["id"])
            return state.get("sync_head") == 2 and state["sync"] == "opening"

        await until(open_response_received)
        clock.advance(10)
        await asyncio.sleep(0)
        assert len(shim.sent) == 1
        assert len(driver.calls) == 2
        await shim.event(message(2, "离线补充"))
        assert len(driver.calls) == 2
        await shim.event({"name": "sync.ready", "data": {"through": 2}})
        latest = await phase(service, mandate, "review")
        assert latest["draft"]["covered_ids"] == ["in:1", "in:2"]
        assert latest["draft"]["approved"] is False
        assert len(shim.sent) == 1
        assert len(driver.calls) == 3


async def test_declared_ready_with_missing_replay_cursor_pauses(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        await service.on_shim_disconnect("shim")
        shim.head = 2
        shim.replay = [message(2, "缺第一条")]
        await service.on_shim_reconnect("shim")
        paused = await phase(service, mandate, "taken")
        clock.advance(10)
        assert "缺口" in paused["pause_reason"]
        assert len(shim.sent) == len(driver.calls) == 1
        assert [method for method, _ in shim.requests].count("sync.ack") == 0


async def test_late_message_lifts_owner_question_then_finish_waits_for_receipt(runtime):
    running, clock, shim, driver, _ = runtime
    dispatched, receipt = asyncio.Event(), asyncio.Event()

    async def turn(context, refresh, emit):
        context = await refresh()
        if context["records"][-1]["event_id"] == "in:3":
            assert context["public_history"][-1]["text"] == "时间地点已确认"
            return candidate(context, action="finish", summary="周五竹厅，另需带工牌") | {"text": ""}
        if len(context["records"]) == 1:
            return candidate(context, action="ask_owner", question="可以确认房间吗？")
        return candidate(context, "时间地点已确认", action="finish", summary="约好周五在竹厅评审")

    async def send(params):
        dispatched.set()
        await receipt.wait()
        return {"state": "accepted", "remote_id": "finish:accepted"}

    async with running() as service:
        mandate = await opened(runtime, service)
        driver.runner = turn
        await shim.event(message(1, "周五可以"))
        decision = await phase(service, mandate, "decision")
        assert decision["question"] == "可以确认房间吗？"
        assert decision["events"][-1]["ref_ids"] == ["in:1"]
        await shim.event(message(2, "地点也是竹厅"))
        latest = await phase(service, mandate, "review")
        assert latest["question"] is None
        assert latest["summary"] is None
        assert latest["draft"]["covered_ids"] == ["in:1", "in:2"]
        shim.submit = send
        await act(service, latest, "approve", **draft_fields(latest))
        clock.advance(2)
        await dispatched.wait()
        settling = await service.get(mandate["id"], **OWNER)
        assert settling["phase"] == "settling"
        assert settling["wait_reason"] == "receipt"
        assert [item["text"] for item in settling["events"] if item["kind"] == "outgoing"] == ["首句"]
        receipt.set()
        closing = await phase(service, mandate, "closing")
        assert closing["summary"] is None
        assert closing["events"][-1]["kind"] == "outgoing"
        clock.advance(50)
        await shim.event(message(3, "进竹厅需要工牌"))
        await phase(service, mandate, "closing")
        clock.advance(service.finish_grace_seconds)
        finished = await phase(service, mandate, "finished")
        assert finished["summary"] == "周五竹厅，另需带工牌"
        assert [row["text"] for row in finished["events"] if row["kind"] == "outgoing"] == ["首句", "时间地点已确认"]


async def test_new_peer_message_within_closing_window_refreshes_conclusion(runtime):
    running, clock, shim, driver, _ = runtime

    async def turn(_context, refresh, _emit):
        context = await refresh()
        summary = "初次约定时间" if len(context["records"]) == 1 else "时间与补充地点均已确认"
        return candidate(context, action="finish", summary=summary) | {"text": ""}

    async with running() as service:
        mandate = await opened(runtime, service)
        driver.runner = turn
        await shim.event(message(1, "确认时间"))
        pending = await phase(service, mandate, "closing")
        assert pending["summary"] is None
        assert not any(row["kind"] == "result" for row in pending["events"])

        clock.advance(110)
        await shim.event(message(2, "补充地点"))
        updated = await phase(service, mandate, "closing")
        assert updated["revision"] > pending["revision"]
        assert [row["text"] for row in updated["events"] if row["kind"] == "incoming"] == ["确认时间", "补充地点"]
        clock.advance(10)  # original deadline passes; the renewed window stays open
        assert (await service.get(mandate["id"], **OWNER))["phase"] == "closing"
        clock.advance(110)
        finished = await phase(service, mandate, "finished")
        assert finished["summary"] == "时间与补充地点均已确认"
        assert [row["text"] for row in finished["events"] if row["kind"] == "result"] == [finished["summary"]]
        assert len(shim.sent) == 1  # observing and reassessing don't send a new message


async def test_typing_extends_closing_window_but_cannot_extend_authorization(runtime):
    running, clock, shim, driver, _ = runtime

    async def finish(_context, refresh, _emit):
        return candidate(await refresh(), action="finish", summary="已确认") | {"text": ""}

    async with running() as service:
        deadline = clock.now() + 130
        mandate = await opened(runtime, service, expires_at=deadline)
        driver.runner = finish
        await shim.event(message(1, "知道了"))
        await phase(service, mandate, "closing")
        clock.advance(119)
        await shim.event({"name": "typing", "data": {"active": True}})
        clock.advance(2)
        await phase(service, mandate, "closing")
        clock.advance(deadline - clock.now())
        ended = await phase(service, mandate, "expired")
        assert ended["summary"] == "授权期限已到"
        assert len(shim.sent) == 1


async def test_closing_window_reconciles_late_messages_after_service_restart(runtime):
    running, clock, shim, driver, _ = runtime

    async def finish(_context, refresh, _emit):
        context = await refresh()
        summary = "旧结论" if len(context["records"]) == 1 else "已纳入离线补充"
        return candidate(context, action="finish", summary=summary) | {"text": ""}

    async with running() as service:
        mandate = await opened(runtime, service)
        driver.runner = finish
        await shim.event(message(1, "第一句"))
        await phase(service, mandate, "closing")
    clock.advance(150)  # more than the original quiet period, while offline
    shim.replay = [message(2, "离线期间的补充")]
    shim.head = 2
    async with running() as service:
        async def closing_after_replay():
            current = await service.get(mandate["id"], **OWNER)
            if current["phase"] == "closing" and any(row.get("external_id") == "in:2" for row in current["events"]):
                return current

        await until(closing_after_replay)
        clock.advance(service.finish_grace_seconds)
        finished = await phase(service, mandate, "finished")
        assert finished["summary"] == "已纳入离线补充"
        assert len(shim.sent) == 1


async def test_service_with_real_jsonl_pool_and_local_turn_driver(tmp_path):
    import json
    import sqlite3
    import sys
    from contextlib import closing
    from pathlib import Path

    from langchain_core.messages import AIMessage

    from ginno_runtime.delegated_chat.shim import ShimPool
    from ginno_runtime.delegated_chat.turns import LocalTurnDriver

    mock = Path(__file__).resolve().parents[4] / "integrations/delegated-chat/mock_shim.py"
    config, remote_db = tmp_path / "shims.json", tmp_path / "remote.sqlite3"
    config.write_text(json.dumps({"instances": [{"instance_id": "mock", "command": sys.executable,
                                                  "args": [str(mock), "--db", str(remote_db)]}]}))
    notifications = asyncio.Queue()
    inputs = []

    class Model:
        async def ainvoke(self, messages):
            payload = json.loads(messages[1].content)
            inputs.append(payload)
            return AIMessage(content=json.dumps({"action": "reply", "text": f"回合 {len(inputs)}"}))

    async def on_event(instance, frame):
        await service.on_shim_event(instance, frame)

    async def on_disconnect(instance):
        await service.on_shim_disconnect(instance)

    async def on_reconnect(instance):
        await service.on_shim_reconnect(instance)

    pool = ShimPool(config, on_event, on_disconnect, on_reconnect=on_reconnect)
    service = DelegatedChatService(tmp_path / "runtime.sqlite3", pool,
                                   LocalTurnDriver(model_factory=lambda *_: Model()), clock=Clock(),
                                   on_owner_event=notifications.put_nowait, quiet_seconds=0)

    async def observed(check):
        async with asyncio.timeout(5):
            while True:
                event = await notifications.get()
                snapshot = await service.get(event["mandate_id"], **OWNER)
                if check(snapshot):
                    return snapshot

    async with service.lifespan():
        binding = {"instance_id": "mock", "binding_ref": "demo:chat-01"}
        await create(service, **binding, mode="auto")
        ready = await observed(lambda snapshot: snapshot["phase"] == "ready")
        await act(service, ready, "start", **draft_fields(ready))
        await observed(lambda snapshot: snapshot["phase"] == "waiting")
        await pool.request(binding["instance_id"], "mock.inbound", {
            "binding_ref": binding["binding_ref"], "event_id": "first", "text": "周五几点？",
        })
        delivered = await observed(lambda snapshot: sum(event["kind"] == "outgoing"
                                                       for event in snapshot["events"]) == 2)
        assert delivered["events"][-1]["kind"] in ("outgoing", "receipt")
        assert [item["event_id"] for item in inputs[-1]["incoming"]] == ["in:first"]
        assert [item["text"] for item in inputs[-1]["public_history"]] == ["回合 1"]
        assert len(inputs) == 2
        with closing(sqlite3.connect(remote_db)) as remote:
            assert remote.execute("SELECT text FROM mock_remote ORDER BY remote_id").fetchall() == [
                ("回合 1",), ("回合 2",),
            ]


async def test_wait_and_private_guidance_preserve_open_batch_without_unsolicited_send(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, "auto")
        guidance = "先确认时间，再问地点"
        await act(service, mandate, "guide", text=guidance)
        clock.advance(10)
        await asyncio.sleep(0)
        assert len(driver.calls) == len(shim.sent) == 1

        async def turn(context, refresh, emit):
            latest = await refresh()
            if len(latest["records"]) == 1:
                return candidate(latest, action="wait")
            return candidate(latest, "答完本批")

        driver.runner = turn
        await shim.event(message(1, "问题一"))
        waiting = await phase(service, mandate, "waiting")
        assert driver.calls[-1]["guidance"] == [guidance]
        assert waiting["draft"] is None
        assert len(shim.sent) == 1
        await shim.event(message(2, "补充"))
        await phase(service, mandate, "settling")
        clock.advance(2)
        done = await phase(service, mandate, "waiting")
        assert done["events"][-1]["ref_ids"] == ["in:1", "in:2"]
        assert [item["text"] for item in shim.sent] == ["首句", "答完本批"]


async def test_restart_rebuilds_unfinished_turn_after_replay_with_same_execution_identity(runtime):
    running, clock, shim, driver, _ = runtime
    blocked = asyncio.Event()

    async def incomplete(context, refresh, emit):
        await refresh()
        await emit("tool", "已核对日程")
        blocked.set()
        await asyncio.Future()

    async with running() as service:
        mandate = await opened(runtime, service)
        driver.runner = incomplete
        await shim.event(message(1, "几点？"))
        await blocked.wait()
        interrupted = driver.calls[-1]

    driver.runner = None
    shim.replay = [message(1, "几点？"), message(2, "离线时补问了地点。")]
    shim.head = 2
    async with running() as service:
        review = await phase(service, mandate, "review")
        assert driver.calls[-1]["execution_id"] == interrupted["execution_id"]
        assert driver.calls[-1]["turn_id"] != interrupted["turn_id"]
        assert driver.calls[-1]["facts"] == ["已核对日程"]
        assert review["draft"]["covered_ids"] == ["in:1", "in:2"]
        assert [params["after"] for method, params in shim.requests if method == "sync.open"] == [0, 1]
        assert len(shim.sent) == 1
        clock.advance(2)
        await act(service, review, "approve", **draft_fields(review))
        await phase(service, mandate, "waiting")
        assert [item["text"] for item in shim.sent] == ["首句", "in:1 + in:2"]


async def test_policy_change_revokes_approval_before_submission(runtime):
    running, clock, shim, driver, _ = runtime
    shim.caps["typing"] = False
    async with running() as service:
        mandate = await opened(runtime, service)
        await shim.event(message(1, "地点？"))
        old = await phase(service, mandate, "review")
        await act(service, old, "approve", "old", **draft_fields(old))
        await act(service, old, "guide", text="只回答竹厅")
        clock.advance(5)
        current = await phase(service, mandate, "review")
        assert driver.calls[-1]["guidance"] == ["只回答竹厅"]
        assert current["draft"]["id"] != old["draft"]["id"]
        assert any(event["kind"] == "draft_revoked" and event["draft_id"] == old["draft"]["id"]
                   and event["reason"] == "policy" for event in current["events"])
        assert not current["draft"]["approved"]
        assert len(shim.sent) == 1
        with pytest.raises(DelegatedChatConflict):
            await act(service, old, "approve", "stale-after-guidance", **draft_fields(old))
        await act(service, current, "approve", "new", **draft_fields(current))
        await phase(service, mandate, "waiting")
        assert len(shim.sent) == 2


@pytest.mark.parametrize("verification", ["sent", "not_sent"])
async def test_owner_can_resolve_unknown_after_end_and_reuse_binding(runtime, verification):
    running, clock, shim, _, _ = runtime

    async def unknown(_):
        return {"state": "unknown"}

    shim.submit = unknown
    async with running() as service:
        ready = await phase(service, await create(service), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        pending = await phase(service, ready, "unknown")
        ended = await act(service, pending, "end")
        assert ended["phase"] == "finished"
        assert len(shim.sent) == 1
        with pytest.raises(DelegatedChatConflict):
            await create(service, request_id="blocked-by-unknown")
        key = shim.sent[0]["send_key"]
        assert ended["pending_delivery"] == {"send_key": key, "text": shim.sent[0]["text"]}

    async with running() as service:
        fields = {"send_key": key, "expected_revision": ended["revision"], "verification": verification}
        with pytest.raises(DelegatedChatNotFound):
            await service.action(ended["id"], project_slug=OWNER["project_slug"],
                                 session_id="another-owner", request_id="wrong-owner",
                                 action="verify_delivery", **fields)
        with pytest.raises(DelegatedChatConflict):
            await act(service, ended, "verify_delivery", "stale-version",
                      **(fields | {"expected_revision": pending["revision"]}))
        with pytest.raises(DelegatedChatConflict):
            await act(service, ended, "verify_delivery", "wrong-delivery", **(fields | {"send_key": "old"}))
        resolved, replay = await asyncio.gather(
            act(service, ended, "verify_delivery", **fields), act(service, ended, "verify_delivery", **fields),
        )
        assert resolved == replay
        assert resolved["phase"] == "finished" and resolved["pending_delivery"] is None
        [event] = [event for event in resolved["events"] if event["kind"] == "delivery_verified"]
        assert event["send_key"] == key and event["status"] == verification
        assert not any(event.get("status") == "accepted" for event in resolved["events"])
        assert len(shim.sent) == 1
        with pytest.raises(DelegatedChatConflict):
            await act(service, ended, "verify_delivery", "double-click", **fields)
        later = await phase(service, await create(service, request_id="reused-binding"), "ready")
        await act(service, later, "start", "start-later", **draft_fields(later))
        clock.advance(2)
        newer = await phase(service, later, "unknown")
        with pytest.raises(DelegatedChatConflict):
            await act(service, newer, "verify_delivery", "old-card-on-new-mandate",
                      **(fields | {"expected_revision": newer["revision"]}))
        await shim.event({"name": "send.receipt", "cursor": 1, "event_id": "old-receipt",
                          "data": {"send_key": key, "state": "accepted", "remote_id": "old"}})
        assert (await service.get(later["id"], **OWNER))["pending_delivery"] == newer["pending_delivery"]
        assert len(shim.sent) == 2 and shim.sent[1]["send_key"] != key


async def test_manually_unsent_auto_batch_requires_explicit_new_approval(runtime):
    running, clock, shim, _, _ = runtime
    async with running() as service:
        mandate = await opened(runtime, service, mode="auto")

        async def unknown(_):
            return {"state": "unknown"}

        shim.submit = unknown
        await shim.event(message(1, "时间？"))
        await phase(service, mandate, "settling")
        clock.advance(2)
        pending = await phase(service, mandate, "unknown")
        key = shim.sent[-1]["send_key"]
        assert len(shim.sent) == 2
        verified = await act(service, pending, "verify_delivery", send_key=key,
                             verification="not_sent", expected_revision=pending["revision"])
        assert verified["phase"] == "error" and verified["pending_delivery"] is None
        await act(service, verified, "regenerate")
        fresh = await phase(service, mandate, "review")
        await shim.event({"name": "send.receipt", "cursor": 2, "event_id": "old-receipt",
                          "data": {"send_key": key, "state": "accepted"}})
        assert len(shim.sent) == 2
        assert (await service.get(mandate["id"], **OWNER))["draft"]["id"] == fresh["draft"]["id"]
        shim.submit = None
        await act(service, fresh, "approve", **draft_fields(fresh))
        await phase(service, mandate, "waiting")
        assert len(shim.sent) == 3 and shim.sent[-1]["send_key"] != key
        assert shim.sent[-1]["text"] == fresh["draft"]["text"]


@pytest.mark.parametrize(("reason", "replace_first", "echo"), [
    ("archived", True, False), ("cleared", False, False), ("deleted", True, True),
])
async def test_retired_owner_releases_binding_and_scopes_late_receipt(runtime, reason, replace_first, echo):
    running, clock, shim, _, _ = runtime

    async def unknown(_):
        return {"state": "unknown"}

    shim.submit = unknown
    async with running() as service:
        first = await phase(service, await create(service, mode="auto"), "ready")
        await act(service, first, "start", **draft_fields(first))
        clock.advance(2)
        pending = await phase(service, first, "unknown")
        key = pending["pending_delivery"]["send_key"]
        service.retire_owner(OWNER["project_slug"], OWNER["session_id"], reason)
        assert await service.list(**OWNER) == []
        assert service.store.bound(BINDING["instance_id"], BINDING["binding_ref"]) is None
        assert service.store.delivery(key)["state"] == "unknown"

    async with running() as restarted:
        async def replacement():
            return await phase(restarted, await create(restarted, request_id="new-owner-generation"), "ready")

        if replace_first:
            new = await replacement()
        receipt = (message(1, "首句", author="self_echo", send_key=key, remote_id="old-delivery") if echo else
                   {"name": "send.receipt", "event_id": "ack:old", "cursor": 1,
                    "data": {"send_key": key, "state": "accepted", "remote_id": "old-delivery"}})
        await shim.event(receipt, instance="different-instance")
        await shim.event({**receipt, "binding_ref": "different-contact"})
        assert restarted.store.delivery(key)["state"] == "unknown"
        await shim.event(receipt)
        await shim.event(receipt)
        if not replace_first:
            new = await replacement()
        assert restarted.store.delivery(key)["state"] == "accepted"
        assert restarted.store.delivery(key)["remote_id"] == "old-delivery"
        assert sum(e["kind"] == "outgoing" for e in restarted.store.events(first["id"])) == 1
        assert not any(e["kind"] in ("incoming", "outgoing", "receipt") for e in restarted.store.events(new["id"]))
        with pytest.raises(DelegatedChatNotFound):
            await restarted.get(first["id"], **OWNER)
        assert len(shim.sent) == 1


async def test_late_channel_receipt_adds_message_id_to_user_verified_send(runtime):
    running, clock, shim, _, _ = runtime

    async def unknown(_):
        return {"state": "unknown"}

    shim.submit = unknown
    async with running() as service:
        opening = await phase(service, await create(service), "ready")
        await act(service, opening, "start", **draft_fields(opening))
        clock.advance(2)
        pending = await phase(service, opening, "unknown")
        key = pending["pending_delivery"]["send_key"]
        await act(service, pending, "verify_delivery", send_key=key, verification="sent",
                  expected_revision=pending["revision"])
        await shim.event({"name": "send.receipt", "cursor": 1, "event_id": "actual-receipt",
                          "data": {"send_key": key, "state": "accepted", "remote_id": "message-1"}})
        saved = service.store.delivery(key)
        assert saved["state"] == "owner_verified_sent" and saved["remote_id"] == "message-1"
        state = await service.get(pending["id"], **OWNER)
        assert len([event for event in state["events"] if event["kind"] == "outgoing"]) == 1
        assert len(shim.sent) == 1


async def test_session_guidance_can_request_a_followup_but_always_needs_review(runtime):
    running, clock, shim, driver, _ = runtime
    async with running() as service:
        waiting = await opened(runtime, service, mode="auto")
        with pytest.raises(DelegatedChatError, match="source message"):
            await act(service, waiting, "guide_from_session", text="改约 15:00", expected_revision=waiting["revision"])
        async def followup(context, refresh, emit):
            current = await refresh()
            assert current["owner_requested_followup"] and not current["records"]
            assert current["guidance"][-1] == "改约 15:00"
            return candidate(current, "方便改约 15:00 吗？")

        driver.runner = followup
        fields = {"text": "改约 15:00", "source_message_id": "message-in-session", "expected_revision": waiting["revision"]}
        await act(service, waiting, "guide_from_session", **fields)
        pending = await phase(service, waiting, "review")
        assert pending["draft"]["text"] == "方便改约 15:00 吗？"
        assert pending["mode"] == "auto" and not pending["draft"]["approved"]
        assert [row.get("source_message_id") for row in pending["events"] if row["kind"] == "private"] == ["message-in-session"]
        await act(service, waiting, "guide_from_session", **fields)
        with pytest.raises(DelegatedChatConflict):
            await act(service, waiting, "guide_from_session", key="stale-guidance", **fields)
        clock.advance(8)
        assert [sent["text"] for sent in shim.sent] == ["首句"]
        await act(service, pending, "approve", **draft_fields(pending))
        await phase(service, waiting, "waiting")
        assert [sent["text"] for sent in shim.sent] == ["首句", "方便改约 15:00 吗？"]
        assert not service.store.get(waiting["id"])["owner_requested_followup"]


async def test_full_auto_waits_for_grant_then_dispatches_split_opening(runtime):
    from ginno_runtime.delegated_chat.feedback import Feedback

    running, clock, shim, driver, _ = runtime
    shim.caps.update(auto_start_cursor=True, requires_confirmation=True)

    async def assess(_):
        return {"reason": "等待对方确认"}

    async def draft(context, refresh, emit):
        return candidate(await refresh(), parts=["第一条", "第二条"])

    driver.runner = draft
    async with running(feedback_factory=lambda service: Feedback(service, assess)) as service:
        with pytest.raises(DelegatedChatError, match="截止时间"):
            await create(service, mode="full_auto")
        ready = await phase(service, await create(service, mode="full_auto", expires_at=1000), "ready")
        assert not ready["started"] and not shim.sent
        with pytest.raises(DelegatedChatConflict, match="先授权"):
            await act(service, ready, "start", **draft_fields(ready), parts=ready["draft"]["parts"])
        await act(service, ready, "authorize_automatic", expected_revision=ready["revision"])
        clock.advance(2)

        async def progressed():
            row = await service.get(ready["id"], **OWNER)
            if (row["draft"] or {}).get("sent_parts") == 1:
                return row

        await until(progressed)
        assert [row["text"] for row in shim.sent] == ["第一条"]
        clock.advance(2)
        final = await phase(service, ready, "waiting")
        assert final["automatic_authorized"]
        assert [row["text"] for row in shim.sent] == ["第一条", "第二条"]
        assert all("auto_start_cursor" in row and "approved_cursor" not in row for row in shim.sent)


@pytest.mark.parametrize("supersede", [False, True])
async def test_reply_pauses_plan_queries_calendar_and_reassesses(runtime, monkeypatch, isolated_home, supersede):
    from ginno_runtime.delegated_chat.feedback import Feedback
    from ginno_runtime.delegated_chat.feedback_contract import Command
    from ginno_runtime.plans import store as plans

    running, clock, shim, driver, _ = runtime
    shim.caps.update(auto_start_cursor=True, calendar_read=True)
    arriving = asyncio.Event()
    release = asyncio.Event()
    original_request = shim.request
    calls = []
    plan = plans.create_plan(OWNER["session_id"], slug=OWNER["project_slug"], title="评审准备", items=[
        {"item_id": "notice", "agent_type": "implementer", "goal": "起草 16:00 提醒"}, {"item_id": "agenda", "agent_type": "implementer", "goal": "整理评审议题"},
    ])

    async def request(instance, method, params):
        if method == "calendar.self_busy":
            arriving.set()
            await release.wait()
            return {"availability": "free"}
        return await original_request(instance, method, params)

    async def assess(context):
        events = context["new_observations"]
        calls.append(events)
        drafts = [row for row in events if row["kind"] == "incoming"]
        if drafts:
            current = drafts[-1]
            if current["text"] == "改为书面评审":
                return {"reason": "改为书面评审待定", "facts": [{"key": "schedule", "text": "旧安排已撤回",
                    "status": "withdrawn", "refs": [current["ref"]]}], "actions": [{"kind": "change_item",
                    "plan_id": plan["plan_id"], "item_id": "notice", "text": "收集书面意见"}]}
            return {"reason": "暂停旧提醒并查询新时间", "actions": [
                {"kind": "pause_item", "plan_id": plan["plan_id"], "item_id": "notice"},
                {"kind": "calendar", "start": "2026-12-11T17:00:00+08:00", "end": "2026-12-11T17:30:00+08:00"},
            ]}
        if any((row.get("observed") or {}).get("availability") == "free" for row in events):
            return {"reason": "日历空闲，需要本会话决定", "question": "是否同意这次改期？"}
        return {"reason": "记录操作结果"}

    monkeypatch.setattr(shim, "request", request)
    async with running(feedback_factory=lambda service: Feedback(service, assess)) as service:
        ready = await phase(service, await create(service, mode="full_auto", expires_at=1000,
                            feedback={"adjust_plan": True, "calendar_read": True}), "ready")
        await act(service, ready, "authorize_automatic", expected_revision=ready["revision"])
        clock.advance(2)
        await phase(service, ready, "waiting")
        for cursor, text in enumerate(("周五四点取消", "能改五点吗"), 1):
            await shim.event(message(cursor, text))
        clock.advance(3)
        async with asyncio.timeout(3):
            await arriving.wait()
        current_plan = plans.get_plan(OWNER["project_slug"], OWNER["session_id"], plan["plan_id"])
        [unaffected] = plans.ready_items(current_plan)
        assert unaffected["item_id"] == "agenda" and len(shim.sent) == 1
        assert any(sum(row["kind"] == "incoming" for row in inputs) == 2 for inputs in calls)
        if supersede:
            await shim.event(message(3, "改为书面评审"))
            clock.advance(3)
        release.set()

        async def decision():
            row = await service.get(ready["id"], **OWNER)
            feedback = row["feedback"]
            return feedback if feedback["question"] or any(op["state"] == "awaiting_owner" for op in feedback["operations"]) else None

        feedback = await until(decision)
        assert len(shim.sent) == 1
        if supersede:
            assert any(op["action"]["kind"] == "calendar" and op["state"] == "stale" for op in feedback["operations"])
            assert not any((row.get("observed") or {}).get("availability") == "free" for batch in calls for row in batch)
            [item] = [op for op in feedback["operations"] if op["state"] == "awaiting_owner"]
            assert item["action"]["text"] == "收集书面意见"
            await service.feedback_action(ready["id"], **OWNER, request_id="approve-change", command=Command(kind="approve", ref=item["id"]))

            async def new_goal():
                updated = plans.get_plan(OWNER["project_slug"], OWNER["session_id"], plan["plan_id"])
                return updated if updated["items"][0]["goal"] == "收集书面意见" else None

            await until(new_goal)
        else:
            assert feedback["question"]["text"] == "是否同意这次改期？"
            assert any(op["action"]["kind"] == "calendar" and op["state"] == "done" for op in feedback["operations"])


async def test_independent_session_result_wakes_assessment_and_returns_report(runtime, isolated_home):
    from ginno_runtime.delegated_chat.feedback import Feedback
    from ginno_runtime.delegated_chat.feedback_contract import Command
    from ginno_runtime.plans import store as plans

    running, clock, shim, _, _ = runtime
    plan = plans.create_plan(OWNER["session_id"], slug=OWNER["project_slug"], title="联调", items=[
        {"item_id": "integration", "agent_type": "implementer", "goal": "认证接口联调"},
    ])
    calls = []

    async def assessor(context):
        calls.extend(context["new_observations"])
        source = next((row for row in context["new_observations"] if row["kind"] == "session_operation"), None)
        if source:
            assert source["observed"]["summary"] == "接口文档缺少鉴权字段"
            return {"reason": "等待补齐鉴权字段", "facts": [{"key": "auth", "text": "文档缺少鉴权字段",
                    "status": "pending", "refs": [source["ref"]]}], "actions": [{"kind": "pause_item",
                    "plan_id": plan["plan_id"], "item_id": "integration"}]}
        return {"reason": "继续等待"}

    async with running(feedback_factory=lambda service: Feedback(service, assessor)) as service:
        ready = await phase(service, await create(service, feedback={"adjust_plan": True}), "ready")
        await act(service, ready, "start", **draft_fields(ready))
        clock.advance(2)
        await phase(service, ready, "waiting")
        source = {"summary": "接口文档缺少鉴权字段", "status": "finished"}
        for _ in range(2):
            service.observe_operation(*OWNER.values(), "task:doc-read:finished", source)
        service.observe_operation(OWNER["project_slug"], "different-owner", "task:doc-read:finished", source)

        async def adjusted():
            snapshot = await service.get(ready["id"], **OWNER)
            view = snapshot["feedback"]
            return snapshot if any(op["state"] == "done" for op in view["operations"]) and not view["pending"] else None

        done = await until(adjusted)
        assert sum(row["kind"] == "session_operation" for row in calls) == 1
        assert done["feedback"]["facts"][0]["status"] == "pending"
        assert not plans.ready_items(plans.get_plan(OWNER["project_slug"], OWNER["session_id"], plan["plan_id"]))
        seq = next(event["seq"] for event in done["events"] if event["kind"] == "outgoing")
        for key in ("pin-1", "pin-2"):
            starred = await service.feedback_action(ready["id"], **OWNER, request_id=key, command=Command(kind="pin", ref=str(seq)))
        assert len(starred["feedback"]["highlights"]) == 1
        with pytest.raises(DelegatedChatNotFound):
            await service.feedback_action(ready["id"], **{**OWNER, "session_id": "wrong"},
                                          request_id="forged", command=Command(kind="pin", ref=str(seq)))
        ended = await act(service, starred, "end", expected_revision=starred["revision"])
        assert ended["feedback"]["final"]["refs"] == ["result"]
    async with running(feedback_factory=lambda service: Feedback(service, assessor)) as service:
        restored = await service.get(ready["id"], **OWNER)
        assert restored["feedback"]["final"] == ended["feedback"]["final"]
        assert restored["feedback"]["facts"] == done["feedback"]["facts"]
        assert len(restored["feedback"]["highlights"]) == 1
