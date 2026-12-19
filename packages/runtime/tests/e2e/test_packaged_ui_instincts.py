"""Packaged-UI e2e: 本能 P0 可见化（2026-11-15）。

为什么 vitest 层不够（CLAUDE.md：前端交互改动必须配 packaged UI 用例）：
本次修的是「管理页空转」——observer 默认禁用 + 观察 feed 渲染不出纠偏内容
+ 无分析状态展示，三个缺口都在渲染/接线层，纯函数测试抓不到。本文件在真
浏览器 + 真 packaged sidecar 上证明四条链路级性质：

1. 观察 feed 真的显示 user_correction 的正文（旧实现只渲染 tool/args_repr，
   纠偏行一片空白——用户报「看不到总结了什么」的直接根因）；
2. 分析器状态行可见（位点/待分析/判定模型/门槛），不再 invisible；
3. 「立即分析」走通 force 全链路：fake LLM 判定 → pending 规则落盘 →
   页面出卡片 → 一键采纳转 active（纠偏门槛 3 条即触发，不再共用 20）；
4. 设置 → 智能体 → 本能 tab 存在且保存真的写穿 settings.json
   （此前 instincts 段没有任何 UI 入口）。

P12（agent-product-review §8.1，2026-12-19）追加：本能不能按智能体隔离——
5. `/instincts` 缺身份先选人（不展示全库、不猜默认人）；选人只改 URL；
6. 同一份观察只沉淀到所属智能体：dev 页有规则、research 页为空；切换管理对象
   全程零会话 PATCH/POST（切换 = 换 URL，不改任何会话绑定）。

噪声守卫顺带验证：子代理 brief 观察不喂 LLM（脚本只给 3 条判定回复，
第 4 条噪声若被喂进去会拿到空回复/错位，created/reinforced 计数即穿帮）。

Skips gracefully when the binary isn't built, playwright isn't installed, or
the port is taken.
"""

import os
import socket
import time
from pathlib import Path

import _sidecar as sc
import pytest

from ginno_runtime import jsonx as json

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime" if _RUNTIME_DIST.is_dir() else _RUNTIME_DIST
PORT = 8890  # 兄弟 packaged-UI 文件占 8891-8899

CORRECTION_TEXT = "后续不要帮我决定了 你只是做一下总结"
NOISE_TEXT = "<ginno_subagent_result session=\"x\">不要改范围外文件</ginno_subagent_result>"
RULE_TRIGGER = "when asked to decide"
RULE_BEHAVIOR = "only summarize and route, never decide for the user"


def _port_open(port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.3)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _wait_health(port: int, timeout: float = 40) -> None:
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"sidecar on :{port} did not become healthy")


