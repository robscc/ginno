"""团队记忆 API（api/team_memory.py）：候选审核确认 + 私有条目授权（P06 × P08）。"""

from __future__ import annotations

import pytest

from ginno_runtime import paths
from ginno_runtime.memory.capture import capture_turn
from ginno_runtime.memory.scope import resolve_scope
from ginno_runtime.memory.store import agent_store
from ginno_runtime.server_shared import _SESSIONS
from ginno_runtime.teams import store as team_store

pytestmark = pytest.mark.api


@pytest.fixture
def team():
    _SESSIONS["tm-main"] = {"agent_id": "dev", "type": "team"}
    t = team_store.create_team("tm", "default", "tm-main")
    _SESSIONS["tm-m"] = {"agent_id": "writer", "type": "team-member", "parent_session_id": "tm-main"}
    m = team_store.add_member(t["id"], "writer", "tm-m")
    return t, m


def _base(t):
    return f"/api/teams/{t['id']}"


def test_grant_is_per_member_per_entry_and_needs_confirm(client, team):
    t, m = team
    keep = agent_store("writer").create("SENTINEL-W granted fact", actor="user")
    hidden = agent_store("writer").create("SENTINEL-W2 never granted", actor="user")
    url = f"{_base(t)}/members/{m['instance_id']}/private-memory"
    assert client.put(url, json={"entries": [keep.id]}).status_code == 400            # confirm_required
    bad = client.put(url, json={"entries": ["nope"], "confirm": True})
    assert bad.status_code == 422 and bad.json()["code"] == "unknown_entries"
    assert client.put(url, json={"entries": keep.id, "confirm": True}).status_code == 422
    assert client.put(f"{_base(t)}/members/ai_nope/private-memory", json={"entries": [], "confirm": True}).status_code == 404
    ok = client.put(url, json={"entries": [keep.id, keep.id], "confirm": True})
    assert ok.status_code == 200 and ok.json()["granted"] == [keep.id]
    view = client.get(f"{_base(t)}/private-memory").json()
    assert [g["scope"] for g in view["grants"]] == ["main", f"member:{m['instance_id']}"]
    assert view["grants"][1]["entries"] == [keep.id] and view["grants"][0]["entries"] == []
    # 授权 ≠ 开读：角色总开关 team_private 仍为 false → 不读
    assert resolve_scope("tm-m", actor_agent_id="writer").read_private is False
    from ginno_runtime.agents import registry as agents_reg
    agents_reg.ensure_seeded()
    agents_reg.update_agent("writer", {"memory_policy": {"team_private": True}})
    s = resolve_scope("tm-m", actor_agent_id="writer")
    assert s.read_private and s.private_grant == (keep.id,) and hidden.id not in s.private_grant
    # 列表里只剩现存条目：删掉授权条目后授权自动失效，传空列表即撤销
    agents_reg.update_agent("writer", {"memory_policy": {"team_private": False}})
    assert client.put(url, json={"entries": [], "confirm": True}).json()["granted"] == []
    assert resolve_scope("tm-m", actor_agent_id="writer").private_grant == ()
    assert client.put("/api/teams/t_nope/private-memory", json={"entries": [], "confirm": True}).status_code == 404


def test_candidate_review_endpoints(client, team):
    t, m = team
    s = resolve_scope("tm-m", actor_agent_id="writer")
    assert capture_turn(s, "tm-m", "candidate one", turn_id="t1") is True
    base = f"{_base(t)}/memory-candidates"
    assert client.get("/api/teams/t_nope/memory-candidates").status_code == 404
    rows = client.get(base).json()
    assert rows["total"] == 1 and rows["candidates"][0]["content"] == "candidate one"
    cid = rows["candidates"][0]["id"]
    assert client.post(f"{base}/review", json={"ids": []}).status_code == 422
    assert client.post(f"{base}/review", json={"ids": [cid], "action": "accept"}).status_code == 400
    unknown = client.post(f"{base}/review", json={"ids": ["zzz"], "action": "reject"})
    assert unknown.status_code == 409 and unknown.json()["code"] == "unknown_or_resolved_candidates"
    # 默认接受 → 实例 notes；TEAM.md 不动
    ok = client.post(f"{base}/review", json={"ids": [cid], "action": "accept", "confirm": True}).json()
    assert ok["ok"] and ok["pending"] == 0
    notes = paths.team_member_notes_dir(t["id"], m["instance_id"]) / "notes.md"
    assert notes.read_text(encoding="utf-8") == "- candidate one\n" and not paths.team_md_path(t["id"]).exists()
    assert client.get(base).json()["candidates"] == []
