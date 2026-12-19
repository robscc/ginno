"""私有记忆管理 API（agent-product-review 技术方案 §3 memories/drafts/memory-usage）。"""

from __future__ import annotations

import pytest

from ginno_runtime import paths
from ginno_runtime.memory import pool
from ginno_runtime.server_shared import _SESSIONS

pytestmark = pytest.mark.api

URL = "/api/agents/dev/memories"


def _create(client, text="dev private fact", **extra):
    r = client.post(URL, json={"text": text, **extra})
    assert r.status_code == 200 and r.json()["ok"], r.text
    return r.json()["entry"]


def test_crud_with_etag_and_if_match(client):
    listing = client.get(URL)
    assert listing.status_code == 200 and listing.json()["total"] == 0
    etag = listing.headers["ETag"]
    assert client.get(URL, headers={"If-None-Match": etag}).status_code == 304
    assert listing.headers["Cache-Control"] == "no-cache"
    # 只写池不改条目 → 列表 ETag 必须变化（否则浏览器 304 复用旧的 pool_entries）
    pool.append_to_pool("s", "dev", "sample", target="agent")
    after_pool = client.get(URL, headers={"If-None-Match": etag})
    assert after_pool.status_code == 200 and after_pool.json()["pool_entries"] == 1 and after_pool.headers["ETag"] != etag
    entry = _create(client, pinned=True)
    assert len(entry["id"]) == 32 and entry["revision"] == 1 and entry["actor"] == "user" and entry["pinned"] is True
    body = (paths.agents_dir() / "dev" / "memory" / f"{entry['id']}.md").read_text(encoding="utf-8")
    assert body.startswith(f"---\nid: {entry['id']}\nrevision: 1\n") and "dev private fact" in body
    # 投影块写进 MEMORY.md
    assert entry["id"] in paths.agent_memory_index_path("dev").read_text(encoding="utf-8")
    # PATCH 不带 If-Match 可以；带过期版本 → 409 结构化错误
    ok = client.patch(f"{URL}/{entry['id']}", json={"text": "edited"}, headers={"If-Match": '"1"'})
    assert ok.status_code == 200 and ok.json()["entry"]["revision"] == 2
    stale = client.patch(f"{URL}/{entry['id']}", json={"text": "stale"}, headers={"If-Match": '"1"'})
    assert stale.status_code == 409
    assert stale.json() == {"code": "revision_conflict", "message": "entry changed since it was read",
                            "current_revision": 2, "retryable": True}
    assert client.get(URL).json()["entries"][0]["text"] == "edited"
    # 校验
    assert client.post(URL, json={"text": ""}).status_code == 422
    assert client.patch(f"{URL}/{entry['id']}", json={}).status_code == 422
    assert client.patch(f"{URL}/{entry['id']}", json={"text": "x"}, headers={"If-Match": "abc"}).status_code == 400
    # 跨范围 / 不存在 → 统一 404
    assert client.get("/api/agents/ghost/memories").status_code == 404
    assert client.get("/api/agents/../x/memories").status_code in (404, 400)



def test_delete_is_soft_and_blocks_revival(client):
    entry = _create(client)
    assert client.delete(f"{URL}/{entry['id']}", headers={"If-Match": '"9"'}).status_code == 409
    gone = client.delete(f"{URL}/{entry['id']}", headers={"If-Match": '"1"'})
    assert gone.status_code == 200 and gone.json() == {"ok": True, "deleted": entry["id"]}
    assert client.get(URL).json()["total"] == 0
    # 文件保留（可审计），墓碑挡住同 id 复活与旧草稿
    assert (paths.agents_dir() / "dev" / "memory" / f"{entry['id']}.md").exists()
    assert entry["id"] in (paths.agents_dir() / "dev" / ".memory" / "state.json").read_text(encoding="utf-8")
    assert entry["id"] not in paths.agent_memory_index_path("dev").read_text(encoding="utf-8")
    assert client.delete(f"{URL}/{entry['id']}").status_code == 404


def test_share_requires_confirm_and_writes_global_once(client):
    entry = _create(client)
    assert client.post(f"{URL}/{entry['id']}/share", json={}).status_code == 400
    first = client.post(f"{URL}/{entry['id']}/share", json={"confirm": True})
    assert first.status_code == 200 and first.json()["duplicate"] is False
    again = client.post(f"{URL}/{entry['id']}/share", json={"confirm": True})
    assert again.json()["duplicate"] is True
    text = paths.memory_index_path().read_text(encoding="utf-8")
    assert text.count("dev private fact") == 1


