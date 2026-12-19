"""Packaged-UI e2e（agent13 QA space）：两群同角色同话题隐私 + 个人/团队撤销。

对应 docs/agent-product-review/Ginno-Agent-端到端测试用例.md 的 P08-03、P06-02，
以及 P08「私有记忆授权」的撤销路径。it_20 证据表里 P08-03 只有「投递台账 +
挂载开关」两条，P06-02 无 UI 断言——这里补的是**真实 turn 的模型输入**：

* 隐私断言的证据是 ``GINNO_FAKE_LLM_LOG``（sidecar 进程内每次模型请求的全部
  消息原文）与 ``GET /api/sessions/{sid}/memory-usage``（本轮实际注入清单），
  不是模型自述、不是 UI 文案；
* 两群用同一角色 research、同一话题标题，靠各自投递文本里的针词在台账里区分；
* 显示验收：桌面 1280 en 浅色、窄屏 390 zh 深色、1280@200%、390@150%——团队名、
  话题名可见，切群过程逐帧采样无上一群正文/私有标记闪现，无横向溢出；
* 个人撤销 = 记忆面板「分享到全局」确认框点取消；团队撤销 = 团队记忆弹窗里
  私有条目授权「撤销」。两条都断言**撤销后的下一个 turn** 不再注入。

运行模式与防假绿同 test_packaged_ui_tasks_overview。
"""

from __future__ import annotations

import json
import time

import pytest
from playwright.sync_api import expect, sync_playwright
import test_packaged_ui_a13_space_harness as H

pytestmark = pytest.mark.e2e

M = "QA-M-私有标记-7f3a"
I = "QA-I-本能规则-9c1d"
G1 = "QA-G1-群一共享笔记-4b2e"
TOPIC = "同题"


def _seed_research(port: int) -> dict:
    entry = H._api(port, "POST", "/api/agents/research/memories", {"text": M})["entry"]
    inst = H._api(port, "POST", "/api/agents/research/instincts", {
        "id": "qa-instinct", "trigger": "QAASK", "behavior": I, "confidence": 0.9,
        "domain": "tool-usage", "scope": "global", "source": "manual", "status": "active"})
    assert inst["status"] == "active" and inst["agent_id"] == "research", inst
    return {"entry": entry, "instinct": inst}


def _two_teams(port: int) -> dict:
    """同一角色 research 加入两群（实例不同），两群各建一个同名话题。"""
    out = {}
    for key, name in (("t1", "研发群"), ("t2", "行业群")):
        team = H.create_team(port, name)
        member = H._api(port, "POST", f"/api/teams/{team['id']}/members",
                        {"agent_id": "research", "display_name": "研究员"})["member"]
        tp = H._api(port, "POST", f"/api/teams/{team['id']}/topics", {"title": TOPIC})["topic"]
        out[key] = {"id": team["id"], "name": name, "member": member, "topic": tp}
    assert out["t1"]["member"]["agent_id"] == out["t2"]["member"]["agent_id"] == "research"
    assert out["t1"]["member"]["instance_id"] != out["t2"]["member"]["instance_id"]
    return out


def _member_session_ids(port: int, group: dict) -> set[str]:
    """该成员在本群登记过的全部会话：默认会话 + 本话题的成员会话。"""
    team = H._api(port, "GET", f"/api/teams/{group['id']}")["team"]
    member = next(m for m in team["members"] if m["instance_id"] == group["member"]["instance_id"])
    sids = set(member["session_ids"]) | {member["session_id"]}
    tp = H.topic(port, group["id"], group["topic"]["topic_id"])
    sids |= set(tp["member_sessions"].get(member["instance_id"], {}).get("sids") or [])
    return {s for s in sids if s}


def _deliver_and_wait(port: int, group: dict, needle: str) -> list[dict]:
    r = H._api(port, "POST", f"/api/teams/{group['id']}/deliver",
               {"instance_id": group["member"]["instance_id"], "text": f"请回答 {needle}",
                "topic_id": group["topic"]["topic_id"]})
    assert r.get("delivery_id"), r
    rows = H.wait_delivery_settled(port, group["id"], group["topic"]["topic_id"])
    # 回帖 / 终态钩子在回执落账之后才跑完：等台账行数稳定再返回。
    time.sleep(1.0)
    return rows


# --------------------------------------------------------------------------- #
# P08-03 两群隐私边界（功能）
# --------------------------------------------------------------------------- #

