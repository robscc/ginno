"""Directed relation edits against isolated on-disk project indexes."""

import asyncio

import pytest

from ginno_runtime import paths, server_shared as shared, session_meta as sm
from ginno_runtime import session_relations as relations, subagent_scheduler as sched
from ginno_runtime.session_links import backfill_linked_stamps, linked_report, stamp_link
from ginno_runtime.subagent_scheduler import runner
from ginno_runtime.worker_bus import relay, watch
from ginno_runtime.worker_bus.deliver import _stamp_assign_links

pytestmark = pytest.mark.api
DIRECTIONS = ("assigned", "assigned_me", "watching", "watching_me")


def seed(sid, slug="default", **fields):
    sm._session_meta_upsert(slug, {"id": sid, "title": "same-name", "updated": 123, **fields})


def rows(sid="a"):
    report = linked_report(sid)
    result = {r["id"]: r for r in report["relations"]}
    assert len(result) == len(report["relations"])
    return result


def subscribe(client, a, b, mode="digest"):
    response = client.post(f"/api/sessions/{a}/subscriptions", json={"target": b, "want": mode})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_independent_edges_and_reload(client, monkeypatch, direction):
    for sid, slug in [("a", "default"), ("b", "other"), ("c", "default")]:
        seed(sid, slug, type="subagent", subagent={"status": "running", "goal": sid})
        monkeypatch.setitem(shared._SESSIONS, sid, {"project_slug": slug})
    for a, b in [("a", "b"), ("b", "a"), ("a", "c")]:
        _stamp_assign_links(a, b)
        subscribe(client, a, b)
    subscribe(client, "a", "b", "terminal")
    history = paths.session_index_path("other").with_name("b.jsonl")
    history.write_bytes(b'{"id":"unchanged"}\n')
    monkeypatch.setitem(shared._RUNNING_TURNS, "b", "live-turn")
    monkeypatch.setitem(
        shared._STEER_STASH,
        "b",
        [
            {
                "steer_id": "job",
                "extra_kwargs": {"ginno_worker_msg": {"from": "a", "kind": "assign"}},
            }
        ],
    )
    before = rows()
    assert set(before) == {"b", "c"}
    assert all(before["b"][d] for d in DIRECTIONS)
    assert set(before["b"]["actions"]) == set(DIRECTIONS)
    assert [m["want"] for m in before["b"]["subscriptions"]] == ["digest", "terminal"]
    assert [m["want"] for m in before["b"]["incoming_subscriptions"]] == ["digest"]
    assert client.get("/api/sessions/a/linked").json()["incoming"][0]["rel"] == "watching_me"
    url = f"/api/sessions/a/relations/b/{direction}"
    assert client.delete(url).json() == {
        "ok": True,
        "target": "b",
        "relation": direction,
        "removed": 2 if direction == "watching" else 1,
    }
    assert client.delete(url).json()["removed"] == 0
    after = rows()
    assert after["c"] == before["c"]
    for d in DIRECTIONS:
        assert after["b"][d] is (d != direction)
        inverse = d.removesuffix("_me") if d.endswith("_me") else d + "_me"
        assert rows("b")["a"][inverse] is (d != direction)
    assert history.read_bytes() == b'{"id":"unchanged"}\n'
    assert shared._RUNNING_TURNS["b"] == "live-turn"
    assert [m["steer_id"] for m in shared._STEER_STASH["b"]] == ["job"]
    for sid in ("a", "b"):
        meta = sm._find_meta(sid)[0]
        assert meta["updated"] == 123 and meta["subagent"] == {"status": "running", "goal": sid}
        for k in ("linked_auto", "in_links", "subscribers"):
            assert shared._SESSIONS[sid].get(k, []) == meta.get(k, [])
        shared._SESSIONS.pop(sid)
    sm._IDX_CACHE.clear()
    watch.reconcile_subscriptions()
    assert backfill_linked_stamps() == 0
    assert rows()["b"] == after["b"]
    if direction.startswith("assigned"):
        _stamp_assign_links(*(("a", "b") if direction == "assigned" else ("b", "a")))
    else:
        subscribe(client, *(("a", "b") if direction == "watching" else ("b", "a")))
    assert all(rows()["b"][d] for d in DIRECTIONS)