def test_legacy_import_endpoint(client):
    entry_dir = paths.agents_dir() / "dev" / "memory"
    entry_dir.mkdir(parents=True, exist_ok=True)
    (entry_dir / "old.md").write_text("old hand notes\n", encoding="utf-8")
    rows = client.get(URL).json()["entries"]
    assert [r["id"] for r in rows] == ["old"] and rows[0]["legacy"] is True
    assert client.patch(f"{URL}/old", json={"text": "edit"}).status_code == 409
    imported = client.post(f"{URL}/old/import")
    assert imported.status_code == 200 and imported.json()["entry"]["legacy"] is False
    assert client.patch(f"{URL}/old", json={"text": "edited"}).json()["entry"]["revision"] == 2


def test_draft_flow_is_partitioned_per_agent(client):
    for i in range(3):
        pool.append_to_pool("s", "dev", f"sample {i}", target="agent")
    empty = client.post("/api/agents/dev/drafts", json={})
    assert empty.json()["draft"]["pool_entries"] == 3
    did = empty.json()["draft"]["id"]
    assert client.get("/api/agents/dev/drafts").json()["drafts"][0]["id"] == did
    assert client.get("/api/agents/writer/drafts").json()["drafts"] == []
    assert client.get("/api/memory/draft").json()["draft"] is None  # 全局草稿队列零写入
    pool.append_to_pool("s", "dev", "late sample", target="agent")
    accepted = client.post(f"/api/agents/dev/drafts/{did}/accept", json={"content": "- distilled fact"})
    assert accepted.status_code == 200 and accepted.json()["cleared"] == 3, accepted.text
    assert [e["content"] for e in pool.read_pool("dev")] == ["late sample"]
    assert client.post(f"/api/agents/dev/drafts/{did}/reject").json()["error"] == "not_pending"
    assert client.post("/api/agents/ghost/drafts", json={}).status_code == 404


def test_draft_accept_conflict_is_409(client):
    for i in range(3):
        pool.append_to_pool("s", "dev", f"sample {i}", target="agent")
    did = client.post("/api/agents/dev/drafts", json={}).json()["draft"]["id"]
    _create(client, "changed meanwhile")
    r = client.post(f"/api/agents/dev/drafts/{did}/accept", json={})
    assert r.status_code == 409 and r.json()["code"] == "memory_changed" and r.json()["retryable"] is True


def test_memory_usage_reports_scope_and_manifest(client, create_session):
    from ginno_runtime.testing.fake_model import script

    sid = create_session([script(text="ok")], agent_id="dev")
    _create(client, "rode the prompt")
    r = client.get(f"/api/sessions/{sid}/memory-usage")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scope"]["agent_id"] == "dev" and body["scope"]["read_private"] is True
    assert [e["text"] for e in body["entries"]] == ["rode the prompt"]
    # 会话被注册表 LRU 逐出后仍按磁盘索引解析身份（scope 不随内存容量漂移）
    _SESSIONS.pop(sid, None)
    evicted = client.get(f"/api/sessions/{sid}/memory-usage").json()
    assert evicted["scope"]["agent_id"] == "dev" and evicted["scope"]["identity_ok"] is True
    assert [e["text"] for e in evicted["entries"]] == ["rode the prompt"]
    # off 会话：零入选，原因明确
    off = create_session([script(text="ok")], agent_id="dev")
    assert client.patch(f"/api/sessions/{off}", json={"memory_mode": "off"}).status_code == 200
    body = client.get(f"/api/sessions/{off}/memory-usage").json()
    assert body["scope"]["mode"] == "off" and body["entries"] == []
    assert {s["reason"] for s in body["skipped"]} >= {"read_global_off", "read_private_off"}
    # 不存在的会话：无身份 → 拒绝私有
    ghost = client.get("/api/sessions/nope/memory-usage").json()
    assert ghost["scope"]["identity_ok"] is False and ghost["entries"] == []


def test_memory_policy_round_trip_via_agents_api(client):
    policy = {"read_private": False, "read_global": True, "capture": "review", "write_target": "review",
              "team_private": True, "hindsight_write": False}
    r = client.put("/api/agents/dev", json={"memory_policy": policy})
    assert r.status_code == 200 and r.json()["agent"]["memory_policy"] == policy
    assert client.get("/api/agents/dev").json()["memory_policy"] == policy
    bad = client.put("/api/agents/dev", json={"memory_policy": {"capture": "sometimes"}})
    assert bad.status_code == 200 and bad.json()["ok"] is False and "capture" in bad.json()["error"]
    assert client.get("/api/agents/dev").json()["memory_policy"] == policy  # 拒绝写入，原值不变
    unknown = client.put("/api/agents/dev", json={"memory_policy": {"schema_version": 9}})
    assert unknown.json()["ok"] is False