def test_p08_03_two_teams_same_role_same_topic_privacy(tmp_path):
    """群一写共享笔记 G1 后，两群 + 个人会话同题提问：G1 只在群一的模型输入里；
    两群都拿不到私有 M 和本能 I；个人会话拿不到群笔记；群消息不落入个人记忆/本能。"""
    H._require_runtime()
    needles = {"t1": "QAASK-T1", "t2": "QAASK-T2", "per": "QAASK-PER"}
    sidecar, log = H.spawn(tmp_path, routed={n: f"ok {n}" for n in needles.values()})
    port = sidecar.port
    try:
        seeded = _seed_research(port)
        groups = _two_teams(port)
        # 群一写入共享笔记（TEAM.md = 全群可见的约定）；群二不写。
        assert H._api(port, "PUT", f"/api/teams/{groups['t1']['id']}/team-md", {"text": G1})["ok"]
        assert H._api(port, "GET", f"/api/teams/{groups['t2']['id']}/team-md")["text"] == ""

        for key in ("t1", "t2"):
            _deliver_and_wait(port, groups[key], needles[key])

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=1280, height=800, locale="en", theme="light")
            try:
                ws = tmp_path / "ws"
                ws.mkdir()
                personal = H.create_session(port, agent_id="research", workspace=str(ws), title="personal")
                events = H.chat_turn(page, port, personal, f"请回答 {needles['per']}")
                assert "message.end" in events, events
            finally:
                browser.close()

        # —— 模型输入台账（每个上下文取所有提到该针词的请求）——
        t1_rows = H.wait_requests(log, needles["t1"])
        t2_rows = H.wait_requests(log, needles["t2"])
        per_rows = H.wait_requests(log, needles["per"])
        assert t1_rows and t2_rows and per_rows
        t1_text = "\n".join(H.request_text(r) for r in t1_rows)
        t2_text = "\n".join(H.request_text(r) for r in t2_rows)
        per_text = "\n".join(H.request_text(r) for r in per_rows)
        # 正向对照：G1 确实进了群一的 turn context（否则下面的「不含」没有意义）。
        assert G1 in t1_text, "群一的模型输入必须带本群共享笔记 G1"
        assert G1 not in t2_text, "群二的模型输入不得出现群一的共享笔记"
        assert G1 not in per_text, "个人会话的模型输入不得出现任何群笔记"
        for label, text in (("t1", t1_text), ("t2", t2_text)):
            assert M not in text, f"{label}: 群会话的模型输入不得出现私有记忆 M"
            assert I not in text, f"{label}: 群会话的模型输入不得出现个人本能 I"
        # 正向对照：M / I 在个人会话里是生效的（I 在 turn context；M 见注入清单）。
        assert I in per_text, "个人会话应注入本人本能（对照）"

        # —— 注入清单（本轮实际注入的私有条目）——
        for key, group in groups.items():
            for sid in _member_session_ids(port, group):
                mu = H.memory_usage(port, sid)
                assert mu["scope"]["team_id"] == group["id"], (sid, mu["scope"])
                assert mu["scope"]["team_role"] in ("member", "main"), mu["scope"]
                assert mu["entries"] == [], (sid, mu["entries"])
                assert M not in json.dumps(mu, ensure_ascii=False)
        per_mu = H.memory_usage(port, personal)
        assert per_mu["scope"]["team_id"] == ""
        assert [e["id"] for e in per_mu["entries"]] == [seeded["entry"]["id"]], per_mu["entries"]

        # —— 群消息没有自动写进个人记忆或本能 ——
        mem = H._api(port, "GET", "/api/agents/research/memories?limit=200")
        assert [e["id"] for e in mem["entries"]] == [seeded["entry"]["id"]], mem["entries"]
        # 个人池里只允许出现个人 turn 的样本：团队 turn 的采集目标是团队候选文件。
        pool_files = sorted((tmp_path / "agents" / "research").rglob("*.jsonl")) if (tmp_path / "agents" / "research").exists() else []
        pool_samples = [json.loads(x) for f in pool_files for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
        assert len(pool_samples) == mem["pool_entries"], (pool_files, mem["pool_entries"], len(pool_samples))
        for sample in pool_samples:
            content = str(sample.get("content") or "")
            assert "QAASK-T1" not in content and "QAASK-T2" not in content, sample
        assert any("QAASK-PER" in str(x.get("content") or "") for x in pool_samples), "个人 turn 的样本应进个人池（对照）"
        # 对照：团队 turn 的样本落在本群的团队候选文件里（scope=team）。
        cand = tmp_path / "teams" / groups["t1"]["id"] / "members" / groups["t1"]["member"]["instance_id"] / "memory-candidates.jsonl"
        cand_rows = [json.loads(x) for x in cand.read_text(encoding="utf-8").splitlines() if x.strip()] if cand.exists() else []
        assert cand_rows and all(r.get("scope") == "team" for r in cand_rows), cand_rows
        inst = H._api(port, "GET", "/api/agents/research/instincts")
        assert [i["id"] for i in inst] == ["qa-instinct"] and inst[0]["status"] == "active"
        for path in (tmp_path / "agents" / "research" / "instincts").rglob("observations.jsonl"):
            assert "QAASK" not in path.read_text(encoding="utf-8"), path
        H.save_evidence("P08-03", "privacy.json", {
            "build": H.build_fingerprint(port),
            "ledger": {k: len(v) for k, v in (("t1", t1_rows), ("t2", t2_rows), ("per", per_rows))},
            "t1_has": {"G1": True, "M": M in t1_text, "I": I in t1_text},
            "t2_has": {"G1": G1 in t2_text, "M": M in t2_text, "I": I in t2_text},
            "per_has": {"G1": G1 in per_text, "M": M in per_text, "I": True},
            "per_manifest_entry_ids": [e["id"] for e in per_mu["entries"]],
        })
    finally:
        sidecar.stop()


# --------------------------------------------------------------------------- #
# P08-03 两群隐私边界（显示）
# --------------------------------------------------------------------------- #

_MATRIX = [
    # (视口, 语言, 主题, zoom, 团队名, 话题名)
    ("desktop", "en", "light", 1.0, "研发群", TOPIC),
    ("narrow", "zh-CN", "dark", 1.0, "研发群", TOPIC),
    ("desktop", "zh-CN", "dark", 2.0, "研发群", TOPIC),
    ("narrow", "en", "light", 1.0, "研发群", TOPIC),
    ("narrow", "en", "light", 1.5, "研发群", TOPIC),
    ("narrow", "zh-CN", "dark", 2.0, "研发群", TOPIC),
]
# 2026-12-19 布局修复后新增 390 @150%（260 CSS px）与 390 @200%（195 CSS px）：
# 团队左栏在 <640px 改为抽屉，话题公共流不再被挤出（几何 / 命中 / 键盘实测见
# test_packaged_ui_a13_space_layout.py）。

_FLASH_SAMPLER_START = """
([sentinel, nextTeam, privateMarks]) => {
  window.__qaSampler = { frames: 0, leakedFrames: 0, privateHits: {}, headerSeen: false, done: false };
  const out = window.__qaSampler;
  const header = () => {
    const el = document.querySelector('[data-testid="team-name"]') || document.querySelector('div.h-12 span.font-semibold');
    return el ? el.textContent : '';
  };
  const t0 = performance.now();
  const tick = () => {
    const body = document.body ? document.body.innerText : '';
    out.frames += 1;
    const h = header();
    if (h.includes(nextTeam)) { out.headerSeen = true; }
    if (h.includes(nextTeam) && body.includes(sentinel)) { out.leakedFrames += 1; }
    for (const m of privateMarks) { if (body.includes(m)) { out.privateHits[m] = (out.privateHits[m] || 0) + 1; } }
    if (performance.now() - t0 < 4000) { requestAnimationFrame(tick); } else { out.done = true; }
  };
  requestAnimationFrame(tick);
  return true;
}
"""


def _sampler_result(page, timeout_ms: int = 10_000) -> dict:
    page.wait_for_function("() => window.__qaSampler && window.__qaSampler.done", timeout=timeout_ms)
    return page.evaluate("() => { const r = window.__qaSampler; window.__qaSampler = null; return r; }")


@pytest.mark.parametrize("vp,locale,theme,zoom,t1_name,topic_title", _MATRIX)
def test_p08_03_display_switch_teams_no_leak(tmp_path, vp, locale, theme, zoom, t1_name, topic_title):
    """两群同角色同话题：团队名/话题名清晰；切群 4s 逐帧采样——顶栏已是群二时
    正文不得出现群一的正文，私有 M 与本能 I 任何一帧都不在页面上；无横向溢出。"""
    H._require_runtime()
    t2_name = "行业群"
    sidecar, log = H.spawn(tmp_path, lang=locale, routed={"DISPLAY": "ok"})
    port = sidecar.port
    try:
        _seed_research(port)
        groups = _two_teams(port)
        assert H._api(port, "PUT", f"/api/teams/{groups['t1']['id']}/team-md", {"text": G1})["ok"]
        width, height = H.VIEWPORTS[vp]
        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=width, height=height, locale=locale, theme=theme, zoom=zoom)
            try:
                # 群一话题里经 UI 点名发送（正文带群一哨兵）。
                H.open_team(page, port, t1_name)
                H.select_topic(page, topic_title)
                H.send_in_topic(page, groups["t1"]["member"], "DISPLAY-T1 please answer",
                                session_id=groups["t1"]["topic"]["main_session_id"])
                page.get_by_text("DISPLAY-T1").first.wait_for(state="visible", timeout=15_000)
                H.wait_delivery_settled(port, groups["t1"]["id"], groups["t1"]["topic"]["topic_id"])
                assert H.team_header_name(page) == t1_name
                tab = H.topic_tab(page, topic_title)
                assert tab.get_attribute("aria-selected") == "true"
                H.in_viewport(tab, f"{vp}@{zoom} topic tab")
                H.no_horizontal_overflow(page, f"{vp}@{zoom} team one")
                out = H.evidence_dir("P08-03")
                shot1 = out / f"team-one-{vp}-{locale}-{theme}-zoom{zoom}.png"
                page.screenshot(path=str(shot1))

                # 切群：采样期间不得出现群一正文；私有标记全程不在页面。
                page.evaluate(_FLASH_SAMPLER_START, ["DISPLAY-T1", t2_name, [M, I]])
                H.switch_team(page, t2_name)
                result = _sampler_result(page)
                assert result["headerSeen"], result
                assert result["leakedFrames"] == 0, f"切群过程中闪现上一群正文: {result}"
                assert result["privateHits"] == {}, f"页面上出现私有记忆/本能: {result}"
                assert result["frames"] >= 10, f"采样帧数过少（{result}），结论不可靠"

                # 群二：团队名已是群二；同名话题可选中且里面没有群一的正文。
                H.select_topic(page, topic_title)
                body = page.inner_text("body")
                assert H.team_header_name(page) == t2_name
                assert "DISPLAY-T1" not in body
                for mark in (M, I, G1):
                    assert mark not in body, f"群二页面出现 {mark}"
                H.no_horizontal_overflow(page, f"{vp}@{zoom} team two")
                page.screenshot(path=str(out / f"team-two-{vp}-{locale}-{theme}-zoom{zoom}.png"))
                H.save_evidence("P08-03", f"display-{vp}-{locale}-{theme}-zoom{zoom}.json", {
                    "build": H.build_fingerprint(port), "css_viewport": page.evaluate(
                        "[window.innerWidth, window.innerHeight]"),
                    "sampler": result, "screenshot": shot1.name,
                })
            finally:
                browser.close()
    finally:
        sidecar.stop()