def _settings() -> dict:
    return {
        "default_provider": "custom",
        "bypass_permissions": True,
        "language": "en",
        "providers": {
            "anthropic": {"enabled": False, "protocol": "anthropic", "api_key": "", "default_model": "x", "base_url": "", "max_tokens": 1, "temperature": 0.7, "timeout_s": 5},
            "openai": {"enabled": False, "protocol": "openai", "api_key": "", "default_model": "x", "base_url": "", "org_id": "", "max_tokens": 1},
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "t", "api_key": "k", "base_url": "http://127.0.0.1:1", "model": "m", "max_tokens": 100, "temperature": 0.7, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
    }


def _seed_observations(home: Path) -> None:
    """3 条真实纠偏 + 1 条子代理噪声（存量噪声分析侧同口径过滤）。"""
    # P12：观察流属于 agents/<id>/instincts/（按智能体分区）
    inst_dir = home / "agents" / "dev" / "instincts"
    inst_dir.mkdir(parents=True, exist_ok=True)
    events = []
    for i in range(3):
        events.append({
            "type": "user_correction", "reason": "correction-word",
            "before": "", "after": CORRECTION_TEXT,
            "agent_id": "dev", "session": f"s{i}", "project": "", "turn": "",
            "ts": f"2026-11-15T0{i}:00:00+08:00",
        })
    events.append({
        "type": "user_correction", "reason": "correction-word",
        "before": "", "after": NOISE_TEXT,
        "agent_id": "dev", "session": "s-noise", "project": "", "turn": "",
        "ts": "2026-11-15T04:00:00+08:00",
    })
    (inst_dir / "observations.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )


def _judge_scripts(path: Path) -> None:
    """observer 判定回复 ×3（每条真实纠偏一次；噪声不应消耗脚本）。"""
    reply = json.dumps({
        "is_rule": True, "trigger": RULE_TRIGGER, "behavior": RULE_BEHAVIOR,
        "domain": "user-preference", "scope": "global",
    })
    path.write_text(json.dumps([{"content": reply} for _ in range(3)]))


def test_packaged_ui_instincts_visibility_and_analyze(tmp_path):
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        pytest.skip("playwright not installed")
    if _port_open(PORT):
        pytest.skip(f"port {PORT} already in use")

    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(_settings()))
    _seed_observations(home)
    scripts = tmp_path / "scripts.json"
    _judge_scripts(scripts)

    env = dict(
        os.environ,
        GINNO_HOME=str(home),
        GINNO_FAKE_LLM="1",
        GINNO_FAKE_LLM_SCRIPTS=str(scripts),
        GINNO_RUNTIME_PORT=str(PORT),
    )
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(PORT)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            session_writes: list[str] = []
            page.on(
                "request",
                lambda r: session_writes.append(f"{r.method} {r.url}")
                if r.method in ("PATCH", "POST", "PUT", "DELETE")
                and "/api/sessions" in r.url else None,
            )
            page.goto(f"http://127.0.0.1:{PORT}/instincts", wait_until="load")
            page.wait_for_timeout(1500)

            # 5) 缺身份：先选人——不展示全库，也没有预选的默认人
            picker = page.get_by_test_id("instincts-agent-picker")
            assert picker.is_visible(), "/instincts without agent_id must ask for an owner"
            dev_btn = page.get_by_test_id("instincts-pick-dev")
            assert dev_btn.is_visible()
            assert "1 created" not in page.inner_text("body")
            dev_btn.click()
            page.wait_for_url("**/instincts?agent_id=dev", timeout=5000)
            page.wait_for_timeout(1200)

            # 1) 观察 feed 显示纠偏正文（旧实现这里一片空白）
            feed = page.locator("section").filter(has_text="Observations").last
            assert feed.count() >= 1, "observation feed section should exist"
            assert CORRECTION_TEXT in feed.inner_text(), (
                "user_correction content must be visible in the feed"
            )

            # 2) 分析器状态行：位点 0/4 · 待分析 4 · 跟随主模型
            status = page.locator("section").filter(has_text="Analyzer status").last
            assert status.count() >= 1, "analyzer status row should exist"
            stext = status.inner_text()
            assert "0/4" in stext and "4 pending" in stext, f"offset wrong: {stext}"
            assert "follows main model" in stext, f"model resolution wrong: {stext}"

            # 3) 立即分析：force 全链路 → 1 新建 + 2 强化（噪声不喂 LLM）
            page.get_by_role("button", name="Analyze now").click()
            page.wait_for_timeout(2500)
            body = page.inner_text("body")
            assert "1 created" in body and "2 reinforced" in body, (
                f"analyze result message missing/wrong: {body[:800]}"
            )
            # pending 规则卡片出现，可一键采纳
            card = page.locator("div.rounded-lg").filter(has_text=RULE_TRIGGER).last
            assert card.count() >= 1, "new pending rule card should render"
            assert "Pending" in card.inner_text()
            card.get_by_role("button", name="Adopt").click()
            page.wait_for_timeout(800)
            card = page.locator("div.rounded-lg").filter(has_text=RULE_TRIGGER).last
            assert "Active" in card.inner_text(), "adopt should flip pending → active"
            # 位点前进到 4/4
            status = page.locator("section").filter(has_text="Analyzer status").last
            assert "4/4" in status.inner_text() and "0 pending" in status.inner_text()

            # 6) 隔离：同一份观察只沉淀到 dev；research 的库为空。
            research_cards = page.request.get(
                f"http://127.0.0.1:{PORT}/api/agents/research/instincts"
            ).json()
            assert research_cards == [], f"research must not see dev's rules: {research_cards}"
            dev_cards = page.request.get(
                f"http://127.0.0.1:{PORT}/api/agents/dev/instincts"
            ).json()
            assert len(dev_cards) == 1 and dev_cards[0]["agent_id"] == "dev"
            # 旧无作用域入口不再返回全库
            legacy = page.request.get(f"http://127.0.0.1:{PORT}/api/instincts")
            assert legacy.status == 400, "legacy unscoped list must be rejected"
            # 切换管理对象：只换 URL，全程零会话写入
            page.get_by_test_id("instincts-switch-agent").click()
            page.get_by_test_id("instincts-pick-research").click()
            page.wait_for_url("**/instincts?agent_id=research", timeout=5000)
            page.wait_for_timeout(1000)
            body = page.inner_text("body")
            assert "Managing: research" in body, "owner label must follow the picked agent"
            assert RULE_TRIGGER not in body, "research page must not render dev's rule"
            assert session_writes == [], f"switching owner must not write sessions: {session_writes}"

            # 4) 设置 tab：存在、可改、保存写穿 settings.json
            page.goto(
                f"http://127.0.0.1:{PORT}/settings/agents/instincts",
                wait_until="load",
            )
            page.wait_for_timeout(1200)
            assert page.get_by_text("Enable instincts").count() >= 1, (
                "settings → agents → instincts tab should render"
            )
            enabled = page.locator("label").filter(has_text="Enable instincts").locator("input")
            assert enabled.is_checked()
            enabled.click()  # 关掉
            page.get_by_role("button", name="Save").click()
            page.wait_for_timeout(800)
            import urllib.request

            with urllib.request.urlopen(
                f"http://127.0.0.1:{PORT}/api/settings", timeout=5
            ) as r:
                saved = json.loads(r.read().decode())
            assert saved.get("instincts", {}).get("enabled") is False, (
                "save must write through to settings.json instincts block"
            )
            # 其它设置块未被误清空（整文件替换守卫）
            assert saved.get("default_provider") == "custom"
            browser.close()
    finally:
        sc.stop_sidecar(proc)

def test_instinct_prune_delete_and_retry_failed_analysis(tmp_path, monkeypatch):
    import test_packaged_ui_tasks_overview as harness
    from playwright.sync_api import expect, sync_playwright

    harness._require_runtime()
    _seed_observations(tmp_path)
    (tmp_path / "agents" / "dev" / "instincts" / "observer-state.json").write_text(json.dumps({
        "offset": 0, "last_error": "'list' object has no attribute 'find'",
    }), encoding="utf-8")
    scripts = tmp_path / "judge.json"
    scripts.write_text('[{"content":"not a rule response"}]', encoding="utf-8")
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts))
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        trigger = "Fixture rule for deletion"
        harness._api(port, "POST", "/api/agents/dev/instincts", {
            "id": "delete-fixture", "trigger": trigger, "behavior": "Use the fixture",
            "scope": "global", "status": "active",
        })
        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            page.goto(f"http://127.0.0.1:{port}/instincts?agent_id=dev")
            card = page.get_by_text(trigger, exact=False)
            expect(card).to_be_visible()
            page.get_by_role("button", name="Disable", exact=True).click()
            # 停用后规则留在列表里并带「Disabled」状态（P12-03：停用可辨且恢复按钮可用），
            # 不再从默认视图消失；恢复按钮就在同一张卡上。
            expect(card).to_be_visible()
            expect(page.get_by_test_id("instincts-rule-restore")).to_be_visible()
            assert harness._api(port, "GET", "/api/agents/dev/instincts")[0]["status"] == "pruned"
            state = page.get_by_role("combobox", name="Rule status")
            state.select_option("pruned")
            expect(card).to_be_visible()
            page.get_by_role("button", name="Delete permanently").click()
            dialog = page.get_by_role("dialog")
            expect(dialog.get_by_text(trigger, exact=False)).to_be_visible()
            dialog.get_by_role("button", name="Cancel").click()
            expect(card).to_be_visible()
            page.get_by_role("button", name="Delete permanently").click()
            dialog.get_by_role("button", name="Delete permanently").click()
            expect(card).to_have_count(0)
            assert harness._api(port, "GET", "/api/agents/dev/instincts?status=pruned") == []

            expect(page.get_by_text("The previous model reply had an invalid format.", exact=False)).to_be_visible()
            analyze = page.get_by_role("button", name="Analyze now")
            analyze.click()
            expect(page.get_by_text("Analysis failed. The judge model did not return a valid rule response.")).to_be_visible()
            failed = harness._api(port, "GET", "/api/agents/dev/instincts/observer-state")
            assert failed["offset"] == 0 and failed["fresh"] == 4
            _judge_scripts(scripts)
            analyze.click()
            expect(page.get_by_text("1 created", exact=False)).to_be_visible()
            expect(page.get_by_text("Last error", exact=False)).to_have_count(0)
            assert harness._api(port, "GET", "/api/agents/dev/instincts/observer-state")["offset"] == 4
            browser.close()
    finally:
        harness._stop(proc, log)


