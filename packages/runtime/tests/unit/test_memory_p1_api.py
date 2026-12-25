"""记忆 P1 HTTP 路由回归（docs/memory-p1/contract.md §4 / §7，api 组）。

覆盖：全部 P1 路由注册 + OpenAPI 快照、本人历史会话列表的真实读取（合成会话）、
回合投影与 history 行 id 逐字一致、capture 的判定顺序与落点、混选 / 部分失败 /
重复操作、If-Match 冲突、错误码 → 状态码、memory.changed 透传。

core（p1_core）与 auto（p1_auto）由其它组实现、本分支尚未集成：路由只通过
``agent_memory_p1._core() / _auto()`` 两个接缝访问它们，这里用按契约签名的假实现替换，
**不调用真实模型**；会话数据全部是写到 ``$GINNO_HOME``（tmp）的合成 checkpoint。
"""

from __future__ import annotations

import json
import types
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint

from ginno_runtime import paths, server, server_shared
from ginno_runtime.agents import registry as agents_reg
from ginno_runtime.api import agent_memory_p1 as p1_api
from ginno_runtime.api import memory as memory_api
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.memory import p1_contract as c
from ginno_runtime.memory.pool import sanitize_for_memory
from ginno_runtime.memory.scope import MODE_HINDSIGHT, MODE_NATIVE, MODE_OFF, MemoryScope
from ginno_runtime.memory.store import agent_store
from ginno_runtime.session_meta import _session_meta_upsert

pytestmark = pytest.mark.api

BASE = "/api/agents/dev"
OTHER = "writer"
ROUTES: dict[str, set[str]] = {
    "POST /api/agents/{agent_id}/memory/capture": {"200"},
    "GET /api/agents/{agent_id}/memory/status": {"200"},
    "GET /api/agents/{agent_id}/memory/proposals": {"200"},
    "POST /api/agents/{agent_id}/memory/proposals/{proposal_id}/review": {"200"},
    "GET /api/agents/{agent_id}/memory/changes": {"200"},
    "POST /api/agents/{agent_id}/memory/changes/{change_id}/undo": {"200"},
    "GET /api/agents/{agent_id}/memory/history/sessions": {"200"},
    "GET /api/agents/{agent_id}/memory/history/sessions/{session_id}/turns": {"200"},
    "POST /api/agents/{agent_id}/memory/distill": {"200"},
    "GET /api/agents/{agent_id}/memory/config": {"200"},
    "PUT /api/agents/{agent_id}/memory/config": {"200"},
    "POST /api/agents/{agent_id}/memory/hindsight/import": {"200"},
    "GET /api/agents/{agent_id}/memories/{entry_id}/sources": {"200"},
    "POST /api/agents/{agent_id}/memories/{entry_id}/archive": {"200"},
    "POST /api/agents/{agent_id}/memories/{entry_id}/restore": {"200"},
}


# ---------------------------------------------------------------- fakes ----