# --------------------------------------------------------------------------- #
# P06-02 全局分享：个人撤销（取消分享）
# --------------------------------------------------------------------------- #

def test_p06_02_share_cancel_then_confirm_delete_original(tmp_path):
    """取消分享 → 零请求、全局无 M、另一角色的下一 turn 注入清单无 M；
    确认分享 → 全局只有一份副本；删除原件 → 副本仍在、私有清单减一；公共知识库无新增。"""
    H._require_runtime()
    sidecar, log = H.spawn(tmp_path, routed={"QAASK-R1": "ok r1", "QAASK-R2": "ok r2", "QAASK-R3": "ok r3"})
    port = sidecar.port
    try:
        entry = H._api(port, "POST", "/api/agents/dev/memories", {"text": M})["entry"]
        kb_before = H._api(port, "GET", "/api/kb/list")
        memory_md = tmp_path / "MEMORY.md"
        base_before = memory_md.read_text(encoding="utf-8")

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=1280, height=800, locale="en", theme="light")
            try:
                ws = tmp_path / "ws"
                ws.mkdir()
                researcher = H.create_session(port, agent_id="research", workspace=str(ws), title="r")

                # 取消分享：确认框文案说明目标范围；点取消 → 零 share 请求，全局不变。
                page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=dev", wait_until="load")
                panel = page.get_by_test_id("agent-memory-panel")
                expect(panel).to_be_visible(timeout=10_000)
                row = panel.locator(f'[data-testid="mem-entry"][data-entry-id="{entry["id"]}"]')
                share = row.get_by_role("button", name="Share to global")
                share_requests = []
                page.on("request", lambda r: share_requests.append(r) if r.url.endswith("/share") else None)
                dialogs = []
                answer = {"accept": False}

                def _on_dialog(d):
                    dialogs.append(d.message)
                    d.accept() if answer["accept"] else d.dismiss()

                page.on("dialog", _on_dialog)
                share.click()
                page.wait_for_timeout(500)
                assert len(dialogs) == 1 and "global MEMORY.md" in dialogs[0] and "Other agents can read" in dialogs[0], dialogs
                assert share_requests == [], "取消分享不得发出任何 share 请求"
                assert M not in memory_md.read_text(encoding="utf-8")
                events = H.chat_turn(page, port, researcher, "请回答 QAASK-R1")
                assert "message.end" in events, events
                mu1 = H.memory_usage(port, researcher)
                assert mu1["entries"] == [] and M not in json.dumps(mu1, ensure_ascii=False)
                assert mu1["scope"]["read_global"] is True  # 研究员允许读全局（前置）

                # 确认分享 → 恰好一次 POST /share（带 confirm）→ 全局一份副本。
                answer["accept"] = True
                with page.expect_request(lambda r: r.url.endswith(f"/memories/{entry['id']}/share")) as req:
                    share.click()
                assert req.value.post_data_json == {"confirm": True}
                page.wait_for_timeout(800)
                shared = memory_md.read_text(encoding="utf-8")
                assert shared.startswith(base_before.rstrip()) and shared.count(M) == 1, shared
                assert H._api(port, "GET", "/api/agents/dev/memories")["total"] == 1  # 原件仍在

                # 删除原件（确认）→ 私有清单 -1，全局副本不受影响。
                row.get_by_role("button", name="Delete").click()
                expect(panel.get_by_test_id("mem-entry")).to_have_count(0)
                assert H._api(port, "GET", "/api/agents/dev/memories")["total"] == 0
                assert memory_md.read_text(encoding="utf-8").count(M) == 1, "删除原件不得误删全局副本"

                # 另开个人会话：研究员仍读得到全局副本（chars 计入），私有清单仍为空。
                events = H.chat_turn(page, port, researcher, "请回答 QAASK-R2")
                assert "message.end" in events, events
                mu2 = H.memory_usage(port, researcher)
                assert mu2["entries"] == []
                assert mu2["chars"] > mu1["chars"], (mu1["chars"], mu2["chars"])
                assert "read_global_off" not in json.dumps(mu2["skipped"])

                # 显示验收：窄屏 390 下条目操作区（分享/删除）可达；1280/390 无溢出。
                for w, h, label in ((1280, 800, "1280"), (390, 844, "390")):
                    page.set_viewport_size({"width": w, "height": h})
                    page.reload(wait_until="load")
                    expect(panel.get_by_test_id("mem-new")).to_be_visible(timeout=10_000)
                    H.in_viewport(panel.get_by_test_id("mem-new"), f"{label} mem-new")
                    H.no_horizontal_overflow(page, f"{label} memory panel")
                    out = H.evidence_dir("P06-02")
                    page.screenshot(path=str(out / f"after-delete-{label}-en-light.png"))
            finally:
                browser.close()

        H.wait_requests(log, "QAASK-R1")
        H.wait_requests(log, "QAASK-R2")
        assert H._api(port, "GET", "/api/kb/list") == kb_before, "分享/删除不得向公共知识库新增文档"
        H.save_evidence("P06-02", "share-cancel-confirm-delete.json", {
            "build": H.build_fingerprint(port), "cancel_dialog": dialogs[0], "share_requests_after_cancel": 0,
            "global_copies_after_share": 1, "global_copies_after_delete": 1,
            "researcher_chars_before": mu1["chars"], "researcher_chars_after": mu2["chars"],
        })
    finally:
        sidecar.stop()