# ── P12-07 旧库待认领 / P12-06 技能草稿 / 切换竞速（2026-12-19）────────────

LEGACY_TRIGGER = "LEGACY RULE when cleaning the build dir"
LEGACY_BEHAVIOR = "LEGACY RULE list files first, never rm -rf"
DEV_ONLY_TRIGGER = "DEV ONLY TRIGGER summarize before deciding"


def _seed_legacy_store(home: Path) -> None:
    """升级前的全局库形态：规则在 instincts/global/<status>/，没有所有者。"""
    d = home / "instincts" / "global" / "active"
    d.mkdir(parents=True, exist_ok=True)
    (d / "old.yaml").write_text(
        f"id: old\ntrigger: {LEGACY_TRIGGER}\nbehavior: {LEGACY_BEHAVIOR}\n"
        "confidence: 0.9\nstatus: active\nscope: global\nsource: manual\n",
        encoding="utf-8",
    )
    (home / "instincts" / "observations.jsonl").write_text(
        '{"type":"user_correction","after":"do not do that","session":"s-old"}\n', encoding="utf-8",
    )


def _seed_evolved_draft(home: Path, agent: str = "dev", name: str = "instincts-workflow-p1") -> None:
    """一份已 evolve 出来的技能草稿（未审核）。"""
    d = home / "agents" / agent / "instincts" / "drafts" / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        "description: draft from three high-confidence rules\n"
        "trigger: user-invocable\n"
        "---\n\n# draft\n\nDRAFT BODY: list files before deleting.\n",
        encoding="utf-8",
    )


