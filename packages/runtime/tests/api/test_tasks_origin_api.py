"""API tests: ``GET /api/tasks`` 的发起身份标签与筛选（P13-01/02/05/06）。

* 历史形状不变：不带参数仍是裸数组（侧栏全局运行数按此口径）；
* ``agent_id`` / ``status`` 服务端先筛选再分页，``running_total`` 与
  ``origins`` 恒为全局口径（筛选不影响全局计数）；
* 行与详情附 ``origin`` 标签视图，且不比原始 record 多出任何路径/日志/
  源会话标题字段（公共查看不扩大控制）；
* 系统与历史来源缺失的任务不被误标为默认人。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ginno_runtime import session_meta
from ginno_runtime.agents import registry as agent_registry
from ginno_runtime.tasks import get_registry
from ginno_runtime.tasks import origin as task_origin
from ginno_runtime.tasks import store as task_store
from ginno_runtime.tools.tasks import build_task_tools

pytestmark = pytest.mark.api

_NOW = time.time()


def _agent(agent_id: str, name: str) -> None:
    if agent_registry.get_agent(agent_id) is None:
        agent_registry.create_agent({"id": agent_id, "name": name})


def _session(sid: str, agent_id: str) -> None:
    session_meta._session_meta_upsert("default", {
        "id": sid, "title": f"title-{sid}", "agent_id": agent_id, "created": _NOW, "updated": _NOW,
    })


def _spawn(sid: str | None) -> dict:
    return get_registry().spawn(command="sleep 30", title=f"task-{sid}", cwd=None,
                                origin_session=sid, origin_turn=None, notify=False)


def _wait_terminal(client: TestClient, task_id: str, timeout_s: float = 8.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        rec = client.get(f"/api/tasks/{task_id}").json()
        if rec.get("status") != "running":
            return rec
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not settle")


@pytest.fixture
def seeded(client: TestClient) -> dict[str, str]:
    """devo 1 运行；reso 1 运行 + 1 完成；系统 1 运行；历史缺失 1 完成。"""
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-devo", "devo")
    _session("s-reso", "reso")
    dev = _spawn("s-devo")
    res_run = _spawn("s-reso")
    res_done = _spawn("s-reso")
    get_registry().stop(res_done["id"])
    _wait_terminal(client, res_done["id"])
    sys_rec = get_registry().register_external({"title": "sys"})  # 无发起会话 → system
    legacy = {"id": "t_legacy01", "status": "finished", "exit_code": 0, "started_at": _NOW - 50,
              "ended_at": _NOW - 40, "origin_session": "s-deleted-long-ago"}
    task_store.write_index({**task_store.read_index(), legacy["id"]: legacy})
    return {"dev": dev["id"], "res_run": res_run["id"], "res_done": res_done["id"],
            "sys": sys_rec["id"], "legacy": legacy["id"]}


def test_legacy_shape_unchanged_and_counts_global(client: TestClient, seeded):
    legacy = client.get("/api/tasks")
    assert legacy.status_code == 200
    rows = legacy.json()
    assert isinstance(rows, list) and len(rows) == 5
    ids = [r["id"] for r in rows]
    assert set(ids[:3]) == {seeded["sys"], seeded["res_run"], seeded["dev"]}  # running 置顶
    assert all("origin" not in r for r in rows), "历史形状不得附加视图键"
    # 侧栏口径：全局运行 3（devo + reso + system），与筛选无关
    assert sum(1 for r in rows if r["status"] == "running") == 3


def test_filter_by_agent_then_status_with_global_counts(client: TestClient, seeded):
    page = client.get("/api/tasks", params={"agent_id": "reso"}).json()
    assert page["ok"] and page["total"] == 2
    assert {t["id"] for t in page["tasks"]} == {seeded["res_run"], seeded["res_done"]}
    assert page["running_total"] == 3, "筛选不得改变全局运行数"
    assert page["all_total"] == 5

    running = client.get("/api/tasks", params={"agent_id": "reso", "status": "running"}).json()
    assert [t["id"] for t in running["tasks"]] == [seeded["res_run"]]
    assert running["total"] == 1 and running["running_total"] == 3

    done = client.get("/api/tasks", params={"status": "done"}).json()
    assert {t["id"] for t in done["tasks"]} == {seeded["res_done"], seeded["legacy"]}
    assert done["total"] == 2 and done["running_total"] == 3

    cleared = client.get("/api/tasks", params={"status": "running"}).json()
    assert cleared["total"] == 3 and cleared["running_total"] == 3

    # 分组分面不受筛选影响：deo/reso 各自的全局计数
    facets = {(f["filter"], f["filter_id"]): f for f in page["origins"]}
    assert facets[("agent", "reso")]["total"] == 2 and facets[("agent", "reso")]["running"] == 1
    assert facets[("agent", "devo")]["total"] == 1
    assert facets[("kind", "system")]["running"] == 1
    assert facets[("kind", "unknown")]["total"] == 1

    assert client.get("/api/tasks", params={"status": "bogus"}).status_code == 422
    sys_only = client.get("/api/tasks", params={"kind": "system"}).json()
    assert [t["id"] for t in sys_only["tasks"]] == [seeded["sys"]]
    unknown_only = client.get("/api/tasks", params={"kind": "unknown"}).json()
    assert {t["id"] for t in unknown_only["tasks"]} == {seeded["legacy"]}


def test_filter_before_pagination_and_dedupe_by_id(client: TestClient, seeded):
    # 全部 5 条按 running 置顶；reso 的完成记录在第 2 页——先筛选再分页不误报空
    all_p2 = client.get("/api/tasks", params={"offset": 4, "limit": 4}).json()
    assert all_p2["total"] == 5 and len(all_p2["tasks"]) == 1
    only = client.get("/api/tasks", params={"agent_id": "reso", "offset": 4, "limit": 4}).json()
    assert only["total"] == 2 and len(only["tasks"]) == 0 and only["offset"] == 4
    reso_page = client.get("/api/tasks", params={"agent_id": "reso", "offset": 1, "limit": 1}).json()
    assert reso_page["total"] == 2 and [t["id"] for t in reso_page["tasks"]] == [seeded["res_done"]]
    assert len({t["id"] for t in client.get("/api/tasks", params={"limit": 500}).json()["tasks"]}) == 5


def test_rows_and_detail_carry_origin_without_extra_sources(client: TestClient, seeded):
    page = client.get("/api/tasks", params={"agent_id": "devo"}).json()
    row = page["tasks"][0]
    raw = next(r for r in client.get("/api/tasks").json() if r["id"] == row["id"])
    # 筛选/分页行比裸记录多两个视图键：origin（发起身份）+ source_session
    # （来源会话展示视图：id/title/available/archived）。
    assert set(row) == set(raw) | {"origin", "source_session"}, "筛选视图只允许多出视图键"
    assert row["origin"] == {
        "kind": "agent", "agent_id": "devo", "agent_name": "开发助手", "name_source": "live",
        "agent_missing": False, "agent_archived": False, "short_id": "devo",
        "name_duplicate": False, "member_id": None, "team_id": None, "team_name": None,
        "team_missing": False,
    }
    detail = client.get(f"/api/tasks/{seeded['res_done']}").json()
    assert detail["origin"]["kind"] == "agent" and detail["origin"]["agent_id"] == "reso"
    assert "lines" not in detail and "session_title" not in detail
    # origin 视图仍只含角色/团队标签：不混入源会话标题（P13 契约）
    assert not any("title" in k and k != "origin_agent_name_snapshot" for k in row["origin"])

    sys_view = client.get(f"/api/tasks/{seeded['sys']}").json()["origin"]
    assert sys_view["kind"] == "system" and sys_view["agent_id"] is None
    legacy_view = client.get(f"/api/tasks/{seeded['legacy']}").json()["origin"]
    assert legacy_view["kind"] == "unknown", "历史来源缺失不得标成当前默认人"
    # 列表行与详情的 origin 字段逐键一致（详情先查也一样）
    legacy_row = next(r for r in client.get("/api/tasks", params={"limit": 500}).json()["tasks"]
                      if r["id"] == seeded["legacy"])
    assert legacy_row["origin"] == legacy_view
    assert {k: legacy_row.get(k) for k in task_origin.ORIGIN_KEYS} == \
        {k: client.get(f"/api/tasks/{seeded['legacy']}").json().get(k) for k in task_origin.ORIGIN_KEYS}


def test_filtering_does_not_widen_control(client: TestClient, seeded):
    """公共入口能看到任务，但日志/停止/删除仍只走既有端点与既有门禁。"""
    tid = seeded["dev"]
    page = client.get("/api/tasks", params={"agent_id": "devo"}).json()
    assert page["tasks"][0]["id"] == tid
    # 列表/详情响应里没有任何日志内容；日志只经既有 /logs 端点
    assert "lines" not in client.get(f"/api/tasks/{tid}").json()
    logs = client.get(f"/api/tasks/{tid}/logs").json()
    assert set(logs) == {"status", "lines", "total"}
    stopped = client.post(f"/api/tasks/{tid}/stop")
    assert stopped.status_code == 200 and stopped.json()["task"]["origin_agent_id"] == "devo"
    # 本机用户权限不变：日志可读、可删除（REST 面向本机用户，不经会话门禁）
    assert client.get(f"/api/tasks/{tid}/logs").status_code == 200
    assert client.delete(f"/api/tasks/{tid}").status_code == 200
    assert client.get(f"/api/tasks/{tid}").status_code == 404


def test_legacy_personal_session_is_not_attributed_to_current_agent(client: TestClient, seeded):
    """升级前的旧记录只认结构性证据：个人会话当前绑定谁都不是发起人证据。"""
    _agent("devo", "开发助手")
    _session("s-cur", "devo")
    legacy = {"id": "t_legacy02", "status": "finished", "exit_code": 0, "started_at": _NOW - 9,
              "ended_at": _NOW - 8, "origin_session": "s-cur"}
    task_store.write_index({**task_store.read_index(), legacy["id"]: legacy})

    # 详情先于列表被访问（任务卡轮询路径）
    detail = client.get(f"/api/tasks/{legacy['id']}").json()
    assert detail["origin"]["kind"] == "unknown" and detail["origin"]["agent_id"] is None
    assert {k: detail.get(k) for k in task_origin.ORIGIN_KEYS} == task_origin.unknown_origin()
    page = client.get("/api/tasks", params={"agent_id": "devo"}).json()
    assert legacy["id"] not in {t["id"] for t in page["tasks"]}, "旧记录不得被当前绑定的人筛出来"
    # seeded 的历史缺失 + 本条；没有一条被归到 devo 名下
    assert client.get("/api/tasks", params={"kind": "unknown"}).json()["total"] == 2
    # 无来源的旧记录同样不猜 system
    nosrc = {**legacy, "id": "t_legacy03", "origin_session": None}
    task_store.write_index({**task_store.read_index(), nosrc["id"]: nosrc})
    assert client.get("/api/tasks/t_legacy03").json()["origin"]["kind"] == "unknown"
    assert client.get("/api/tasks", params={"kind": "system"}).json()["total"] == 1  # 仅 seeded 的系统任务


def test_tool_layer_log_gate_does_not_touch_local_user_rest(client: TestClient):
    """P13-05：工具层把日志收紧到发起会话后，本机用户（任务中心）仍可读、可停、可删。

    同一任务、同一时刻：非发起会话经 bg_logs 五条路径全部被拒且不产生
    artifact；REST /logs 返回日志行，stop/delete 200。
    """
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-owner", "devo")
    _session("s-other", "reso")
    tid = _spawn("s-owner")["id"]
    assert task_store.append_log(tid, "REST-ONLY-LINE\n") is None
    other_logs = build_task_tools(workspace=None, session_id="s-other")[2]
    anon_logs = build_task_tools(workspace=None, session_id=None)[2]
    for tool in (other_logs, anon_logs):
        for kw in ({"tail": 5}, {"full": True}, {"tail": 5, "full": True},
                   {"snapshot": True}, {"since": "snap-x"}):
            res = tool.invoke({"task_id": tid, **kw})
            # 经 invoke 的返回形状随调用上下文是 (content, artifact) 或裸 content
            text, artifact = res if isinstance(res, tuple) else (res, None)
            assert text.startswith("[error]") and artifact is None, (kw, repr(res))
        assert "REST-ONLY-LINE" not in tool.invoke({"task_id": tid})
    # 公共列表/详情照常可见（元数据 + 标签），不含日志
    page = client.get("/api/tasks", params={"agent_id": "devo"}).json()
    assert page["tasks"][0]["id"] == tid
    assert page["total"] == 1 and page["running_total"] == 1
    assert client.get(f"/api/tasks/{tid}").json()["origin"]["agent_id"] == "devo"
    logs = client.get(f"/api/tasks/{tid}/logs", params={"tail": 5}).json()
    assert logs["lines"] == ["REST-ONLY-LINE"]
    assert client.post(f"/api/tasks/{tid}/stop").status_code == 200
    assert client.delete(f"/api/tasks/{tid}").status_code == 200


# ---- source_session：任务中心「来源会话」展示与跳转视图（2026-12-26）--------

def test_source_session_view_resolves_title_availability_and_archive(client: TestClient, seeded):
    """source_session：会话存在 → title+available；已删 → available=False；
    无 origin_session → null；归档 → archived=True；只暴露 id/title/available/archived。"""
    _agent("devo", "开发助手")
    session_meta._session_meta_upsert("default", {
        "id": "s-arch", "title": "归档会话", "agent_id": "devo",
        "archived": True, "created": _NOW, "updated": _NOW,
    })
    archived = _spawn("s-arch")
    page = client.get("/api/tasks", params={"limit": 500}).json()
    by_id = {t["id"]: t for t in page["tasks"]}

    dev_view = by_id[seeded["dev"]]["source_session"]
    assert dev_view == {
        "id": "s-devo", "title": "title-s-devo", "available": True, "archived": False,
    }
    assert set(dev_view) == {"id", "title", "available", "archived"}

    legacy_view = by_id[seeded["legacy"]]["source_session"]
    assert legacy_view["id"] == "s-deleted-long-ago"
    assert legacy_view["available"] is False and legacy_view["title"] == "" and legacy_view["archived"] is False

    assert by_id[seeded["sys"]]["source_session"] is None  # 无发起会话（系统任务）

    arch_view = by_id[archived["id"]]["source_session"]
    assert arch_view["title"] == "归档会话" and arch_view["available"] is True and arch_view["archived"] is True

    # 详情与列表逐字段一致
    detail = client.get(f"/api/tasks/{seeded['dev']}").json()
    assert detail["source_session"] == dev_view
    # 裸列表（历史形状）不附加任何视图键
    raw = next(r for r in client.get("/api/tasks").json() if r["id"] == seeded["dev"])
    assert "source_session" not in raw and "origin" not in raw