def test_stop_returns_recalls_only_tagged_buffers(client, monkeypatch):
    seed("a")
    seed("b")
    subscribe(client, "b", "a")
    tags = [
        {"ginno_worker_msg": {"kind": kind, "from": "a"}}
        for kind in ["digest", "result", "error", "question", "assign"]
    ]
    tags.extend(
        [{"ginno_subagent_result": "a"}, {"ginno_worker_msg": {"kind": "digest", "from": "c"}}]
    )
    monkeypatch.setitem(
        shared._STEER_STASH,
        "b",
        [{"steer_id": str(i), "extra_kwargs": tag} for i, tag in enumerate(tags)],
    )
    monkeypatch.setitem(sched._PENDING_INJECTIONS, "b", [{"extra": tag} for tag in tags])
    monkeypatch.setattr(
        relay, "_PENDING_RELAY", {"q": {"worker_sid": "a", "subscribers": ["b", "c"]}}
    )
    assert client.delete("/api/sessions/a/relations/b/watching_me").json()["removed"] == 1
    assert [e["extra_kwargs"] for e in shared._STEER_STASH["b"]] == tags[4:]
    assert [e["extra"] for e in sched._PENDING_INJECTIONS["b"]] == tags[4:]
    relay._PENDING_RELAY.clear()
    relay.load_state()
    assert relay._PENDING_RELAY["q"]["subscribers"] == ["c"]


def test_delete_and_two_legacy_orphans(client, monkeypatch):
    seed("a", subscribers=[{"session_id": "missing2", "want": "digest"}])
    seed("b", "other")
    seed("c", "other")
    stamp_link("a", "missing1", "assigned")
    _stamp_assign_links("a", "b")
    _stamp_assign_links("b", "a")
    subscribe(client, "b", "a")
    subscribe(client, "a", "c")
    assert client.delete("/api/sessions/b").status_code == 200
    assert set(rows()) == {"missing1", "missing2", "c"}
    assert rows()["c"]["live_status"] == "unknown"
    assert rows()["c"]["state"] == "available"
    assert client.delete("/api/sessions/a/relations/c/orphan").status_code == 409
    for peer in ["missing1", "missing2"]:
        url = f"/api/sessions/a/relations/{peer}/orphan"
        assert rows()[peer]["state"] == "missing"
        assert rows()[peer]["actions"] == ["orphan"]
        monkeypatch.setitem(shared._SESSIONS, peer, {"project_slug": "other"})
        assert client.delete(url).status_code == 409
        shared._SESSIONS.pop(peer)
        assert client.delete(url).json()["removed"] == 1
        assert client.delete(url).json()["removed"] == 0
    assert set(rows()) == {"c"}
    assert "a" not in watch._WATCHED
    sm._IDX_CACHE.clear()
    backfill_linked_stamps()
    assert set(rows()) == {"c"}


def test_exact_ids_conflict_and_unavailable_index(client):
    seed("a")
    seed("b", "other", title="unique")
    subscribe(client, "a", "b")
    assert (
        client.post("/api/sessions/a/subscriptions", json={"target": "unique"}).status_code == 400
    )
    assert client.delete("/api/sessions/a/relations/unique/watching").status_code == 404
    assert client.delete("/api/sessions/a/relations/a/watching").status_code == 400
    assert client.delete("/api/sessions/a/relations/b/all").status_code == 422
    p = paths.session_index_path("other")
    original = p.read_bytes()
    for corrupt in [b"{", b"", b"{}"]:
        p.write_bytes(corrupt)
        assert rows()["b"]["state"] == "unavailable"
        assert not rows()["b"]["actions"]
        assert client.delete("/api/sessions/a/relations/b/orphan").status_code == 503
    p.write_bytes(original)
    assert rows()["b"]["watching"]
    seed("b", "duplicate")
    assert client.delete("/api/sessions/a/relations/b/watching").status_code == 409
    assert [s["session_id"] for s in sm._session_meta_list("other")[0]["subscribers"]] == ["a"]


@pytest.mark.parametrize("endpoint", ["a", "b"])
@pytest.mark.parametrize(
    "lock",
    [
        {"sync_import": {"readonly": True}},
        {"sync_authority": {"lineage": "host/id", "writable": False}},
    ],
)
def test_readonly_either_end(client, endpoint, lock):
    seed("a")
    seed("b")
    subscribe(client, "a", "b")
    sm._session_meta_patch("default", endpoint, lock)
    before = sm._session_meta_list("default")
    assert rows()["b"]["readonly"] and not rows()["b"]["actions"]
    assert client.post("/api/sessions/a/subscriptions", json={"target": "b"}).status_code == 403
    assert client.delete("/api/sessions/a/subscriptions/b").status_code == 403
    assert client.delete("/api/sessions/b/relations/a/watching_me").status_code == 403
    assert sm._session_meta_list("default") == before


def test_cross_project_failure_compensates(client, monkeypatch):
    seed("a")
    seed("b", "other")
    _stamp_assign_links("a", "b")
    writes = []

    def write(slug, items):
        writes.append(slug)
        if slug == "other":
            raise OSError("simulated")
        sm._write_index(slug, items)

    monkeypatch.setattr(relations, "_write_index", write)
    assert client.delete("/api/sessions/a/relations/b/assigned").status_code == 503
    assert writes == ["default", "other", "default"]
    assert rows()["b"]["assigned"] and rows("b")["a"]["assigned_me"]


