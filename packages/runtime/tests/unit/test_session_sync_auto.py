

"""Automatic after-turn sync (session sync).

The two-device behaviour is in tests/e2e/test_session_sync.py. Here: the
switch itself, the hook, and the promise that it can never hurt a turn."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from ginno_runtime import server_shared
from ginno_runtime.session_sync import authority, auto, service
from ginno_runtime.session_meta import _find_meta

pytestmark = pytest.mark.unit

KEY = "sync_auto"
_REAL_THREAD = threading.Thread


class _FakeThread:
    """Stand-in for the sync-auto worker thread.

    ``auto.threading`` is the global ``threading`` module, so patching its
    ``Thread`` also catches threads unrelated to sync-auto that happen to be
    created while the test body runs. The one that broke CI (2026-12-20) is
    anyio's ``Runner`` teardown: ``shutdown_default_executor`` spins up a
    helper ``threading.Thread`` when the previous test's TestClient portal
    loop closes — on a slow runner that lands inside the *next* test's
    assertion window and inflates ``started`` (``assert 2 == 1``). The patch
    below therefore only records sync-auto's own thread
    (``name="ginno-sync-auto"``); anything else gets the real ``Thread``.
    """

    started: list = []

    def __init__(self, target, args=(), name=None, daemon=False):
        self.target, self.args, self.alive, self.ran = target, args, True, False
        _FakeThread.started.append(self)

    def start(self):
        _REAL_THREAD(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self.target(*self.args)
        finally:
            self.ran = True
            self.alive = False

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        deadline = time.monotonic() + (timeout or 60)
        while self.alive and time.monotonic() < deadline:
            time.sleep(0.01)


def _thread_gate(target, args=(), name=None, daemon=False):
    """``threading.Thread`` replacement: record sync-auto's worker, pass the rest through."""
    if name == "ginno-sync-auto":
        return _FakeThread(target, args, name, daemon)
    return _REAL_THREAD(target=target, args=args, name=name, daemon=daemon)


@pytest.fixture
def _thread(monkeypatch):
    _FakeThread.started = []
    monkeypatch.setattr(auto.threading, "Thread", _thread_gate)
    auto.THREADS.clear()
    auto.ACTIVE.clear()
    auto.LAST_OK.clear()
    return _FakeThread


def test_a_session_nobody_asked_to_sync_costs_nothing(client, seeded_session, _thread):
    slug, sid = seeded_session
    auto.on_turn_settled(sid)
    assert _thread.started == [] and auto.THREADS == {}


def test_switching_on_off_and_the_regression_that_off_really_off(client, seeded_session):
    slug, sid = seeded_session
    assert auto.clear_auto(sid) is False  # nothing to switch off
    assert auto.set_auto(sid, to_device_id="d1", to_device="linux", access="mirror") is True
    assert auto.config_of(_find_meta(sid)[0]) == {"to_device_id": "d1", "to_device": "linux",
                                                 "access": "mirror", "files": False}
    assert auto.clear_auto(sid) is True
    # The key is gone from the index — not left behind as None. (It used to be
    # patched to None, which the index patch silently drops: "off" kept syncing.)
    assert KEY not in _find_meta(sid)[0]
    assert auto.config_of(_find_meta(sid)[0]) is None
    assert auto.clear_auto(sid) is False
    assert auto.set_auto("no-such-session", to_device_id="d", to_device="x", access="follow") is False
    assert auto.config_of({"sync_auto": "junk"}) is None and auto.config_of(None) is None


def test_settling_a_synced_session_starts_the_send_and_flush_waits_for_it(create_session, _thread, monkeypatch):
    # A session that never ran a turn. `seeded_session` runs one, and its
    # "turn settled" notice can arrive AFTER this test switched auto-sync on —
    # on a slow CI runner that started a second send and broke the count.
    from ginno_runtime.testing.fake_model import script

    sid = create_session([script(text="unused")])
    # The fake send BLOCKS until released, so "the first send is still
    # running" is a fact of the test, not a race against a fast machine.
    gate = threading.Event()
    ran = []

    def slow_send(session_id):
        gate.wait(10)
        ran.append(session_id)
        return {"sent": True, "why": "accepted", "name": "linux"}

    monkeypatch.setattr(auto, "send_follow", slow_send)
    auto.set_auto(sid, to_device_id="d1", to_device="linux", access="follow")

    auto.on_turn_settled(sid)
    assert len(_thread.started) == 1
    auto.on_turn_settled(sid)  # still running: no second send for the same turn
    assert len(_thread.started) == 1

    gate.set()
    auto.flush(sid, timeout=10)  # what a short-lived CLI process does before exiting
    assert ran == [sid]
    assert sid not in auto.ACTIVE
    auto.on_turn_settled(sid)  # the NEXT turn starts a new one
    assert len(_thread.started) == 2
    gate.set()
    auto.flush(sid, timeout=10)
    assert ran == [sid, sid]


