"""Agent13 外壳 QA（P07-01 公共知识库）。

证据表里 P07-01 是「未执行（集成树无断言）」。这里在 dist sidecar + 真实 Chromium 上补：

1. 功能：同一个公共库（含 K0 文档）下，两个角色分别经模型工具 ``obsidian_recall``
   检索同一关键词 → 命中的相对路径、标题、库 ID 一致；新增公共文档后再次检索对
   后发起方可见；私有记忆目录、本能目录与库外目录里的同关键词诱饵文档 0 命中。
2. 显示：知识库页列出公共文档及其相对路径；个人 / 团队两空间入口名称与图标一致；
   智能体设置页没有「每人独立知识源」配置；页面无私有范围标签。

模型用 GINNO_FAKE_LLM 剧本（按消息路由的工具调用），不触发真实请求；HOME/GINNO_HOME
隔离到 tmp；工具结果以 ``/api/sessions/{sid}/history`` 的 tool block 为真源。
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path

import pytest

import test_packaged_ui_a13_shell_nav as nav

pytestmark = pytest.mark.e2e

KEY = "zebracore"
QUERY = "部署手册 zebracore"


def _recall_pair(answer: str) -> list:
    call = {"name": "obsidian_recall", "args": {"query": QUERY}}
    return [{"when": "查部署", "tool_calls": [call]}, {"when": "查部署", "content": answer}]


def _prepare_vault(root: Path, tag: str) -> Path:
    vault = root / "vault" / "Ginno"
    (vault / "Raw").mkdir(parents=True)
    (vault / "Wiki").mkdir()
    (vault / "Raw" / "deploy-k0.md").write_text(
        f"---\ntitle: 部署手册\n---\n# 部署手册\n{KEY} 部署步骤 K0MARK{tag} 第一步\n", encoding="utf-8")
    return vault


def _add_doc(vault: Path) -> None:
    (vault / "Raw" / "deploy-k1.md").write_text(
        f"---\ntitle: 部署手册二\n---\n# 部署手册二\n{KEY} 第二步 K1MARK\n", encoding="utf-8")


def _tool_hits(shell, sid: str) -> list:
    msgs = shell.api(f"/api/sessions/{sid}/history")["messages"]
    hits = []
    for m in msgs:
        for b in m.get("blocks", []):
            if b.get("kind") == "tool" and b.get("name") == "obsidian_recall" and not b.get("pending"):
                body = json.loads(b["content"])
                assert body.get("ok") is True, body
                hits.append(body["hits"])
    return hits


def _open_and_send(page, title: str, agent_id: str, text: str):
    page.reload(wait_until="load")
    page.locator(f"[data-agent-group-name='{agent_id}']").wait_for(state="visible", timeout=30_000)
    page.get_by_text(title, exact=True).first.click()
    ta = page.locator("textarea:visible").first
    ta.wait_for(state="visible", timeout=15_000)
    ta.click()
    ta.fill(text)
    ta.press("Enter")


def test_p07_01_public_knowledge_is_shared_consistent_and_excludes_private_dirs(tmp_path):
    nav._require_runtime()
    tag = secrets.token_hex(4)
    vault = _prepare_vault(tmp_path, tag)
    scripts = _recall_pair("done-a") + _recall_pair("done-b") + _recall_pair("done-c")
    settings = nav._settings("zh-CN")
    settings["knowledge"] = {"enabled": True, "vault_path": str(vault), "auto_inject": False}
    home = tmp_path / "home"
    # 诱饵：私有记忆目录 / 本能目录 / 库外目录，各放一篇同关键词文档
    for rel in ("agents/dev/MEMORY.md", "agents/research/MEMORY.md", "instincts/dev/active/decoy.md",
                "outside/decoy.md"):
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {KEY} 部署手册 PRIVDECOY{tag}\n", encoding="utf-8")
    gen = nav._boot(tmp_path, settings=settings,
                    env={"GINNO_FAKE_LLM_SCRIPTS": json.dumps(scripts, ensure_ascii=False)})
    shell = next(gen)
    page, port = shell.page, shell.port
    try:
        assert shell.api("/api/agents", {"id": "qa_r", "name": "QA调研", "description": "x",
                                         "system_prompt": "x", "provider": "custom", "model": "m"})["ok"]
        pages = shell.api("/api/kb/wiki/list")
        assert pages["ok"] and [p["path"] for p in pages["pages"]] == ["Raw/deploy-k0.md"], pages
        vault_id = pages["vault_id"]
        sids = {}
        for agent, title in (("dev", "查部署-dev"), ("qa_r", "查部署-qa_r")):
            s = shell.api("/api/sessions", {"project_slug": "default", "workspace": str(tmp_path),
                                            "title": title, "agent_id": agent})
            sids[agent] = s["id"]
        # 先确认诱饵不在公共库里
        assert "PRIVDECOY" not in json.dumps(pages)

        hits = {}
        for agent, title in (("dev", "查部署-dev"), ("qa_r", "查部署-qa_r")):
            _open_and_send(page, title, agent, "查部署")
            import time
            deadline = time.time() + 20
            while time.time() < deadline and not _tool_hits(shell, sids[agent]):
                time.sleep(0.3)
            hits[agent] = _tool_hits(shell, sids[agent])
            assert len(hits[agent]) == 1, (agent, hits[agent])
        dev_paths = [(h["path"], h["title"]) for h in hits["dev"][0]]
        r_paths = [(h["path"], h["title"]) for h in hits["qa_r"][0]]
        assert dev_paths == r_paths == [("Raw/deploy-k0.md", "部署手册")], (dev_paths, r_paths)
        assert all(f"K0MARK{tag}" in h["summary"] for h in hits["dev"][0] + hits["qa_r"][0])
        assert "PRIVDECOY" not in json.dumps(hits), "检索扫到了私有目录"
        for h in hits["dev"][0] + hits["qa_r"][0]:
            assert not h["path"].startswith("/"), h  # 相对路径（公共库内）
        # 索引版本一致：两次检索之间 K0 的 modified 未变
        pages2 = shell.api("/api/kb/wiki/list")
        assert pages2["vault_id"] == vault_id
        assert pages2["pages"][0]["modified"] == pages["pages"][0]["modified"]

        # 新增公共文档后再次检索：对后发起方可见
        _add_doc(vault)
        _open_and_send(page, "查部署-qa_r", "qa_r", "查部署")
        import time
        deadline = time.time() + 20
        while time.time() < deadline and len(_tool_hits(shell, sids["qa_r"])) < 2:
            time.sleep(0.3)
        third = _tool_hits(shell, sids["qa_r"])[1]
        assert sorted(h["path"] for h in third) == ["Raw/deploy-k0.md", "Raw/deploy-k1.md"], third
        assert "PRIVDECOY" not in json.dumps(third)

        # ---- 显示 ----
        page.set_viewport_size({"width": 1280, "height": 800})
        page.goto(f"{shell.base}/kb", wait_until="load")
        page.get_by_text("Raw/deploy-k1.md").first.wait_for(state="visible", timeout=20_000)
        main = page.evaluate("() => (document.querySelector('main') || document.body).innerText")
        for needle in ("知识库", "部署手册", "Raw/deploy-k0.md", "Raw/deploy-k1.md"):
            assert needle in main, needle
        assert "私有" not in main and "本能" not in main, "知识库页出现私有范围标签"
        assert nav._overflow(page) <= 1
        nav._shot(page, "P07-01", "zh-CN", "light", "1280x800", "kb")
        page.set_viewport_size({"width": 390, "height": 844})
        page.reload(wait_until="load")
        page.get_by_text("Raw/deploy-k1.md").first.wait_for(state="visible", timeout=20_000)
        assert nav._overflow(page) <= 1
        nav._shot(page, "P07-01", "zh-CN", "light", "390x844", "kb")

        # 入口名称与图标在两空间一致
        page.set_viewport_size({"width": 1280, "height": 800})
        page.goto(f"{shell.base}/", wait_until="load")
        page.locator("aside [data-sidebar-entry='kb']").first.wait_for(state="visible", timeout=30_000)
        personal = [r for r in nav._footer_rows(page) if r[0] == "/kb"]
        team_tab = page.get_by_role("tablist").get_by_role("tab").nth(1)
        team_tab.click()
        page.wait_for_url(lambda url: url.rstrip("/").endswith("/team"), timeout=15_000)
        page.wait_for_timeout(600)
        team = [r for r in nav._footer_rows(page) if r[0] == "/kb"]
        assert personal == team == [["/kb", "知识库", "lucide-book-open", personal[0][3]]]

        # 智能体设置页：没有每人独立的知识源配置
        page.goto(f"{shell.base}/settings/agents/qa_r", wait_until="load")
        page.wait_for_timeout(1_500)
        tabs = page.evaluate("() => [...document.querySelectorAll('[role=tab]')].map(t => t.innerText)")
        assert not any(("知识" in t) or ("Knowledge" in t) for t in tabs), tabs
        main_txt = page.evaluate("() => (document.querySelector('main') || document.body).innerText")
        assert "知识源" not in main_txt and "Knowledge source" not in main_txt
        nav._shot(page, "P07-01", "zh-CN", "light", "1280x800", "agent-settings")
    finally:
        gen.close()


# ---- P07-01「获准团队检索」：与个人侧同一公共库、同一来源，不扫私有目录 -----------------


def _invoke(port: int, sid: str, text: str, turn_id: str) -> list[str]:
    """独立 WS 客户端跑一个回合（团队 成员 工作台的发送等价入口），返回事件名。"""
    from websockets.sync.client import connect

    names: list[str] = []
    with connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sid}", open_timeout=10, max_size=None) as ws:
        ws.send(json.dumps({"type": "invoke", "message": text, "turn_id": turn_id}))
        while True:
            ev = json.loads(ws.recv(timeout=60))
            names.append(str(ev.get("event")))
            if ev.get("event") == "error":
                raise AssertionError(ev)
            if ev.get("event") == "message.end":
                return names


def _wait_hits(shell, sid: str, n: int, timeout: float = 20.0) -> list:
    import time

    deadline = time.time() + timeout
    while time.time() < deadline and len(_tool_hits(shell, sid)) < n:
        time.sleep(0.3)
    return _tool_hits(shell, sid)


def test_p07_01_team_member_retrieves_the_same_public_knowledge_as_personal(tmp_path):
    """qa-shell §5 遗留：「获准团队检索」未覆盖。团队 成员 经 obsidian_recall 检索同一
    关键词，命中的路径 / 标题 / source_id 与个人角色逐字一致；新增公共文档对团队同样
    可见；私有记忆与本能目录诱饵 0 命中。显示：成员工作台的工具卡可读出来源标题。"""
    nav._require_runtime()
    tag = secrets.token_hex(4)
    vault = _prepare_vault(tmp_path, tag)
    scripts = _recall_pair("done-a") + _recall_pair("done-b") + _recall_pair("done-c")
    settings = nav._settings("zh-CN")
    settings["knowledge"] = {"enabled": True, "vault_path": str(vault), "auto_inject": False}
    home = tmp_path / "home"
    for rel in ("agents/dev/MEMORY.md", "agents/writer/MEMORY.md", "instincts/writer/active/decoy.md",
                "outside/decoy.md"):
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {KEY} 部署手册 PRIVDECOY{tag}\n", encoding="utf-8")
    gen = nav._boot(tmp_path, settings=settings,
                    env={"GINNO_FAKE_LLM_SCRIPTS": json.dumps(scripts, ensure_ascii=False)})
    shell = next(gen)
    page, port = shell.page, shell.port
    try:
        team = shell.api("/api/teams", {"name": "知识检索团队", "project_slug": "default"})["team"]
        member = shell.api(f"/api/teams/{team['id']}/members",
                           {"agent_id": "writer", "display_name": "写手"})["member"]
        member_sid = member["session_id"]
        assert shell.api(f"/api/sessions/{member_sid}")["type"] == "team-member"
        pages = shell.api("/api/kb/wiki/list")
        vault_id = pages["vault_id"]

        # 个人角色（开发助手）与团队 成员（写作助手）分别检索同一关键词
        personal = shell.api("/api/sessions", {"project_slug": "default", "workspace": str(tmp_path),
                                               "title": "个人检索-dev", "agent_id": "dev"})
        _invoke(port, personal["id"], "查部署", "p-personal")
        p_hits = _wait_hits(shell, personal["id"], 1)
        assert len(p_hits) == 1, p_hits
        names = _invoke(port, member_sid, "查部署", "p-team")
        assert "message.end" in names and "turn.start" in names, names
        t_hits = _wait_hits(shell, member_sid, 1)
        assert len(t_hits) == 1, t_hits

        def shape(hits):
            return [(h["path"], h["title"], h.get("source_id"), h.get("matched_terms")) for h in hits[0]]

        assert shape(t_hits) == shape(p_hits) == [("Raw/deploy-k0.md", "部署手册", "s1", shape(p_hits)[0][3])], (
            shape(p_hits), shape(t_hits))
        assert all(f"K0MARK{tag}" in h["summary"] for h in t_hits[0])
        assert "PRIVDECOY" not in json.dumps(t_hits), "团队检索扫到了私有目录"
        assert all(not h["path"].startswith("/") for h in t_hits[0])

        # 新增公共文档后团队再次检索：对团队可见，索引版本（库 ID）不变
        _add_doc(vault)
        _invoke(port, member_sid, "查部署", "p-team-2")
        second = _wait_hits(shell, member_sid, 2)[1]
        assert sorted(h["path"] for h in second) == ["Raw/deploy-k0.md", "Raw/deploy-k1.md"], second
        assert "PRIVDECOY" not in json.dumps(second)
        assert shell.api("/api/kb/wiki/list")["vault_id"] == vault_id
        # 对照：个人侧此刻检索同一新文档，来源 ID 一致
        _invoke(port, personal["id"], "查部署", "p-personal-2")
        p_second = _wait_hits(shell, personal["id"], 2)[1]
        assert [(h["path"], h.get("source_id")) for h in p_second] == [(h["path"], h.get("source_id")) for h in second]

        # ---- 显示：成员工作台的工具卡可读出来源标题，无私有范围字样 ----
        page.set_viewport_size({"width": 1280, "height": 800})
        page.goto(f"{shell.base}/team", wait_until="load")
        page.get_by_test_id("team-name").wait_for(state="visible", timeout=20_000)
        assert page.get_by_test_id("team-name").inner_text() == "知识检索团队"
        page.get_by_text("写手", exact=True).first.click()
        page.get_by_test_id("composer-bound-agent").wait_for(state="visible", timeout=15_000)
        page.get_by_text("搜索知识库", exact=False).first.wait_for(state="visible", timeout=15_000)
        main = page.evaluate("() => (document.querySelector('main') || document.body).innerText")
        for needle in ("查部署", "搜索知识库", "部署手册"):
            assert needle in main, needle
        assert "私有" not in main and "本能" not in main, "成员工作台出现私有范围标签"
        assert nav._overflow(page) <= 1
        nav._shot(page, "P07-01", "zh-CN", "light", "1280x800", "team-member-recall")
        # 窄屏：团队页可读、入口一致（成员工作台在窄屏无直达入口，转录证据取自 1280 格）
        page.set_viewport_size({"width": 390, "height": 844})
        page.reload(wait_until="load")
        page.get_by_test_id("team-name").wait_for(state="visible", timeout=20_000)
        assert page.get_by_test_id("team-name").inner_text() == "知识检索团队"
        assert nav._overflow(page) <= 1
        nav._shot(page, "P07-01", "zh-CN", "light", "390x844", "team-space")
    finally:
        gen.close()