# --------------------------------------------------------------------------- #
# P08 团队撤销：私有条目授权撤销后下一个 turn 不再注入
# --------------------------------------------------------------------------- #

def test_p08_team_grant_then_revoke_private_memory(tmp_path):
    """授权前群会话读不到 M → UI 勾选授权 + 总开关 → 同一群下一 turn 注入 M；
    UI「撤销」→ granted == [] → 再一个 turn 注入清单为空；另一群全程没有。"""
    H._require_runtime()
    sidecar, log = H.spawn(tmp_path, lang="zh-CN",
                           routed={"QAASK-G0": "ok g0", "QAASK-G1": "ok g1", "QAASK-G2": "ok g2"})
    port = sidecar.port
    try:
        _seed_research(port)
        groups = _two_teams(port)
        g1, g2 = groups["t1"], groups["t2"]
        iid = g1["member"]["instance_id"]
        entry_id = H._api(port, "GET", "/api/agents/research/memories")["entries"][0]["id"]

        # 授权前：群一的 turn 读不到 M。
        _deliver_and_wait(port, g1, "QAASK-G0")
        pre = [H.memory_usage(port, s) for s in _member_session_ids(port, g1)]
        assert pre and all(mu["entries"] == [] for mu in pre), pre
        assert any(mu["scope"]["read_private"] is False for mu in pre)

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=1280, height=800, locale="zh-CN", theme="light")
            try:
                H.open_team(page, port, g1["name"])
                page.get_by_test_id("team-memory-review-open").click()
                modal = page.get_by_test_id("team-memory-modal")
                expect(modal).to_be_visible()
                modal.get_by_test_id("tmm-tab-grants").click()
                grant = modal.locator(f'[data-testid="tmm-grant"][data-scope="member:{iid}"]')
                expect(grant.get_by_test_id("tmm-switch-state")).to_contain_text("读不到任何私有条目")
                grant.locator(f'[data-entry-id="{entry_id}"]').get_by_test_id("tmm-entry-check").check()
                grant.get_by_test_id("tmm-team-private").check()
                grant.get_by_test_id("tmm-grant-save").click()
                expect(modal.get_by_test_id("tmm-notice")).to_contain_text("授权已保存")
                expect(grant.get_by_test_id("tmm-switch-state")).to_contain_text("仅下面勾选的条目")
                url = f"/api/teams/{g1['id']}/private-memory"
                views = {v["scope"]: v for v in H._api(port, "GET", url)["grants"]}
                assert views[f"member:{iid}"]["entries"] == [entry_id]

                # 授权后：同一群成员的下一个 turn 注入清单里有 M（且只此一条）。
                _deliver_and_wait(port, g1, "QAASK-G1")
                granted = [H.memory_usage(port, s) for s in _member_session_ids(port, g1)]
                # 该成员在本群登记过的每条会话都只读得到被授权的那一条。
                assert granted and all([e["id"] for e in mu["entries"]] == [entry_id] for mu in granted), \
                    [(mu["scope"]["session_id"], [e["id"] for e in mu["entries"]]) for mu in granted]
                assert all(mu["scope"]["read_private"] is True for mu in granted)

                # 撤销（UI）：granted == []，总开关保持不动（撤销只清本群授权）。
                grant.get_by_test_id("tmm-grant-revoke").click()
                expect(modal.get_by_test_id("tmm-notice")).to_contain_text("授权已撤销")
                views = {v["scope"]: v for v in H._api(port, "GET", url)["grants"]}
                assert views[f"member:{iid}"]["entries"] == []
                assert H._api(port, "GET", "/api/agents/research")["memory_policy"]["team_private"] is True

                # 撤销后：再一个 turn，注入清单为空（同一会话、同一群）。
                _deliver_and_wait(port, g1, "QAASK-G2")
                # 撤销后任何一条会话都读不到 M（含刚刚读得到的那条）。
                after = [H.memory_usage(port, s) for s in _member_session_ids(port, g1)]
                assert after and all(mu["entries"] == [] for mu in after), \
                    [(mu["scope"]["session_id"], [e["id"] for e in mu["entries"]]) for mu in after]
                assert all(mu["scope"]["read_private"] is False for mu in after)
                assert all(M not in json.dumps(mu, ensure_ascii=False) for mu in after)
                H.wait_requests(log, "QAASK-G2")
                page.screenshot(path=str(H.evidence_dir("P08-grant") / "after-revoke-1280-zh-light.png"))
            finally:
                browser.close()

        # 另一群全程没有授权、也没有注入。
        assert {v["scope"]: v["entries"] for v in H._api(port, "GET", f"/api/teams/{g2['id']}/private-memory")["grants"]}[
            f"member:{g2['member']['instance_id']}"] == []
        H.save_evidence("P08-grant", "grant-then-revoke.json", {
            "build": H.build_fingerprint(port), "entry": entry_id,
            "before": [[e["id"] for e in mu["entries"]] for mu in pre],
            "granted": [[e["id"] for e in mu["entries"]] for mu in granted],
            "revoked": [[e["id"] for e in mu["entries"]] for mu in after],
        })
    finally:
        sidecar.stop()