@pytest.mark.asyncio
async def test_recall_while_wake_waits_for_turn_lock(isolated_home, monkeypatch):
    seed("a")
    seed("b")
    await watch.watch_worker("b", "a", "digest")
    monkeypatch.setitem(shared._SESSIONS, "b", {"project_slug": "default"})
    monkeypatch.setitem(
        sched._PENDING_INJECTIONS,
        "b",
        [
            {
                "child_id": "a",
                "text": "secret",
                "extra": {"ginno_worker_msg": {"kind": "digest", "from": "a"}},
            },
            {"child_id": "a", "text": "structural", "extra": {}},
        ],
    )
    tasks = []

    def spawn(coro):
        tasks.append(asyncio.create_task(coro))
        return tasks[-1]

    monkeypatch.setattr(sched, "spawn_bg", spawn)
    async with runner._turn_lock_of("b"):
        await runner._flush_injections("b")
        assert "b" in runner._WAKING_BATCHES
        await relations.unlink("a", "b", "watching_me")
        monkeypatch.setitem(shared._RUNNING_TURNS, "b", "live-turn")
    assert await tasks[0] == "steered"
    assert [e["text"] for e in shared._STEER_STASH.pop("b")] == ["structural"]


def test_restart_only_prunes_confirmed_purges(isolated_home, monkeypatch):
    from ginno_runtime import maintenance

    seed(
        "a",
        linked_auto=[
            {"id": sid, "rel": "watching"} for sid in ("deleted", "legacy", "live", "cross")
        ],
        in_links=[{"id": "deleted", "rel": "assigned-by"}],
        subscribers=[{"session_id": "deleted", "want": "digest"}],
    )
    seed("cross", "another", subscribers=[{"session_id": "a", "want": "digest"}])
    monkeypatch.setitem(shared._SESSIONS, "live", {"project_slug": "another"})
    maintenance._write_state({"empty_sessions_purged_ids": ["deleted", "live", "cross"]})
    watch.reconcile_subscriptions()
    backfill_linked_stamps()
    assert set(rows()) == {"legacy", "cross", "live"}
    assert rows()["cross"]["watching"] and rows()["cross"]["live_status"] == "unknown"
    assert rows()["live"]["state"] == "unavailable"
    assert rows()["legacy"]["actions"] == ["orphan"]
    assert "a" not in watch._WATCHED
    assert "cross" in watch._WATCHED


def test_same_project_single_write_and_noop(client, monkeypatch):
    seed("a")
    seed("b")
    writes = []

    def write(slug, items):
        writes.append(slug)
        sm._write_index(slug, items)

    monkeypatch.setattr(relations, "_write_index", write)
    _stamp_assign_links("a", "b")
    assert writes == ["default"]
    url = "/api/sessions/a/relations/b/assigned"
    assert client.delete(url).json()["removed"] == 1
    assert client.delete(url).json()["removed"] == 0
    assert writes == ["default", "default"]
    assert not rows() and not rows("b")


def test_stale_stamp_can_be_cleared_without_subscription(client):
    seed("a")
    seed("b")
    stamp_link("a", "b", "watching")
    assert rows()["b"]["stale_watch"] and rows()["b"]["actions"] == ["watching"]
    assert client.delete("/api/sessions/a/relations/b/watching").status_code == 200
    assert not rows()


@pytest.mark.asyncio
async def test_stale_relay_snapshot_cannot_restore_cancelled_watch(isolated_home, monkeypatch):
    from unittest.mock import AsyncMock

    seed("a", subscribers=[{"session_id": "c", "want": "digest"}])
    entry = {"worker_sid": "a", "qid": "q", "subscribers": ["b", "c"]}
    monkeypatch.setattr(relay, "_PENDING_RELAY", {"q": entry})
    inject = AsyncMock()
    monkeypatch.setattr(sched, "_inject_result", inject)
    monkeypatch.setattr(relay, "_push_session_event", AsyncMock())
    await relay._push_to_subscribers(entry, reminder=True)
    assert [call.args[0] for call in inject.await_args_list] == ["c"]
    assert entry["subscribers"] == ["c"]
    relay._PENDING_RELAY.clear()
    await relay._push_to_subscribers(entry, reminder=True)
    assert inject.await_count == 1