def test_the_hook_sits_before_the_anybody_watching_check(client, seeded_session, monkeypatch):
    """A turn run headless has no socket. The automatic sync must still hear
    about its end — it is exactly the turn another device is waiting for."""
    slug, sid = seeded_session
    # "Nobody is watching" as far as this session is concerned.
    monkeypatch.setitem(server_shared._SESSION_WS, sid, [])
    heard = []
    monkeypatch.setattr(auto, "on_turn_settled", heard.append)
    server_shared.notify_turn_settled(sid)
    assert heard == [sid]


def test_a_broken_hook_cannot_break_the_turn(client, seeded_session, monkeypatch):
    slug, sid = seeded_session

    def boom(_sid):
        raise RuntimeError("hook exploded")

    monkeypatch.setattr(auto, "on_turn_settled", boom)
    server_shared.notify_turn_settled(sid)  # must not raise


def test_send_follow_explains_why_it_did_not_send(client, seeded_session, monkeypatch):
    slug, sid = seeded_session
    assert auto.send_follow(sid) == {"sent": False, "why": "off"}
    auto.set_auto(sid, to_device_id="not-paired", to_device="linux", access="mirror")
    # Not paired any more: say so, with the name, instead of raising.
    assert auto.send_follow(sid)["why"] == "unpaired"
    # A read-only mirror is not executed here; there is nothing of ours to push.
    auto.set_auto(sid, to_device_id="d1", to_device="linux", access="mirror")
    monkeypatch.setattr(authority, "readonly_reason", lambda s: "sync_readonly")
    assert auto.send_follow(sid)["why"] == "mirror"
    monkeypatch.setattr(authority, "readonly_reason", lambda s: None)


def test_after_send_remembers_the_switch_only_when_the_offer_was_taken(client, seeded_session):
    slug, sid = seeded_session
    state = service.State()
    peer = {"name": "linux", "device_id": "d1"}
    assert service.after_send(state, sid, peer, {"state": "rejected"}, auto="follow")["auto"] is False
    assert auto.config_of(_find_meta(sid)[0]) is None
    assert service.after_send(state, sid, peer, {"state": "pending"}, auto="mirror")["auto"] is True
    assert auto.config_of(_find_meta(sid)[0])["access"] == "mirror"  # a later hand-accept still applies
    assert service.after_send(state, sid, peer, {"state": "accepted"})["auto"] is False  # stays as set


def test_failures_are_reported_once_not_after_every_turn(client, seeded_session, capsys):
    slug, sid = seeded_session
    auto.LAST_OK.clear()
    seen = []
    monkey_push = seen.append
    import ginno_runtime.server_shared as shared

    orig = shared._push_session_event

    async def fake(sid_, event, data, tid=None):
        monkey_push((event, data.get("i18n_key"), data.get("kind")))
        return await orig(sid_, event, data, tid) if False else None

    shared._push_session_event = fake
    try:
        down = {"sent": False, "why": "PEER_UNREACHABLE", "name": "linux", "reason": "对方没有响应"}
        up = {"sent": True, "why": "accepted", "name": "linux"}
        asyncio.run(auto._report(sid, down))
        asyncio.run(auto._report(sid, down))  # still down: silent
        asyncio.run(auto._report(sid, {"sent": False, "why": "off"}))  # nothing to name: silent
        asyncio.run(auto._report(sid, up))
        asyncio.run(auto._report(sid, up))
        asyncio.run(auto._report(sid, down))  # down again: said again
        asyncio.run(auto._report(sid, {"sent": False, "why": "unpaired", "name": "linux"}))
    finally:
        shared._push_session_event = orig
    # The last one (unpaired) is still "down": already said, so silent again.
    assert seen == [("notice", "stream.sync_auto_failed", "warning"),
                    ("notice", "stream.sync_auto_restored", "info"),
                    ("notice", "stream.sync_auto_failed", "warning")]
    auto.LAST_OK.clear()