class FakeCore:
    """p1_core 的契约替身：记录调用，返回值可逐测试改写。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.results: dict[str, dict] = {}
        self.sources: dict[str, list[dict]] = {}
        self.config: dict[str, Any] = dict(c.DEFAULT_P1_CONFIG)
        self.version = 3
        self.proposals: list[dict] = []
        self.changes: list[dict] = []
        self.records: list[dict] = []

    def _call(self, name: str, **kw):
        self.calls.append((name, kw))
        return self.results.get(name)

    def fact_of(self, store, entry):
        self.calls.append(("fact_of", {"entry_id": entry.id}))
        return {**entry.to_dict(), "kind": "fact", "state": "effective", "dedupe_key": "",
                "sources": self.sources.get(entry.id, []), "reason": "", "reason_ref": None,
                "archived_at": None, "last_used": None}

    def propose_facts(self, agent_id, *, trigger, turns, idempotency_key, kinds=None, request_id=None):
        override = self._call("propose_facts", agent_id=agent_id, trigger=trigger, turns=turns,
                              idempotency_key=idempotency_key, kinds=kinds, request_id=request_id)
        if override is not None:
            return dict(override)
        return {"ok": True, "run_id": "run_1", "proposals": list(self.proposals), "samples": len(turns),
                "skipped": "", "reused": False}

    def apply_capture(self, agent_id, proposal, *, request_id=None, store=None):
        """契约替身：与 review accept 共用落库（真实实现见 p1_core.apply_capture 的集成测试）。"""
        self._call("apply_capture", agent_id=agent_id, proposal=proposal, request_id=request_id)
        if proposal.get("kind") in ("conflict", "correction", "duplicate"):
            return {"ok": False, "code": "invalid_action"}
        entry = store.create(str(proposal["text"]), source_session="s_main", turn_id="u1", actor="user")
        self.records.append({"action": "capture", "entry_id": entry.id, "proposal_id": proposal["id"],
                             "session_id": "s_main", "detail": "", "request_id": request_id})
        return {"ok": True, "entry": self.fact_of(store, entry), "reused": False}

    def review_proposal(self, agent_id, proposal_id, action, *, text=None, merge_into=None, force=False, request_id=None):
        override = self._call("review_proposal", agent_id=agent_id, proposal_id=proposal_id, action=action,
                              text=text, merge_into=merge_into, force=force, request_id=request_id)
        if override is not None:
            return dict(override)
        return {"ok": True, "proposal": {"id": proposal_id, "status": "accepted"}, "entry": None,
                "superseded_ids": [], "revision": 7}

    def undo_auto_change(self, agent_id, change_id, *, request_id=None):
        override = self._call("undo_auto_change", agent_id=agent_id, change_id=change_id, request_id=request_id)
        if override is not None:
            return dict(override)
        return {"ok": True, "reused": False, "action": "deleted", "entry": None}

    def list_proposals(self, agent_id, *, status=None):
        self._call("list_proposals", agent_id=agent_id, status=status)
        rows = list(self.proposals)
        return [p for p in rows if status is None or p.get("status") == status]

    def list_changes(self, agent_id, *, limit=50, before_id=None):
        self._call("list_changes", agent_id=agent_id, limit=limit, before_id=before_id)
        ids = [row["id"] for row in self.changes]
        start = ids.index(before_id) + 1 if before_id in ids else 0
        return self.changes[start : start + limit]

    def record_change(self, agent_id, action, *, entry_id=None, proposal_id=None, session_id=None,
                      detail="", request_id=None):
        self.records.append({"action": action, "entry_id": entry_id, "proposal_id": proposal_id,
                             "session_id": session_id, "detail": detail, "request_id": request_id})
        return f"ch_{len(self.records)}"

    def fact_status(self, agent_id):
        self._call("fact_status", agent_id=agent_id)
        return dict(self.results.get("fact_status") or {
            "agent_id": agent_id, "revision": 0,
            "counts": {"effective": 0, "by_kind": {k: 0 for k in c.FACT_KINDS}, "superseded": 0, "conflict": 0,
                       "archived": 0, "pending_proposals": 0, "pool_entries": 0},
            "reasons": [{"reason": r, "count": 0} for r in c.INEFFECTIVE_REASONS],
            "last_distilled_at": None, "last_distill_trigger": None, "idle": {}, "hindsight": {"auto_write": False},
            "contract": c.memory_p1_contract(),
        })

    def set_fact_state(self, agent_id, entry_id, state, *, reason_ref=None, expected_revision=None, request_id=None):
        override = self._call("set_fact_state", agent_id=agent_id, entry_id=entry_id, state=state,
                              expected_revision=expected_revision, request_id=request_id)
        if override is not None:
            return dict(override)
        store = agent_store(agent_id)
        return {"ok": True, "entry": self.fact_of(store, store.get(entry_id))}

    def get_p1_config(self, agent_id):
        self._call("get_p1_config", agent_id=agent_id)
        return dict(self.config)

    def set_p1_config(self, agent_id, patch, *, expected_version=None):
        override = self._call("set_p1_config", agent_id=agent_id, patch=patch, expected_version=expected_version)
        if override is not None:
            return dict(override)
        self.config.update(patch)
        self.version += 1
        return {"ok": True, "config": dict(self.config)}

    def import_hindsight(self, agent_id, *, session_id, bank=None, confirm=False, request_id=None):
        override = self._call("import_hindsight", agent_id=agent_id, session_id=session_id, bank=bank,
                              confirm=confirm, request_id=request_id)
        if override is not None:
            return dict(override)
        return {"ok": True, "proposals": list(self.proposals), "bank": bank}


class FakeAuto:
    def __init__(self) -> None:
        self.policy = {"capture_mode": "review", "blocker": "", "reason": "", "policy": {}, "global_capture": True,
                       "auto_distill_pool": True, "pool_threshold": 30, "hindsight_write": False}
        self.calls = 0

    def effective_policy(self, agent_id):
        self.calls += 1
        return dict(self.policy)


@pytest.fixture
def fakes(monkeypatch) -> tuple[FakeCore, FakeAuto]:
    core, auto = FakeCore(), FakeAuto()
    monkeypatch.setattr(p1_api, "_core", lambda: core)
    monkeypatch.setattr(p1_api, "_auto", lambda: auto)
    return core, auto


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict]]:
    pushed: list[tuple[str, dict]] = []

    async def _push(event: str, data: dict) -> None:
        pushed.append((event, data))

    monkeypatch.setattr(server_shared, "_push_global_event", _push)
    return pushed


# ------------------------------------------------------- synthetic data ----

def _messages(*turns: tuple[str, str]) -> list:
    """每个回合 = (用户文本, 助手文本)；工具消息穿插在第一回合里，不进提炼。"""
    out: list = []
    for i, (user, assistant) in enumerate(turns, start=1):
        out.append(HumanMessage(content=user, id=f"u{i}"))
        if i == 1:
            out.append(AIMessage(content="", id=f"a{i}-tool", tool_calls=[{"name": "bash", "args": {"cmd": "ls"}, "id": "t1", "type": "tool_call"}]))
            out.append(ToolMessage(content="raw tool output", tool_call_id="t1", name="bash", id="tm1"))
        out.append(AIMessage(content=assistant, id=f"a{i}"))
    return out


def _session(sid: str, agent_id: str | None = "dev", *, msgs: list | None = None, project: str = "default",
             type: str = "main", memory_mode: str | None = None, title: str | None = None,
             archived: bool = False, updated: float | None = None, write_index: bool = True) -> str:
    meta: dict[str, Any] = {"id": sid, "title": title or f"title {sid}", "type": type, "created": 1000.0,
                            "updated": updated if updated is not None else 1000.0}
    if agent_id:
        meta["agent_id"] = agent_id
    if memory_mode:
        meta["memory_mode"] = memory_mode
    if archived:
        meta["archived"] = True
    if write_index:
        _session_meta_upsert(project, meta)
    if msgs is not None:
        cp = empty_checkpoint()
        cp["channel_values"] = {"messages": list(msgs), "workspace": "/tmp/ws"}
        FileCheckpointer(project_slug=project).put({"configurable": {"thread_id": sid}}, cp,
                                                   {"source": "loop", "step": 0, "writes": {}}, {})
    return sid


TEXTS = (
    ("帮我以后都用中文回答", "好的，之后都用中文。"),
    ("项目用 pnpm 不用 npm", "明白，统一 pnpm。"),
    ("记住部署窗口是周三", "已记下：周三部署。"),
)


@pytest.fixture
def synth(isolated_home):
    """三条本人会话 + 一组不该出现的会话（他人 / 团队 / 未绑定 / 无 id 用户行）。"""
    agents_reg.ensure_seeded()
    # 这组用例验证「先审」语义（capture 进待审 / fallback）；新建默认已是全自动，显式写回老策略。
    # 全自动的直写与撤销见 test_memory_p1_auto_integration.py 与 e2e test_memory_capture.py。
    agents_reg.update_agent("dev", {"memory_policy": dict(agents_reg.LEGACY_MEMORY_POLICY)})
    own = {
        "s_main": _session("s_main", msgs=_messages(*TEXTS), title="主会话", updated=3000.0),
        "s_sub": _session("s_sub", msgs=_messages(TEXTS[1]), type="subagent", updated=2000.0),
        "s_old": _session("s_old", msgs=_messages(TEXTS[2]), archived=True, updated=1000.0),
        "s_hind": _session("s_hind", msgs=_messages(TEXTS[0]), memory_mode=MODE_HINDSIGHT, updated=1500.0),
        "s_off": _session("s_off", msgs=_messages(TEXTS[0]), memory_mode=MODE_OFF, updated=1400.0),
        "s_proj": _session("s_proj", msgs=_messages(TEXTS[0]), project="other", updated=900.0),
    }
    _session("s_other", agent_id=OTHER, msgs=_messages(TEXTS[0]), updated=5000.0)
    _session("s_team", type="team", msgs=_messages(TEXTS[0]), updated=5000.0)
    _session("s_member", type="team-member", updated=5000.0)
    _session("s_unbound", agent_id=None, updated=5000.0)
    # 用户行没有 id（被合并/分组的历史消息）：整回合跳过
    _session("s_noid", msgs=[HumanMessage(content="no id here"), AIMessage(content="answer", id="a-x")], updated=800.0)
    return own


def _err(resp) -> dict:
    return resp.json()


# ------------------------------------------------- routes + OpenAPI ----

def test_p1_routes_registered_and_match_snapshot(client: TestClient) -> None:
    spec = server.app.openapi()
    mine = {r.path for r in p1_api.router.routes}
    assert len(mine) == 14 and len(ROUTES) == 15  # config 同一路径 GET + PUT
    seen: dict[str, set[str]] = {}
    for path, item in spec["paths"].items():
        if path not in mine:
            continue
        for method, op in item.items():
            if method in ("get", "post", "put"):
                seen[f"{method.upper()} {path}"] = set(op.get("responses", {})) - {"422"}  # FastAPI 自带的参数校验 422 不入快照
    # 快照：路径 + 方法 + 声明的成功状态码；有意识的契约变更才允许改 ROUTES
    assert seen == {k: v for k, v in ROUTES.items()}
    for path in mine:
        assert "/api/agents/{agent_id}/" in path


@pytest.mark.parametrize("method,path", [
    ("post", "/memory/capture"), ("get", "/memory/status"), ("get", "/memory/proposals"),
    ("post", "/memory/proposals/p1/review"), ("get", "/memory/changes"), ("get", "/memory/history/sessions"),
    ("get", "/memory/history/sessions/s1/turns"), ("post", "/memory/distill"), ("get", "/memory/config"),
    ("put", "/memory/config"), ("post", "/memory/hindsight/import"), ("get", "/memories/e1/sources"),
    ("post", "/memories/e1/archive"), ("post", "/memories/e1/restore"), ("post", "/memory/changes/c1/undo"),
])
def test_agent_not_found_is_uniform_404(client: TestClient, fakes, method, path) -> None:
    for agent in ("ghost", "bad id", ".memory"):
        r = client.request(method, f"/api/agents/{agent}{path}", json={} if method in ("post", "put") else None)
        assert r.status_code == 404, r.text
        assert _err(r) == {"code": "agent_not_found", "message": "agent not found"}


# ------------------------------------------------------------ history ----

def test_history_sessions_lists_only_own_personal_sessions(client: TestClient, synth) -> None:
    r = client.get(f"{BASE}/memory/history/sessions")
    assert r.status_code == 200, r.text
    rows = r.json()["sessions"]
    ids = [row["session_id"] for row in rows]
    assert ids == ["s_main", "s_sub", "s_hind", "s_off", "s_old", "s_proj", "s_noid"]  # updated 倒序
    assert not ({"s_other", "s_team", "s_member", "s_unbound"} & set(ids))
    main = rows[0]
    assert main == {"session_id": "s_main", "title": "主会话", "project_slug": "default", "updated": 3000.0,
                    "turns": 3, "archived": False, "memory_mode": "native", "capture_blocker": ""}
    blockers = {row["session_id"]: row["capture_blocker"] for row in rows}
    assert blockers["s_hind"] == "mode_hindsight" and blockers["s_off"] == "mode_off"
    assert rows[6]["turns"] == 0  # 本人会话但没有可回源的用户行：列出但 0 回合
    assert rows[4]["archived"] is True and rows[5]["project_slug"] == "other"


def test_history_sessions_filters_and_limit(client: TestClient, synth) -> None:
    body = client.get(f"{BASE}/memory/history/sessions", params={"include_archived": "false"}).json()
    assert "s_old" not in [row["session_id"] for row in body["sessions"]]
    body = client.get(f"{BASE}/memory/history/sessions", params={"project_slug": "other"}).json()
    assert [row["session_id"] for row in body["sessions"]] == ["s_proj"]
    body = client.get(f"{BASE}/memory/history/sessions", params={"project_slug": "nope"}).json()
    assert body["sessions"] == []
    from ginno_runtime.memory.p1_history import own_sessions

    assert [row["session_id"] for row in own_sessions("dev", limit=2)] == ["s_main", "s_sub"]


def test_turns_match_history_row_ids_and_skip_idless_user_rows(client: TestClient, synth) -> None:
    history = client.get("/api/sessions/s_main/history").json()["messages"]
    r = client.get(f"{BASE}/memory/history/sessions/s_main/turns")
    assert r.status_code == 200, r.text
    turns = r.json()["turns"]
    assert [t["turn_id"] for t in turns] == ["u1", "u2", "u3"]
    assert [t["user_message_id"] for t in turns] == [t["turn_id"] for t in turns]
    assert set(turns[0]) == {"turn_id", "user_message_id", "user_text", "assistant_text", "at"}
    # 回源定位：turn_id / message_id 逐字等于 history 投影里的行 id（前端 data-msg-id）
    row_ids = [m["id"] for m in history]
    assert all(t["turn_id"] in row_ids for t in turns)
    assert turns[0]["user_text"] == sanitize_for_memory(TEXTS[0][0])
    # 同回合多条助手行（工具分段）→ 取第一条含文本的；工具消息不进提炼
    assert turns[0]["assistant_text"] == sanitize_for_memory(TEXTS[0][1])
    assert "raw tool output" not in json.dumps(turns, ensure_ascii=False)
    # 无 id 的用户行整回合跳过
    r = client.get(f"{BASE}/memory/history/sessions/s_noid/turns")
    assert r.status_code == 200 and _err(r)["turns"] == []


def test_turns_limit_returns_most_recent(client: TestClient, synth) -> None:
    turns = client.get(f"{BASE}/memory/history/sessions/s_main/turns", params={"limit": 2}).json()["turns"]
    assert [t["turn_id"] for t in turns] == ["u2", "u3"]
    assert client.get(f"{BASE}/memory/history/sessions/s_main/turns", params={"limit": 0}).status_code == 422
    assert client.get(f"{BASE}/memory/history/sessions/s_main/turns",
                      params={"limit": c.MAX_HISTORY_TURNS_PER_SESSION + 1}).status_code == 422


@pytest.mark.parametrize("sid", ["s_other", "s_team", "s_member", "s_unbound", "missing"])
def test_turns_of_non_own_sessions_are_uniform_404(client: TestClient, fakes, synth, sid) -> None:
    r = client.get(f"{BASE}/memory/history/sessions/{sid}/turns")
    assert r.status_code == 404
    assert _err(r) == {"code": "session_not_found", "message": "session not found"}
    # 另一个 agent 看自己的会话照常；看 dev 的也是 404（不泄露存在性）
    assert client.get(f"/api/agents/{OTHER}/memory/history/sessions/s_other/turns").status_code == 200
    assert client.get(f"/api/agents/{OTHER}/memory/history/sessions/s_main/turns").status_code == 404


# ------------------------------------------------------------ capture ----

def _capture(client, **body):
    return client.post(f"{BASE}/memory/capture", json={"session_id": "s_main", "turn_id": "u1", "role": "user", **body})


def test_capture_order_session_before_everything(client: TestClient, fakes, synth) -> None:
    fakes[1].policy = {**fakes[1].policy, "capture_mode": "off"}
    for sid in ("s_other", "s_team", "s_unbound", "missing"):
        r = client.post(f"{BASE}/memory/capture", json={"session_id": sid, "turn_id": "u1", "role": "user"})
        assert r.status_code == 404 and _err(r)["code"] == "session_not_found", r.text
    assert fakes[1].calls == 0 and fakes[0].calls == []  # 没走到策略 / 提炼


def test_capture_session_mode_gates(client: TestClient, fakes, synth) -> None:
    body = {"turn_id": "u1", "role": "user"}
    r = client.post(f"{BASE}/memory/capture", json={"session_id": "s_off", **body})
    assert r.status_code == 403 and _err(r)["code"] == "memory_off"
    r = client.post(f"{BASE}/memory/capture", json={"session_id": "s_hind", **body})
    assert r.status_code == 409 and _err(r) == {"code": "hindsight_choose_target", "message": "choose where to store this memory",
                                                "targets": ["native", "hindsight"]}
    assert fakes[0].calls == []
    # native_confirm:true → 允许一次，走原生路径
    r = client.post(f"{BASE}/memory/capture", json={"session_id": "s_hind", **body, "native_confirm": True})
    assert r.status_code == 200 and _err(r)["target"] == "review", r.text
    assert fakes[0].calls[0][1]["trigger"] == "chat"


def test_capture_policy_off_and_turn_lookup_order(client: TestClient, fakes, synth) -> None:
    fakes[1].policy = {**fakes[1].policy, "capture_mode": "off", "blocker": "policy_capture_off"}
    r = _capture(client, turn_id="nope")
    assert r.status_code == 403 and _err(r) == {"code": "capture_off", "message": "memory capture is off",
                                                "blocker": "policy_capture_off"}
    assert fakes[0].calls == []  # capture_off 先于 turn_not_found，更先于提炼
    fakes[1].policy = {**fakes[1].policy, "capture_mode": "review", "blocker": ""}
    r = _capture(client, turn_id="nope")
    assert r.status_code == 404 and _err(r)["code"] == "turn_not_found"
    r = _capture(client, role="system")
    assert r.status_code == 422 and _err(r)["code"] == "invalid_action"
    assert fakes[0].calls == []


def test_capture_assistant_role_and_excerpt_rules(client: TestClient, fakes, synth) -> None:
    r = _capture(client, role="assistant", turn_id="u2")
    assert r.status_code == 200, r.text
    kw = fakes[0].calls[0][1]
    assert kw["turns"][0]["turn_id"] == "u2" and kw["turns"][0]["assistant_text"] == sanitize_for_memory(TEXTS[1][1])
    r = _capture(client, turn_id="u1", excerpt="这句话不在原文里")
    assert r.status_code == 422 and _err(r)["code"] == "excerpt_mismatch"
    r = _capture(client, turn_id="u1", excerpt="   ")
    assert r.status_code == 422 and _err(r)["code"] == "excerpt_mismatch"
    assert len(fakes[0].calls) == 1
    # 选区是原文子串 → 提炼正文改用选区；idempotency_key = request_id
    r = _capture(client, turn_id="u1", excerpt="以后都用中文", request_id="req-1")
    assert r.status_code == 200 and _err(r)["request_id"] == "req-1"
    name, kw = fakes[0].calls[1]
    assert name == "propose_facts" and kw["idempotency_key"] == "req-1" and kw["request_id"] == "req-1"
    assert kw["turns"][0]["user_text"] == "以后都用中文"


def test_capture_review_target_and_distill_in_progress(client: TestClient, fakes, synth, events) -> None:
    fakes[0].proposals = [{"id": "p_1", "kind": "new", "text": "用户偏好中文", "status": "pending"},
                          {"id": "p_2", "kind": "conflict", "text": "x", "status": "pending"}]
    r = _capture(client, request_id="req-2")
    assert r.status_code == 200, r.text
    body = _err(r)
    assert body == {"ok": True, "target": "review", "proposals": fakes[0].proposals, "fallback": True, "request_id": "req-2"}
    assert fakes[0].records == [{"action": "capture", "entry_id": None, "proposal_id": None, "session_id": "s_main",
                                 "detail": "用户偏好中文", "request_id": "req-2"}]
    assert events == [("memory.changed", {"draft": True, "agent_id": "dev", "action": "capture", "entry_id": None,
                                          "proposal_id": None, "session_id": "s_main", "turn_id": "u1", "request_id": "req-2"})]
    fakes[0].results["propose_facts"] = {"ok": True, "run_id": "r", "proposals": [], "samples": 1,
                                         "skipped": "distill_in_progress", "reused": False}
    r = _capture(client)
    assert r.status_code == 409 and _err(r)["code"] == "distill_in_progress"
    assert len(events) == 1


def test_capture_direct_invalid_index_precedes_proposal(client: TestClient, fakes, synth, events) -> None:
    agents_reg.update_agent("dev", {"memory_policy": {"capture": "auto-save", "write_target": "agent"}})
    agent_store("dev").index_path.write_text("<!-- ginno:entries:start -->")
    response = _capture(client)
    assert response.status_code == 422 and _err(response)["code"] == "invalid_index"
    assert not fakes[0].calls and not events


def test_capture_direct_write_only_for_single_new_with_direct_save(client: TestClient, fakes, synth, events) -> None:
    agents_reg.update_agent("dev", {"memory_policy": {"capture": "auto-save", "write_target": "agent"}})
    fakes[0].proposals = [{"id": "p_1", "kind": "new", "text": "用户偏好中文回答", "status": "pending"}]
    r = _capture(client, request_id="req-3")
    assert r.status_code == 200, r.text
    body = _err(r)
    assert body["target"] == "agent" and body["request_id"] == "req-3" and body["entry"]["kind"] == "fact"
    entries = agent_store("dev").entries()
    assert len(entries) == 1
    entry = entries[0]
    assert (entry.text, entry.actor, entry.source_session, entry.turn_id) == ("用户偏好中文回答", "user", "s_main", "u1")
    assert body["entry"]["id"] == entry.id
    assert fakes[0].records[0]["action"] == "capture" and fakes[0].records[0]["entry_id"] == entry.id
    assert events[0][1] == {"draft": False, "agent_id": "dev", "action": "capture", "entry_id": entry.id, "proposal_id": "p_1",
                            "session_id": "s_main", "turn_id": "u1", "request_id": "req-3"}
    # 落库只经共用应用路径 apply_capture（与审核 accept 同一条路），路由自己不再直接 create
    assert [n for n, _ in fakes[0].calls if n == "apply_capture"] == ["apply_capture"]
    # conflict / correction 即使 direct_save 也只能进审核；两条 new 也不是「恰 1 条」
    for proposals in ([{"id": "p_9", "kind": "conflict", "text": "y"}], fakes[0].proposals * 2):
        fakes[0].proposals = proposals
        body = _err(_capture(client))
        assert body["target"] == "review" and body["fallback"] is False
    assert len(agent_store("dev").entries()) == 1
    # write_target=review → 想直写也不行：fallback=True
    agents_reg.update_agent("dev", {"memory_policy": {"capture": "auto-save", "write_target": "review"}})
    fakes[0].proposals = [{"id": "p_1", "kind": "new", "text": "z"}]
    assert _err(_capture(client))["fallback"] is True


def test_capture_identity_denied_and_team_session(client: TestClient, fakes, synth, monkeypatch) -> None:
    """identity / 团队核验失败：用假 scope 钉住「身份 → 团队 → 模式」的先后与状态码。"""
    from ginno_runtime.memory import p1_history, scope as scope_mod

    monkeypatch.setattr(p1_history, "_verify", lambda agent_id, meta: None)
    denied = MemoryScope(session_id="s_main", mode=MODE_NATIVE, agent_id="dev", actor_agent_id="dev", identity_ok=False)
    team = MemoryScope(session_id="s_main", mode=MODE_OFF, agent_id="dev", actor_agent_id="dev", identity_ok=True, team_id="t1")
    monkeypatch.setattr(scope_mod, "resolve_scope", lambda *a, **k: denied)
    r = _capture(client)
    assert r.status_code == 403 and _err(r)["code"] == "identity_denied"
    monkeypatch.setattr(scope_mod, "resolve_scope", lambda *a, **k: team)
    r = _capture(client)
    assert r.status_code == 403 and _err(r)["code"] == "not_personal_session"  # 先于 memory_off
    assert fakes[0].calls == [] and fakes[1].calls == 0


# ------------------------------------------------------------- status ----

def test_status_and_session_scoped_reasons(client: TestClient, fakes, synth, monkeypatch) -> None:
    r = client.get(f"{BASE}/memory/status")
    assert r.status_code == 200 and r.json()["ok"] is True
    status = r.json()["status"]
    assert status["ok"] is True and status["agent_id"] == "dev" and status["revision"] == agent_store("dev").revision
    assert status["contract"] == c.memory_p1_contract()
    assert client.get(f"{BASE}/memory/status", params={"session_id": "s_other"}).status_code == 404
    # ?session_id= 本人会话：reasons 取该会话注入清单，整体原因各计 1 次、0 也出现
    manifest = {"skipped": [{"scope": "agent", "reason": "superseded"}, {"scope": "agent", "reason": "superseded"},
                            {"scope": "agent", "reason": "archived"}, {"scope": "global", "reason": "read_global_off"}]}
    monkeypatch.setattr("ginno_runtime.memory.inject.last_manifest", lambda sid: manifest)
    reasons = client.get(f"{BASE}/memory/status", params={"session_id": "s_main"}).json()["status"]
    assert reasons["session_id"] == "s_main"
    assert {row["reason"]: row["count"] for row in reasons["reasons"]} == {
        **{r: 0 for r in c.INEFFECTIVE_REASONS}, "superseded": 2, "archived": 1}


# ----------------------------------------------------------- proposals ----

def test_proposals_listing_and_review_errors(client: TestClient, fakes, events) -> None:
    fakes[0].proposals = [{"id": "p_1", "status": "pending"}, {"id": "p_2", "status": "rejected"}]
    assert client.get(f"{BASE}/memory/proposals", params={"status": "bogus"}).status_code == 422
    assert _err(client.get(f"{BASE}/memory/proposals", params={"status": "bogus"}))["code"] == "invalid_action"
    body = client.get(f"{BASE}/memory/proposals", params={"status": "pending"}).json()
    assert body == {"ok": True, "proposals": [{"id": "p_1", "status": "pending"}], "pending": 1}
    assert client.get(f"{BASE}/memory/proposals").json()["proposals"] == fakes[0].proposals

    r = client.post(f"{BASE}/memory/proposals/p_1/review", json={"action": "publish"})
    assert r.status_code == 422 and _err(r)["code"] == "invalid_action"
    assert r.json()["message"] == "action must be one of accept|reject|merge|supersede"
    r = client.post(f"{BASE}/memory/proposals/p_1/review", json={"action": "merge", "merge_into": 3})
    assert r.status_code == 422 and _err(r)["code"] == "invalid_action"
    assert [name for name, _kw in fakes[0].calls if name == "review_proposal"] == []  # 校验失败不进审核


@pytest.mark.parametrize("result,status,expected", [
    ({"ok": False, "code": "proposal_not_found"}, 404, {"code": "proposal_not_found", "message": "proposal not found"}),
    ({"ok": False, "code": "memory_changed", "current_revision": 9}, 409,
     {"code": "memory_changed", "message": "memory changed since it was read", "current_revision": 9, "retryable": True}),
    ({"ok": False, "code": "content_required"}, 400, {"code": "content_required", "message": "content is required"}),
    ({"ok": False, "code": "invalid_text"}, 422, {"code": "invalid_text", "message": "invalid_text"}),
    ({"ok": False, "code": "entry_deleted"}, 409, {"code": "entry_deleted", "message": "entry was deleted and cannot be revived"}),
    ({"ok": False, "code": "revision_conflict", "current_revision": 2}, 412,
     {"code": "revision_conflict", "message": "changed since it was read", "current_revision": 2}),
])
def test_review_maps_core_codes(client: TestClient, fakes, events, result, status, expected) -> None:
    fakes[0].results["review_proposal"] = result
    r = client.post(f"{BASE}/memory/proposals/p_1/review", json={"action": "accept", "text": "ok", "force": True,
                                                                 "request_id": "r1"})
    assert r.status_code == status and _err(r) == expected, r.text
    assert events == []
    kw = fakes[0].calls[0][1]
    assert kw == {"agent_id": "dev", "proposal_id": "p_1", "action": "accept", "text": "ok", "merge_into": None,
                  "force": True, "request_id": "r1"}


def test_review_success_notifies(client: TestClient, fakes, events) -> None:
    fakes[0].results["review_proposal"] = {"ok": True, "proposal": {"id": "p_1", "status": "accepted"},
                                           "entry": {"id": "e_1"}, "superseded_ids": [], "revision": 8}
    r = client.post(f"{BASE}/memory/proposals/p_1/review", json={"action": "accept"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "proposal": {"id": "p_1", "status": "accepted"}, "entry": {"id": "e_1"},
                        "superseded_ids": [], "revision": 8}
    assert events == [("memory.changed", {"draft": False, "agent_id": "dev", "action": "accept", "entry_id": "e_1",
                                          "proposal_id": "p_1", "session_id": None, "turn_id": None, "request_id": None})]


# ------------------------------------------------------------- changes ----

def test_changes_pagination(client: TestClient, fakes) -> None:
    fakes[0].changes = [{"id": f"c{i}"} for i in range(5)]
    r = client.get(f"{BASE}/memory/changes", params={"limit": 2}).json()
    assert r == {"ok": True, "changes": [{"id": "c0"}, {"id": "c1"}], "has_more": True}
    assert fakes[0].calls[-1][1]["limit"] == 3  # 多取一条判断 has_more
    r = client.get(f"{BASE}/memory/changes", params={"limit": 2, "before_id": "c3"}).json()
    assert r == {"ok": True, "changes": [{"id": "c4"}], "has_more": False}
    assert fakes[0].calls[-1][1] == {"agent_id": "dev", "limit": 3, "before_id": "c3"}
    assert client.get(f"{BASE}/memory/changes", params={"limit": 0}).status_code == 422


# ---------------------------------------------------------------- undo ----

def test_undo_route_registered_exactly_once(client: TestClient) -> None:
    """全自动撤销只有一个入口：路由表里 ``…/memory/changes/{change_id}/undo`` 恰好注册一次（没有第二套 undo）。"""
    import importlib

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("ginno_runtime.memory.p1_autosave")   # 第二套 settle / undo 实现已拆除
    from ginno_runtime.memory import agent_drafts

    assert not hasattr(agent_drafts, "auto_save_private")

    paths = [r.path for r in p1_api.router.routes if r.path.endswith("/memory/changes/{change_id}/undo")]
    assert paths == ["/api/agents/{agent_id}/memory/changes/{change_id}/undo"]   # 注册数 = 1
    assert "undo_auto_saved" not in dir(p1_api) and "undo_change" in dir(p1_api)

def test_undo_auto_change_route(client: TestClient, fakes, events) -> None:
    core, _ = fakes
    r = client.post(f"{BASE}/memory/changes/chg_1/undo", json={"request_id": "req-1"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "reused": False, "action": "deleted", "entry": None,
                        "change_id": None, "undo_of": "chg_1", "removed": [], "restored": [], "skipped": []}
    assert core.calls[-1] == ("undo_auto_change", {"agent_id": "dev", "change_id": "chg_1", "request_id": "req-1"})
    assert events == [("memory.changed", {"draft": False, "agent_id": "dev", "action": "undo_auto_saved",
                                           "entry_id": None, "proposal_id": None, "session_id": None,
                                           "turn_id": None, "request_id": "req-1", "undo_of": "chg_1"})]
    # 真实形状：删除 / 纠正还原各自的 removed / restored
    core.results["undo_auto_change"] = {"ok": True, "reused": False, "action": "restored", "entry": {"id": "e9"},
                                        "entry_id": "e9", "change_id": "chg_9", "undo_of": "chg_1"}
    r = client.post(f"{BASE}/memory/changes/chg_1/undo", json={"request_id": "req-9"})
    assert r.json()["removed"] == [] and r.json()["restored"] == ["e9"] and r.json()["entry"] == {"id": "e9"}
    assert events[-1][1]["entry_id"] == "e9"
    core.results["undo_auto_change"] = {"ok": True, "reused": False, "action": "deleted", "entry": None,
                                        "entry_id": "e8", "change_id": "chg_8", "undo_of": "chg_1"}
    r = client.post(f"{BASE}/memory/changes/chg_1/undo", json={"request_id": "req-8"})
    assert r.json()["removed"] == ["e8"] and r.json()["restored"] == [] and r.json()["change_id"] == "chg_8"
    # 无 body / 无 request_id 也可用；重放（reused）不再发事件
    core.results["undo_auto_change"] = {"ok": True, "reused": True, "action": "none", "entry": None}
    events.clear()
    r = client.post(f"{BASE}/memory/changes/chg_1/undo")
    assert r.status_code == 200 and r.json()["reused"] is True and core.calls[-1][1]["request_id"] is None
    assert events == []


@pytest.mark.parametrize("result,status,expected", [
    ({"ok": False, "code": "change_not_found"}, 404, {"code": "change_not_found", "message": "change not found"}),
    ({"ok": False, "code": "invalid_action", "detail": "only auto_saved changes can be undone here"}, 422,
     {"code": "invalid_action", "message": "invalid action or trigger", "detail": "only auto_saved changes can be undone here"}),
    ({"ok": False, "code": "memory_changed", "current_revision": 3}, 409,
     {"code": "memory_changed", "message": "memory changed since it was read", "current_revision": 3, "retryable": True}),
    ({"ok": False, "code": "entry_not_found"}, 404, {"code": "entry_not_found", "message": "entry not found"}),
])
def test_undo_maps_core_codes(client: TestClient, fakes, result, status, expected) -> None:
    fakes[0].results["undo_auto_change"] = result
    r = client.post(f"{BASE}/memory/changes/chg_x/undo", json={})
    assert r.status_code == status and _err(r) == expected


def test_undo_requires_existing_agent(client: TestClient, fakes) -> None:
    assert client.post("/api/agents/nobody/memory/changes/chg_1/undo", json={}).status_code == 404
    assert fakes[0].calls == []


# ------------------------------------------------------------- distill ----

def _distill(client, **body):
    return client.post(f"{BASE}/memory/distill", json=body)


def test_distill_validates_trigger_and_selection(client: TestClient, fakes, synth) -> None:
    for trigger in ("idle", "archive", "chat", ""):
        r = _distill(client, trigger=trigger, session_ids=["s_main"])
        assert r.status_code == 422 and _err(r)["code"] == "invalid_action", trigger
    for body in ({"trigger": "history"}, {"trigger": "history", "session_ids": "s_main"}, {"trigger": "history", "session_ids": []}):
        assert _distill(client, **body).status_code == 422
        assert _err(_distill(client, **body))["code"] == "empty_selection"
    ids = [f"s{i}" for i in range(c.MAX_HISTORY_SESSIONS_PER_RUN + 1)]
    r = _distill(client, trigger="history", session_ids=ids)
    assert r.status_code == 422 and _err(r)["code"] == "too_many_sessions"
    assert _err(r)["ids"] == ids[: c.MAX_HISTORY_SESSIONS_PER_RUN]
    r = _distill(client, trigger="history", session_ids=["s_main"], kinds=["rumor"])
    assert r.status_code == 422 and _err(r)["code"] == "invalid_action"
    assert fakes[0].calls == []


def test_distill_history_mixed_selection_is_rejected_with_ids(client: TestClient, fakes, synth) -> None:
    r = _distill(client, trigger="history", session_ids=["s_main", "s_other", "s_team", "missing", "s_sub"])
    assert r.status_code == 404, r.text
    assert _err(r) == {"code": "session_not_found", "message": "session not found", "ids": ["s_other", "s_team", "missing"]}
    assert fakes[0].calls == []  # 整次拒绝，没有提炼任何会话


def test_distill_history_reads_selected_sessions_and_reports_partial_failure(client: TestClient, fakes, synth, events,
                                                                            monkeypatch) -> None:
    from ginno_runtime.memory import p1_history

    real = p1_history.session_turns

    async def flaky(session_id, agent_id, *, limit=c.MAX_HISTORY_TURNS_PER_SESSION):
        if session_id == "s_sub":
            raise RuntimeError("checkpoint corrupted")
        return await real(session_id, agent_id, limit=limit)

    monkeypatch.setattr(p1_api, "session_turns", flaky)
    r = _distill(client, trigger="history", session_ids=["s_sub", "s_main", "s_main", "s_hind", "s_old"],
                 request_id="req-d", kinds=["preference"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["trigger"] == "history" and body["run_id"] == "run_1"
    assert body["skipped_session_ids"] == ["s_sub", "s_hind"]  # 按所选顺序：读不出的 / hindsight 会话不进原生提炼，照实报告
    name, kw = fakes[0].calls[0]
    assert name == "propose_facts"
    assert kw["trigger"] == "history" and kw["kinds"] == ["preference"] and kw["request_id"] == "req-d"
    assert kw["idempotency_key"] == "distill:history:req-d"
    assert [t["turn_id"] for t in kw["turns"]] == ["u1", "u2", "u3", "u1"]  # s_main(3) + s_old(1)；重复勾选只算一次
    assert [t["session_id"] for t in kw["turns"]] == ["s_main"] * 3 + ["s_old"]
    assert all(set(t) == {"session_id", "turn_id", "user_message_id", "user_text", "assistant_text", "at"} for t in kw["turns"])
    assert body["proposals"] == [] and body["skipped"] == "" and body["reused"] is False
    assert fakes[0].records[0]["action"] == "distill" and fakes[0].records[0]["request_id"] == "req-d"
    assert events == [("memory.changed", {"draft": False, "agent_id": "dev", "action": "distill", "entry_id": None,
                                          "proposal_id": None, "session_id": None, "turn_id": None, "request_id": "req-d"})]


def test_distill_single_session_and_idempotency_key(client: TestClient, fakes, synth, events) -> None:
    fakes[0].results["propose_facts"] = {"ok": True, "run_id": "run_x", "proposals": [{"id": "p_1"}], "samples": 3,
                                         "skipped": "model_unavailable", "reused": True}
    r = _distill(client, trigger="history", session_ids=["s_main"], idempotency_key="key-1")
    assert r.json()["reused"] is True and r.json()["skipped"] == "model_unavailable"
    assert fakes[0].calls[0][1]["idempotency_key"] == "key-1"
    assert fakes[0].records == []  # skipped / reused 不写 distill 变更记录
    # 自定义 key 未带 → 每次新 key
    _distill(client, trigger="history", session_ids=["s_main"])
    _distill(client, trigger="history", session_ids=["s_main"])
    keys = [call[1]["idempotency_key"] for call in fakes[0].calls]
    assert len(set(keys)) == 3 and all(keys)


def test_distill_pool(client: TestClient, fakes, events) -> None:
    r = _distill(client, trigger="pool")
    assert r.status_code == 422 and _err(r) == {"code": "nothing_to_distill", "message": "nothing to distill"}
    from ginno_runtime.memory import pool

    assert pool.append_to_pool("s_pool", "dev", "assistant sample", target="agent")
    assert pool.append_to_pool("s_other", OTHER, "other agent sample", target="agent")
    fakes[0].proposals = [{"id": "p_1", "kind": "new", "text": "t"}]
    r = _distill(client, trigger="pool", request_id="req-p")
    assert r.status_code == 200, r.text
    kw = fakes[0].calls[0][1]
    assert kw["trigger"] == "pool" and len(kw["turns"]) == 1  # 只读本人私有池
    turn = kw["turns"][0]
    assert turn["assistant_text"] == "assistant sample" and turn["session_id"] == "s_pool" and len(turn["pool_ids"]) == 1
    assert turn["user_message_id"] is None and turn["at"] > 0
    assert events[-1][1]["draft"] is True and events[-1][1]["proposal_id"] == "p_1"


# -------------------------------------------------------------- config ----

def test_config_roundtrip_and_conflicts(client: TestClient, fakes) -> None:
    r = client.get(f"{BASE}/memory/config")
    assert r.json() == {"ok": True, "config": c.DEFAULT_P1_CONFIG}
    r = client.put(f"{BASE}/memory/config", json={"idle_minutes": 45}, headers={"If-Match": '"3"'})
    assert r.status_code == 200 and r.json()["config"]["idle_minutes"] == 45 and r.json()["config"]["version"] == 1
    assert fakes[0].calls[-1][1] == {"agent_id": "dev", "patch": {"idle_minutes": 45}, "expected_version": 3}
    assert client.put(f"{BASE}/memory/config", json={}, headers={"If-Match": "W/ \"3\""}).status_code == 200
    r = client.put(f"{BASE}/memory/config", json={}, headers={"If-Match": "soon"})
    assert r.status_code == 400 and _err(r) == {"code": "invalid_if_match", "message": "If-Match must be a revision"}
    fakes[0].results["set_p1_config"] = {"ok": False, "code": "invalid_config", "message": "bad key"}
    r = client.put(f"{BASE}/memory/config", json={"nope": 1})
    assert r.status_code == 422 and _err(r)["code"] == "invalid_config"
    fakes[0].results["set_p1_config"] = {"ok": False, "code": "revision_conflict", "current_revision": 4}
    r = client.put(f"{BASE}/memory/config", json={}, headers={"If-Match": '"1"'})
    assert r.status_code == 412 and _err(r) == {"code": "revision_conflict", "message": "changed since it was read",
                                                "current_revision": 4}


# ------------------------------------------------------------ hindsight ----

def test_hindsight_import_requires_confirm_and_own_session(client: TestClient, fakes, synth, events) -> None:
    r = client.post(f"{BASE}/memory/hindsight/import", json={"session_id": "s_main"})
    assert r.status_code == 400 and _err(r) == {"code": "confirm_required", "message": "confirm:true is required"}
    assert client.post(f"{BASE}/memory/hindsight/import", json={"session_id": "s_other", "confirm": True}).status_code == 404
    assert client.post(f"{BASE}/memory/hindsight/import", json={"confirm": True}).status_code == 404
    assert fakes[0].calls == []
    from ginno_runtime.memory.hindsight import target as hindsight_target

    bank_for = lambda project: hindsight_target(project)[1]  # noqa: E731 — 与 core 读库同一口径
    r = client.post(f"{BASE}/memory/hindsight/import", json={"session_id": "s_proj", "confirm": True, "request_id": "ri"})
    assert r.status_code == 200 and r.json() == {"ok": True, "proposals": [], "bank": bank_for("other")}
    assert fakes[0].calls[0][1] == {"agent_id": "dev", "session_id": "s_proj", "bank": bank_for("other"),
                                    "confirm": True, "request_id": "ri"}
    assert events == [("memory.changed", {"draft": False, "agent_id": "dev", "action": "import_hindsight", "entry_id": None,
                                          "proposal_id": None, "session_id": "s_proj", "turn_id": None, "request_id": "ri"})]
    fakes[0].results["import_hindsight"] = {"ok": False, "code": "hindsight_unavailable"}
    r = client.post(f"{BASE}/memory/hindsight/import", json={"session_id": "s_main", "confirm": True,
                                                           "bank": bank_for("default")})
    assert r.status_code == 503 and _err(r)["code"] == "hindsight_unavailable"
    assert len(events) == 1  # 失败不推送
    # bank 只能是这条会话所属项目的库：换一个 bank = 跨项目读取 → 422，且不进 core
    fakes[0].calls.clear()
    r = client.post(f"{BASE}/memory/hindsight/import", json={"session_id": "s_main", "confirm": True, "bank": "other-project-bank"})
    assert r.status_code == 422 and _err(r)["code"] == "invalid_action" and fakes[0].calls == []


# -------------------------------------------------------------- entries ----

def _entry(text="a fact") -> str:
    return agent_store("dev").create(text, source_session="s_main", turn_id="u1").id


def test_entry_sources(client: TestClient, fakes) -> None:
    eid = _entry()
    fakes[0].sources[eid] = [{"session_id": "s_main", "turn_id": "u1", "message_id": "u1", "role": "user", "excerpt": "a"}]
    assert client.get(f"{BASE}/memories/nope/sources").status_code == 404
    assert _err(client.get(f"{BASE}/memories/nope/sources"))["code"] == "entry_not_found"
    assert client.get(f"/api/agents/{OTHER}/memories/{eid}/sources").status_code == 404  # 跨 agent 统一 404
    r = client.get(f"{BASE}/memories/{eid}/sources")
    assert r.json() == {"ok": True, "entry_id": eid, "sources": fakes[0].sources[eid]}


def test_archive_restore_and_tombstones(client: TestClient, fakes, events) -> None:
    eid = _entry()
    gone = _entry("to delete")
    agent_store("dev").delete(gone)
    for path in ("archive", "restore"):
        r = client.post(f"{BASE}/memories/{gone}/{path}")
        assert r.status_code == 404 and _err(r)["code"] == "entry_not_found"  # 墓碑 = 不存在，不复活
        assert client.post(f"{BASE}/memories/nope/{path}").status_code == 404
    assert client.post(f"{BASE}/memories/{eid}/archive", headers={"If-Match": "x"}).status_code == 400
    assert fakes[0].calls == []
    r = client.post(f"{BASE}/memories/{eid}/archive", headers={"If-Match": '"1"'})
    assert r.status_code == 200 and r.json()["entry"]["id"] == eid
    assert fakes[0].calls[0][1] == {"agent_id": "dev", "entry_id": eid, "state": "archived", "expected_revision": 1,
                                    "request_id": None}
    fakes[0].results["set_fact_state"] = {"ok": False, "code": "revision_conflict", "current_revision": 2}
    r = client.post(f"{BASE}/memories/{eid}/restore", headers={"If-Match": '"1"'})
    assert r.status_code == 412 and _err(r)["current_revision"] == 2
    assert events == [("memory.changed", {"draft": False, "agent_id": "dev", "action": "archive", "entry_id": eid,
                                          "proposal_id": None, "session_id": None, "turn_id": None, "request_id": None})]


# ------------------------------------------------------------- notify ----

def test_notify_memory_changed_keeps_legacy_shape_and_passes_extra(monkeypatch) -> None:
    import asyncio

    pushed: list[dict] = []

    async def _push(event: str, data: dict) -> None:
        pushed.append({"event": event, "data": data})

    monkeypatch.setattr(server_shared, "_push_global_event", _push)
    asyncio.run(memory_api._notify_memory_changed(draft=True))
    asyncio.run(memory_api._notify_memory_changed(draft=False, agent_id="dev", action="capture", entry_id=None))
    assert pushed == [{"event": "memory.changed", "data": {"draft": True}},
                      {"event": "memory.changed", "data": {"draft": False, "agent_id": "dev", "action": "capture", "entry_id": None}}]


def test_no_real_user_data_touched(isolated_home) -> None:
    """隔离：所有写入都落在 $GINNO_HOME（tmp），不碰 ~/.ginno。"""
    assert str(paths.home()) == str(isolated_home)
    assert paths.home() != paths.Path.home() / ".ginno"


def test_distill_checks_mode_beyond_first_200(client, fakes, synth, events, monkeypatch):
    from ginno_runtime.memory import p1_history

    for i in range(198):
        _session(f"recent_{i}", updated=2500.0)
    reads = []
    load = p1_history._load_turns

    def tracked(sid, agent_id):
        reads.append(sid)
        return load(sid, agent_id)

    monkeypatch.setattr(p1_history, "_load_turns", tracked)
    response = _distill(client, trigger="history", session_ids=["s_hind", "s_off", "s_old"])
    assert response.status_code == 200
    assert response.json().get("skipped_session_ids") == ["s_hind", "s_off"]
    assert reads == ["s_old"]
    assert [t["session_id"] for t in fakes[0].calls[0][1]["turns"]] == ["s_old"]


@pytest.mark.parametrize("trigger", ["chat", "history"])
def test_extraction_outside_event_loop(client, fakes, synth, events, monkeypatch, trigger):
    import asyncio

    real = fakes[0].propose_facts
    seen = []

    def probe(*args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            seen.append("worker")
        else:
            seen.append("loop")
        return real(*args, **kwargs)

    monkeypatch.setattr(fakes[0], "propose_facts", probe)
    response = (_capture(client) if trigger == "chat" else
                _distill(client, trigger="history", session_ids=["s_main"]))
    assert response.status_code == 200
    assert seen == ["worker"]


def test_capture_excerpt_only_forwards_selection(client, fakes, synth, events):
    response = _capture(client, turn_id="u1", excerpt="以后都用中文")
    assert response.status_code == 200
    turn, = fakes[0].calls[0][1]["turns"]
    assert turn["assistant_text"] == ""
    assert turn["user_text"] == "以后都用中文"
    assert turn["session_id"] == "s_main"
