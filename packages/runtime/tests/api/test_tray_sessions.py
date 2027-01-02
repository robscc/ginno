"""Tray lightweight session query: same filter/sort semantics as the shell's
old /api/sessions consumer, but max 12 rows and only the fields the panel uses."""

from __future__ import annotations

import time

import pytest

from ginno_runtime.api.tray import TRAY_SESSION_LIMIT
from ginno_runtime.session_meta import _session_meta_upsert

pytestmark = pytest.mark.api

TRAY_FIELDS = {"id", "title", "type", "model", "agent_id", "updated", "schedule_run_id"}


def _seed(sid: str, **kw) -> None:
    meta = {
        "id": sid,
        "title": f"title-{sid}",
        "type": "chat",
        "model": "gpt",
        "created": 1.0,
        "updated": 10.0,
    }
    meta.update(kw)
    _session_meta_upsert("default", meta)


def test_tray_sessions_filters_sorts_trims_and_projects(client):
    now = time.time()
    _seed("old", updated=now - 500)
    _seed("archived", updated=now + 10, archived=True)
    _seed("", updated=now + 20)
    _seed("tie-a", updated=now + 100)
    _seed("tie-b", updated=now + 100)
    for i in range(20):
        _seed(f"s{i:02d}", updated=now - i, agent_id=f"agent-{i}" if i == 0 else None,
              schedule_run_id="run-1" if i == 0 else None, extra="large field")

    r = client.get("/api/tray/sessions?project_slug=default")
    assert r.status_code == 200
    body = r.json()
    rows = body["sessions"]
    assert body["ok"] is True and body["limit"] == TRAY_SESSION_LIMIT
    assert len(rows) == 12
    ids = [row["id"] for row in rows]
    # `_session_meta_upsert` prepends, so equal `updated` keeps index order
    # (tie-b was seeded after tie-a and sits earlier in the index).
    assert ids[0] == "tie-b" and ids[1] == "tie-a", "stable order for equal updated"
    assert "archived" not in ids and "" not in ids and "old" not in ids
    assert ids[2:] == [f"s{i:02d}" for i in range(10)]
    assert all(set(row) == TRAY_FIELDS for row in rows)
    assert all("extra" not in row for row in rows)
    first = rows[0]
    assert first["title"] == "title-tie-b"
    assert first["type"] == "chat" and first["model"] == "gpt"
    assert first["updated"] == now + 100


def test_tray_sessions_matches_full_api_filter_sort_semantics(client):
    now = time.time()
    for i, (sid, updated, archived) in enumerate([
        ("a", now - 3, False),
        ("b", now + 1, True),
        ("c", now - 1, False),
        ("", now + 5, False),
        ("d", now - 2, False),
    ]):
        _seed(sid, updated=updated, archived=archived)

    full = client.get("/api/sessions?project_slug=default").json()
    expected = sorted(
        (s for s in full if not s.get("archived") and s.get("id")),
        key=lambda s: s.get("updated") or 0,
        reverse=True,
    )[:12]
    tray = client.get("/api/tray/sessions?project_slug=default").json()["sessions"]
    assert [r["id"] for r in tray] == [r["id"] for r in expected]
    for t, e in zip(tray, expected):
        assert t["id"] == e["id"]
        assert t["title"] == (e.get("title") or "")
        assert t["type"] == (e.get("type") or "")
        assert t["model"] == (e.get("model") or "")
        assert t["agent_id"] == e.get("agent_id")
        assert t["schedule_run_id"] == e.get("schedule_run_id")
        assert t["updated"] == float(e.get("updated") or 0)


def test_tray_sessions_rejects_limit_above_ceiling_and_other_projects_are_empty(client):
    _seed("a", updated=1.0)
    assert client.get("/api/tray/sessions?limit=13").status_code == 422
    assert client.get("/api/tray/sessions?limit=0").status_code == 422
    other = client.get("/api/tray/sessions?project_slug=other").json()["sessions"]
    assert other == []


def test_tray_sessions_route_is_in_openapi(client):
    from ginno_runtime import server

    spec = server.app.openapi()
    assert "/api/tray/sessions" in spec["paths"]
    assert "get" in spec["paths"]["/api/tray/sessions"]


def test_tray_sessions_empty_home_is_empty(client):
    r = client.get("/api/tray/sessions")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "sessions": [], "limit": TRAY_SESSION_LIMIT}


def test_running_panel_matches_badge_including_children_side_questions_and_detached(client, monkeypatch):
    from types import SimpleNamespace

    from ginno_runtime import server_shared
    from ginno_runtime.api.stream import side_question

    ids = ["main", "child-1", "child-2", "scheduled", "paused"]
    for index, sid in enumerate(ids):
        _seed(sid, title="Same title", type="subagent" if sid.startswith("child") else sid,
              schedule_run_id="run-1" if sid == "scheduled" else None)
        monkeypatch.setitem(server_shared._RUNNING_TURNS, sid, f"turn-{sid}")
        monkeypatch.setitem(server_shared._RUNNING_TURNS_AT, sid, time.time() - index)
    monkeypatch.setattr(server_shared, "_PENDING_RESUME", {"paused"})
    for sid in ("main", "side"):
        monkeypatch.setitem(side_question._ACTIVE, sid, SimpleNamespace(task=SimpleNamespace(done=lambda: False)))
    monkeypatch.setitem(server_shared._SESSIONS, "scheduled", {"type": "scheduled", "title": "Stale"})
    records = [
        {"id": "t_a", "title": "Build", "command": "private", "status": "running"},
        {"id": "t_b", "title": "Check", "status": "running", "detached": True},
        {"id": "t_done", "status": "finished"},
    ]
    monkeypatch.setattr("ginno_runtime.api.badge.get_registry", lambda: SimpleNamespace(list=lambda: records))
    report = client.get("/api/tray/running").json()
    badge = client.get("/api/badge").json()
    assert report["count"] == badge["running_sessions"] + badge["running_tasks"] == 7
    assert [r["id"] for r in report["sessions"]] == [*ids[:-1], "side"]
    assert [r["id"] for r in report["waiting"]] == ["paused"]
    assert [r["kind"] for r in report["sessions"]] == ["main", "subagent", "subagent", "scheduled", "side_question"]
    assert report["sessions"][3]["schedule_run_id"] == "run-1"
    assert report["sessions"][3]["title"] == "Same title"
    assert report["tasks"] == [{"id": "t_a", "title": "Build"}, {"id": "t_b", "title": "Check"}]
    records[1]["status"] = "finished"
    assert client.get("/api/tray/running").json()["count"] == 6
