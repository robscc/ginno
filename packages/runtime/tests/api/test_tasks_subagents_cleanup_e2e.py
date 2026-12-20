"""P2 任务中心「清理已完成子代理」端到端集成测试（隔离 HOME，真实 HTTP 路由 + 真实索引落盘）。

场景（与前端 TasksOverviewPanel 的用法一一对应）：
合成一个主会话下的 5 个子代理——成功 / 失败 / 取消（持久化 stopped）/ 运行中 /
等待中，其中成功的那个还有一个运行中的孙代（父子保护）；每个子代理带会话
jsonl、checkpoint 与产物文件。然后按前端的调用顺序走一遍：

1. ``GET /api/tasks/subagents``：只列 3 个终态，运行中/等待中不进历史；
   ``status`` 过滤词与分页（limit=2 → 两页）正确；
2. 「清理已完成」= 一次性把页面上能看到的 id 全部提交：只有终态且无存活后代
   的被归档；运行中/等待中进 ``skipped:not_terminal``；有运行中后代的进
   ``skipped:has_live_children``；
3. 归档后默认列表不可见、``include_archived=true`` 可见且 ``archived=true``；
   会话 jsonl / checkpoint / 产物 / 结果摘要逐字节未变；
4. 撤销：令牌一次性，撤销后三条重新可见，状态/摘要不变，**没有重跑**
   （索引里会话总数不变、没有出现新的 running 行、索引写次数恰为归档 1 + 撤销 1）；
5. 跨窗口第二次归档：无 ``request_id`` → 全部 ``already_archived``、零写入；
   同 ``request_id`` 重放 → ``idempotent_replay``；撤销后同 ``request_id`` 重试
   重新执行而不是重放；
6. 自动归档策略：``GET /archive/status`` 默认关闭、7/30 天，``retention_purge``
   为 ``hint_only``（服务端不删）。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime.api import tasks_overview as api
from ginno_runtime.plans import store as plan_store
from ginno_runtime.session_meta import _session_meta_list, _session_meta_upsert

pytestmark = pytest.mark.api

_NOW = time.time()
SLUG = "default"
PARENT = "main-1"
# id → 持久化状态
FIVE = {
    "sub-ok": "done",
    "sub-fail": "failed",
    "sub-cancel": "stopped",
    "sub-running": "running",
    "sub-waiting": "waiting",
}
TERMINAL = ["sub-ok", "sub-fail", "sub-cancel"]


@pytest.fixture(autouse=True)
def _clean_state():
    api.reset_subagent_archive_state_for_tests()
    plan_store.reset_child_settlement_index_for_tests()
    yield
    api.reset_subagent_archive_state_for_tests()
    plan_store.reset_child_settlement_index_for_tests()


def _put(sid: str, *, type_: str, status: str | None = None, parent: str | None = None, depth: int = 0, **sa) -> None:
    meta: dict = {"id": sid, "title": f"任务 {sid}", "type": type_, "created": _NOW - 500, "updated": _NOW, "agent_id": "dev"}
    if parent:
        meta["parent_session_id"] = parent
        meta["depth"] = depth
    if status is not None:
        meta["subagent"] = {"goal": f"goal {sid}", "status": status, "result_summary": f"结果 {sid}", "mode": "standard", **sa}
    _session_meta_upsert(SLUG, meta)


def _seed_files(sid: str) -> dict[str, str]:
    """给会话落 jsonl + checkpoint + 产物，返回相对路径 → sha256。"""
    d = paths.session_files_dir(SLUG, sid)
    (d / "checkpoints").mkdir(parents=True, exist_ok=True)
    (d / "artifacts").mkdir(exist_ok=True)
    (d / f"{_NOW:.0f}.jsonl").write_text(json.dumps({"role": "assistant", "content": f"结果 {sid}"}) + "\n", encoding="utf-8")
    (d / "checkpoints" / "c.json").write_text(json.dumps({"sid": sid, "blob": "y" * 50_000}), encoding="utf-8")
    (d / "artifacts" / "out.md").write_text(f"# 产物 {sid}\n", encoding="utf-8")
    return {
        str(p.relative_to(d)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in d.rglob("*")
        if p.is_file()
    }


@pytest.fixture
def five_subagents():
    _put(PARENT, type_="")
    for sid, st in FIVE.items():
        _put(sid, type_="subagent", status=st, parent=PARENT, depth=1)
    # 父子保护：成功项之下还有一个运行中的孙代
    _put("grand-running", type_="subagent", status="running", parent="sub-ok", depth=2)
    hashes = {sid: _seed_files(sid) for sid in [*FIVE, "grand-running"]}
    return hashes


def _list(client, **params):
    r = client.get("/api/tasks/subagents", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _archive(client, ids, request_id=None):
    body = {"session_ids": ids}
    if request_id:
        body["request_id"] = request_id
    r = client.post("/api/tasks/subagents/archive", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _undo(client, token):
    r = client.post("/api/tasks/subagents/archive/undo", json={"undo_token": token})
    assert r.status_code == 200, r.text
    return r.json()


def _index_writes(monkeypatch) -> list[str]:
    from ginno_runtime import session_meta

    calls: list[str] = []
    real = session_meta._write_index

    def _wrapped(slug, items):
        calls.append(slug)
        return real(slug, items)

    monkeypatch.setattr(session_meta, "_write_index", _wrapped)
    return calls


def _files_unchanged(hashes: dict[str, dict[str, str]]) -> None:
    for sid, rel in hashes.items():
        d = paths.session_files_dir(SLUG, sid)
        now = {str(p.relative_to(d)): hashlib.sha256(p.read_bytes()).hexdigest() for p in d.rglob("*") if p.is_file()}
        assert now == rel, f"{sid} 的会话文件被改动"


# ---- 1. 列表：只收终态，筛选 + 分页 ---------------------------------------------


def test_history_lists_only_terminal_with_filters_and_pagination(client, five_subagents):
    data = _list(client)
    assert sorted(r["session_id"] for r in data["subagents"]) == sorted(TERMINAL)
    assert data["total"] == 3 and data["offset"] == 0 and data["limit"] == api.SUBAGENT_PAGE_DEFAULT
    assert data["status_counts"] == {"success": 1, "failed": 1, "stopped": 1}
    row = next(r for r in data["subagents"] if r["session_id"] == "sub-cancel")
    assert row["status"] == "stopped" and row["archived"] is False  # 前端把 stopped 显示为 cancelled
    assert row["parent_session_id"] == PARENT and row["result_summary"] == "结果 sub-cancel"

    # 筛选：cancelled ≡ stopped；先筛选后分页
    only_cancel = _list(client, status="cancelled")
    assert [r["session_id"] for r in only_cancel["subagents"]] == ["sub-cancel"] and only_cancel["total"] == 1
    # 分页：limit=2 → 第 0 页 2 条、第 2 页 1 条、第 4 页空，total 恒为 3
    p0, p1, p2 = _list(client, limit=2), _list(client, limit=2, offset=2), _list(client, limit=2, offset=4)
    assert [len(p["subagents"]) for p in (p0, p1, p2)] == [2, 1, 0]
    assert {p["total"] for p in (p0, p1, p2)} == {3}
    assert {r["session_id"] for r in p0["subagents"] + p1["subagents"]} == set(TERMINAL)
    # 非法过滤词 422（前端固定枚举 success/failed/cancelled 都合法）
    assert client.get("/api/tasks/subagents", params={"status": "running"}).status_code == 422


# ---- 2–5. 清理 → 撤销 → 跨窗口幂等（一条完整用户路径）--------------------------


def test_cleanup_archives_only_terminal_then_undo_restores_without_rerun_then_cross_window_idempotent(
    client, five_subagents, monkeypatch
):
    writes = _index_writes(monkeypatch)
    sessions_before = sorted(m["id"] for m in _session_meta_list(SLUG))

    # 「清理已完成」：前端把页面上可清理项全部提交；这里故意把 5 个都交上去，
    # 验证服务端二次校验——运行中/等待中绝不被归档。
    res = _archive(client, list(FIVE), request_id="win-A-1")
    assert res["ok"] is True and res["request_id"] == "win-A-1"
    assert sorted(a["session_id"] for a in res["archived"]) == ["sub-cancel", "sub-fail"]
    assert res["archived_count"] == 2
    assert {s["session_id"]: s["reason"] for s in res["skipped"]} == {
        "sub-ok": "has_live_children",  # 成功，但下面还有运行中的孙代
        "sub-running": "not_terminal",
        "sub-waiting": "not_terminal",
    }
    assert res["skipped"][0]["session_id"] == "sub-ok" and res["skipped"][0]["children"] == ["grand-running"]
    skipped_status = {s["session_id"]: s.get("status") for s in res["skipped"]}
    assert skipped_status["sub-running"] == "running" and skipped_status["sub-waiting"] == "waiting"
    token = res["undo_token"]
    assert token and res["undo_expires_at"] > time.time()
    assert writes == [SLUG]  # 整批一次索引写

    # 归档后：默认列表不可见；include_archived 可见且带标记；成功项仍在默认列表
    default = _list(client)
    assert [r["session_id"] for r in default["subagents"]] == ["sub-ok"] and default["total"] == 1
    with_arch = _list(client, include_archived=True)
    assert sorted(r["session_id"] for r in with_arch["subagents"]) == sorted(TERMINAL)
    arch = {r["session_id"]: r for r in with_arch["subagents"]}
    assert arch["sub-fail"]["archived"] is True and arch["sub-fail"]["archived_by"] == "user"
    assert arch["sub-ok"]["archived"] is False
    # 非终态的归档标记没被写进去
    for sid in ("sub-running", "sub-waiting", "grand-running"):
        assert "archived_at" not in _sub(sid)
    # 只改索引元数据：会话 jsonl / checkpoint / 产物 / 结果摘要原样
    _files_unchanged(five_subagents)
    assert _sub("sub-fail")["result_summary"] == "结果 sub-fail"
    for sid in TERMINAL:
        assert "archived" not in next(m for m in _session_meta_list(SLUG) if m["id"] == sid)  # 不碰侧栏归档旗标

    # 撤销：两条恢复可见，状态/摘要不变，且没有重跑
    undone = _undo(client, token)
    assert undone["ok"] is True and sorted(undone["unarchived"]) == ["sub-cancel", "sub-fail"] and undone["skipped"] == []
    assert writes == [SLUG, SLUG]  # 归档 1 次 + 撤销 1 次，仅此两次索引写
    restored = _list(client)
    assert sorted(r["session_id"] for r in restored["subagents"]) == sorted(TERMINAL)
    assert all(r["archived"] is False for r in restored["subagents"])
    fail = next(r for r in restored["subagents"] if r["session_id"] == "sub-fail")
    assert fail["status"] == "failed" and fail["result_summary"] == "结果 sub-fail"
    assert sorted(m["id"] for m in _session_meta_list(SLUG)) == sessions_before  # 没有新会话 = 没重跑
    statuses = {m["id"]: m["subagent"]["status"] for m in _session_meta_list(SLUG) if m.get("type") == "subagent"}
    assert statuses == {**FIVE, "grand-running": "running"}  # 终态没有被改回 running
    _files_unchanged(five_subagents)
    # 令牌一次性：再用 404
    r = client.post("/api/tasks/subagents/archive/undo", json={"undo_token": token})
    # 错误体被全局 HTTPException handler 展平为顶层 {ok, code, error}（前端只看状态码）
    assert r.status_code == 404 and r.json()["code"] == "UNDO_UNKNOWN"

    # 跨窗口：窗口 A 用同一 request_id 重试 → 撤销后应重新执行（而不是重放旧响应）
    again = _archive(client, ["sub-fail"], request_id="win-A-1")
    assert again.get("idempotent_replay") is not True and [a["session_id"] for a in again["archived"]] == ["sub-fail"]
    assert writes == [SLUG, SLUG, SLUG]
    # 窗口 A 网络重试：同 request_id 同 ids → 原样重放，零写入
    replay = _archive(client, ["sub-fail"], request_id="win-A-1")
    assert replay["idempotent_replay"] is True and replay["archived_count"] == 1 and replay["undo_token"] == again["undo_token"]
    assert writes == [SLUG, SLUG, SLUG]
    # 窗口 B（不知道 A 的 request_id）对同一项再清理 → already_archived，零写入、无新令牌
    cross = _archive(client, ["sub-fail"])
    assert cross["archived"] == [] and cross["archived_count"] == 0 and cross["undo_token"] is None
    assert [a["session_id"] for a in cross["already_archived"]] == ["sub-fail"]
    assert cross["already_archived"][0]["archived_at"] == again["archived"][0]["archived_at"]
    assert writes == [SLUG, SLUG, SLUG]
    # 同 request_id 不同 ids → 409
    r = client.post("/api/tasks/subagents/archive", json={"session_ids": ["sub-cancel"], "request_id": "win-A-1"})
    assert r.status_code == 409 and r.json()["code"] == "REQUEST_ID_CONFLICT"
    _files_unchanged(five_subagents)


def _sub(sid: str) -> dict:
    return next(m for m in _session_meta_list(SLUG) if m["id"] == sid)["subagent"]


# ---- 6. 自动归档策略：只读、默认关闭 ------------------------------------------


def test_auto_archive_policy_is_read_only_hint(client, five_subagents):
    r = client.get("/api/tasks/subagents/archive/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["policy"] == {
        "auto_archive_enabled": False,
        "auto_archive_after_days": 7,
        "retention_days": 30,
        "retention_purge": "hint_only",
        "source": "default",
    }
    assert body["undo_ttl_s"] == api.ARCHIVE_UNDO_TTL_S
    assert body["stats"]["archived_total"] == 0 and body["stats"]["past_retention"] == 0
    settings_file = paths.home() / "settings.json"
    existed = settings_file.exists()
    mtime = settings_file.stat().st_mtime_ns if existed else None
    client.get("/api/tasks/subagents/archive/status")
    # 不写 settings（前端因此把策略卡做成只读）
    assert (settings_file.stat().st_mtime_ns if settings_file.exists() else None) == mtime