def test_external_replace_rejects_stale_snapshot(client, monkeypatch):
    seed("a")
    seed("b")
    _stamp_assign_links("a", "b")
    commit = relations.IndexEdit.commit

    def race(edit):
        sm._session_meta_patch("default", "a", {"title": "concurrent edit"})
        commit(edit)

    monkeypatch.setattr(relations.IndexEdit, "commit", race)
    assert client.delete("/api/sessions/a/relations/b/assigned").status_code == 409
    assert rows()["b"]["assigned"] and rows("b")["a"]["assigned_me"]
    assert sm._find_meta("a")[0]["title"] == "concurrent edit"


def test_stale_cleanup_rechecks_new_subscription(client, monkeypatch):
    for sid in ("a", "b"):
        seed(sid)
        monkeypatch.setitem(shared._SESSIONS, sid, {"project_slug": "default"})
    stamp_link("a", "b", "watching")
    assert rows()["b"]["stale_watch"]
    subscribe(client, "a", "b")
    url = "/api/sessions/a/relations/b/watching?stale_only=true"
    response = client.delete(url)
    assert response.status_code == 409, response.text
    assert rows()["b"]["watching"]


def test_stale_cleanup_rejects_unknown_peer(client, monkeypatch):
    seed("a")
    seed("b")
    stamp_link("a", "b", "watching")
    url = "/api/sessions/a/relations/b/watching?stale_only=true"
    assert client.delete(url).status_code == 409
    assert rows()["b"]["stale_watch"]
    monkeypatch.setitem(shared._SESSIONS, "b", {"project_slug": "default"})
    assert client.delete(url).json()["removed"] == 1
    assert not rows()


@pytest.mark.parametrize("marker", [{"channel": "wecom"}, {"type": "channel", "channel": "wecom"}])
def test_stop_local_updates_to_channel_without_editing_it(client, marker):
    seed("a", subscribers=[{"session_id": "c", "want": "digest"}],
         in_links=[{"id": "c", "rel": "assigned-by"}])
    seed("c", "channels", linked_auto=[{"id": "a", "rel": "assigned"}], **marker)
    before = paths.session_index_path("channels").read_bytes()
    row = rows()["c"]
    assert row["readonly"] and row["watching_me"] and row["assigned_me"]
    assert row["actions"] == ["watching_me"]
    assert client.delete("/api/sessions/c/relations/a/watching").status_code == 403
    assert client.delete("/api/sessions/a/relations/c/assigned_me").status_code == 403
    url = "/api/sessions/a/relations/c/watching_me"
    assert client.delete(url).json()["removed"] == 1
    assert client.delete(url).json()["removed"] == 0
    sm._IDX_CACHE.clear()
    after = rows()["c"]
    assert not after["watching_me"] and after["assigned_me"] and not after["actions"]
    assert paths.session_index_path("channels").read_bytes() == before


def test_channel_worker_can_cancel_own_watch_but_desktop_cannot_impersonate_it(client):
    seed("a")
    seed("c", channel="wecom", type="channel")
    result = asyncio.run(watch.watch_worker("c", "a", "digest"))
    assert result["watched"] and rows()["c"]["watching_me"]
    assert client.delete("/api/sessions/c/subscriptions/a").status_code == 403
    assert client.post("/api/sessions/c/subscriptions", json={"target": "a", "want": "cancel"}).status_code == 403
    assert rows()["c"]["watching_me"]
    result = asyncio.run(watch.watch_worker("c", "a", "cancel"))
    assert result["ok"] and result["removed"] == 1
    assert not rows() and not rows("c")


def test_stop_on_executor_lost_worker_clears_stale_marker(client):
    """失联（registry.STALE）的 worker 没有进程可停：stop 落到清失联标记
    （mode=stale, cleared），而不是 idle 空转——面板对 stale 行给了「停止任务」。"""
    from ginno_runtime.worker_bus import project_status

    seed("w", type="scheduled", worker_stale={"reason": "restart", "at": 5, "last_hb": 4})
    assert project_status("w") == "stale"
    response = client.post("/api/sessions/w/stop")
    assert response.status_code == 202, response.text
    assert response.json() == {"stopped": True, "mode": "stale", "cleared": ["w"]}
    assert "worker_stale" not in sm._find_meta("w")[0]
    assert project_status("w") == "unknown"
    # 再停一次：已不失联 → 普通 idle 空转。
    assert client.post("/api/sessions/w/stop").json() == {"stopped": True, "mode": "idle"}


def test_stop_on_live_worker_keeps_running_shape(client, monkeypatch):
    monkeypatch.setitem(shared._RUNNING_TURNS, "a", "turn-1")
    monkeypatch.setattr(shared, "_TURN_STOP", {})
    seed("a")
    response = client.post("/api/sessions/a/stop")
    assert response.status_code == 202
    assert response.json() == {"stopped": True, "mode": "running"}