def test_packaged_ui_instincts_legacy_claim_draft_review_and_switch_race(tmp_path, monkeypatch):
    """P12-07 / P12-06 / 切换竞速，真浏览器 + 真 sidecar：

    1. 启动只盘点停用、不搬旧库；页面「旧库待认领」区可见且与生效区分开；
    2. 认领 → 只进目标人 pending（零注入）→ 审核采纳后才生效；别人认领 409；
    3. 技能草稿审核前不可用，通过后仅本人专属；
    4. 切换管理对象时迟到的列表回包不串人（dev 的规则不会出现在 research 页）。
    """
    import test_packaged_ui_tasks_overview as harness
    from playwright.sync_api import expect, sync_playwright

    harness._require_runtime()
    home = tmp_path
    (home / "settings.json").write_text(json.dumps(_settings()))
    _seed_legacy_store(home)
    legacy_file = home / "instincts" / "global" / "active" / "old.yaml"
    _seed_evolved_draft(home)
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        harness._api(port, "POST", "/api/agents/dev/instincts", {
            "id": "dev-only", "trigger": DEV_ONLY_TRIGGER, "behavior": "Only dev does this",
            "scope": "global", "status": "active",
        })
        # 1) 启动维护：只写台账，旧库文件原位不动，盘点计数不丢
        assert legacy_file.exists(), "startup must not move the legacy store"
        led = json.loads((home / "instincts" / "legacy-quarantine" / "ledger.json").read_text())
        assert led["state"] == "disabled"
        state = harness._api(port, "GET", "/api/agents/dev/instincts/observer-state")
        assert state["legacy"]["rules"] == 1 and state["legacy"]["pending"] == 1, state["legacy"]

        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            page.goto(f"http://127.0.0.1:{port}/instincts?agent_id=dev")
            section = page.get_by_test_id("instincts-legacy")
            expect(section).to_be_visible()
            expect(section.get_by_test_id("instincts-legacy-note")).to_contain_text("not injected")
            row = page.get_by_test_id("instincts-legacy-row")
            expect(row).to_have_count(1)
            assert row.get_attribute("data-trust") == "unknown"
            # 待认领区与生效区分开：旧规则不在规则卡片里（零注入）
            expect(page.get_by_text(LEGACY_TRIGGER, exact=False)).to_have_count(1)
            assert [r["id"] for r in harness._api(port, "GET", "/api/agents/dev/instincts")] == ["dev-only"]

            # 2) 认领：勾选 → 目标默认当前对象 → 确认
            claim_btn = page.get_by_test_id("instincts-legacy-claim")
            assert claim_btn.is_disabled(), "nothing selected → claim disabled"
            row.get_by_role("checkbox").check()
            expect(page.get_by_test_id("instincts-legacy-target")).to_have_value("dev")
            claim_btn.click()
            dialog = page.get_by_role("dialog")
            expect(dialog.get_by_text('Claim the 1 selected legacy rules for "dev"', exact=False)).to_be_visible()
            dialog.get_by_role("button", name="Claim", exact=True).click()
            expect(page.get_by_text("Claimed: 1 new", exact=False)).to_be_visible()
            # 待认领 0、已认领 1；规则出现在 dev 的 Pending（仍未注入）
            expect(page.get_by_test_id("instincts-legacy-pending").locator("[data-testid='instincts-legacy-row']")).to_have_count(0)
            expect(page.get_by_test_id("instincts-legacy-claimed")).to_contain_text("dev")
            dev_rules = harness._api(port, "GET", "/api/agents/dev/instincts")
            claimed = next(r for r in dev_rules if r["id"] == "old")
            assert claimed["status"] == "pending" and claimed["agent_id"] == "dev"
            assert claimed["evidence_refs"] == [] and claimed["scope"] == "global"
            # 别人再认领同一条 → 409；research 库不变
            import urllib.error
            import urllib.request

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/agents/research/instincts/legacy/claim",
                data=json.dumps({"refs": ["global/active/old.yaml"]}).encode(),
                method="POST", headers={"Content-Type": "application/json"},
            )
            try:
                urllib.request.urlopen(req, timeout=10)
                raise AssertionError("claiming an already-claimed rule must be 409")
            except urllib.error.HTTPError as e:
                payload = json.loads(e.read())
                detail = payload.get("detail", payload)
                assert e.code == 409 and detail["code"] == "LEGACY_ALREADY_CLAIMED", (e.code, payload)
            assert harness._api(port, "GET", "/api/agents/research/instincts") == []
            # 审核（采纳）后才生效
            card = page.locator("div.rounded-lg").filter(has_text=LEGACY_TRIGGER).last
            expect(card).to_contain_text("Pending")
            card.get_by_role("button", name="Adopt").click()
            expect(page.locator("div.rounded-lg").filter(has_text=LEGACY_TRIGGER).last).to_contain_text("Active")
            assert legacy_file.exists(), "claim never touches the legacy file"

            # 3) 技能草稿：审核前不可用 → 通过 → 仅本人专属
            drafts = page.get_by_test_id("instincts-skill-drafts")
            expect(drafts).to_be_visible()
            draft = page.get_by_test_id("instincts-skill-draft")
            assert draft.get_attribute("data-state") == "draft"
            expect(draft).to_contain_text("Draft")
            assert not (home / "agents" / "dev" / "skills" / "instincts-workflow-p1").exists()
            draft.get_by_test_id("instincts-skill-approve").click()
            dialog = page.get_by_role("dialog")
            expect(dialog.get_by_text("private skill", exact=False)).to_be_visible()
            dialog.get_by_role("button", name="Approve", exact=True).click()
            expect(page.get_by_text("Approved:", exact=False)).to_be_visible()
            installed = home / "agents" / "dev" / "skills" / "instincts-workflow-p1" / "SKILL.md"
            assert installed.exists(), "approved draft must install to agents/<id>/skills"
            assert not (home / "skills" / "instincts-workflow-p1").exists(), "global skill library untouched"
            assert not (home / "agents" / "research" / "skills").exists(), "other agent gets nothing"
            assert page.get_by_test_id("instincts-skill-draft").get_attribute("data-state") == "approved"

            # 4) 切换竞速：dev 的规则列表回包被扣住，期间切到 research 再放开 →
            #    research 页不得出现 dev 的规则
            import re
            import threading

            release = threading.Event()

            def _hold(route):
                release.wait(8)  # 扣住 dev 的规则列表回包，直到测试放行
                route.continue_()

            page.route(re.compile(r".*/api/agents/dev/instincts(\?.*)?$"), _hold)
            page.get_by_test_id("instincts-switch-agent").click()
            page.get_by_test_id("instincts-pick-research").click()
            page.wait_for_url("**/instincts?agent_id=research", timeout=5000)
            expect(page.get_by_test_id("instincts-owner")).to_contain_text("research")
            page.get_by_test_id("instincts-switch-agent").click()
            page.get_by_test_id("instincts-pick-dev").click()   # dev 的列表请求被扣住
            page.wait_for_url("**/instincts?agent_id=dev", timeout=5000)
            page.get_by_test_id("instincts-switch-agent").click()
            page.get_by_test_id("instincts-pick-research").click()
            page.wait_for_url("**/instincts?agent_id=research", timeout=5000)
            release.set()                                        # 放开 dev 的迟到回包
            page.wait_for_timeout(1500)
            expect(page.get_by_test_id("instincts-owner")).to_contain_text("research")
            body = page.inner_text("body")
            assert DEV_ONLY_TRIGGER not in body, f"late dev response leaked into research page: {body[:600]}"
            # research 页上没有任何规则卡片（旧库区是 section，不计入卡片选择器）
            expect(page.locator("div.rounded-lg").filter(has_text=LEGACY_TRIGGER)).to_have_count(0)
            expect(page.locator("div.rounded-lg").filter(has_text=DEV_ONLY_TRIGGER)).to_have_count(0)
            assert harness._api(port, "GET", "/api/agents/research/instincts") == []
            browser.close()
    finally:
        harness._stop(proc, log)
