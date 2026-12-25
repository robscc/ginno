"""真实打包全自动记忆。只在本机 HTTP 模型边界提供合成答案。"""

import json
import os
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_memory_p1_acceptance import (
    AGENT,
    P1,
    Env,
    RecordingGateway,
    fact,
    wait_until,
)

from ginno_runtime import paths
from ginno_runtime.memory.pool import read_pool

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(200)]
OLD = "部署窗口是周三"
NEW = "部署窗口是周四晚上"
FIRST = "以后请遵守这个决定，部署窗口是周三"


class Automatic(Env):
    def start(self):
        assert paths.home().resolve() == self.tmp.resolve()
        self.sidecar = harness._spawn_isolated(self.tmp, fake_llm=False)
        self.port = self.sidecar.port
        self.sidecar.wait_health()
        health = self.api("GET", "/api/health")
        self.health.append(health)
        assert health["runtime_stale"] is False
        if harness.RUNTIME_MODE == "source":
            assert not os.getenv("GINNO_EXPECT_BUILD"), "校验指定构建请使用 packaged 模式"
            return
        build = json.loads((harness.RUNTIME_BIN.parent / "_internal/build-info.json").read_text())
        assert health["build"]["fingerprint"] == build["fingerprint"]
        assert not build["fingerprint"].endswith("-dirty")
        if expected := os.getenv("GINNO_EXPECT_BUILD"):
            assert build["fingerprint"] == expected

    def shot(self, name):
        self.page.screenshot(path=str(self.out / f"{name}.png"))

    def open(self, sid):
        # 壳初始化之前 textarea 也会出现，首页发送会另建会话。等目标会话的历史加载完成。
        with self.page.expect_response(
            lambda r: f"/api/sessions/{sid}/history?turns=" in r.url
        ) as loaded:
            super().open(sid)
        assert loaded.value.ok
        self.page.wait_for_function(
            "sid => localStorage.getItem('ginno-last-session') === sid", arg=sid
        )

    def send(self, sid, text):
        self.open(sid)
        box = self.page.locator("textarea").first
        box.fill(text)
        box.press("Enter")

        def completed():
            msgs = self.history(sid)
            if (
                msgs
                and msgs[-1]["role"] == "assistant"
                and self.gw.reply in json.dumps(msgs[-1], ensure_ascii=False)
            ):
                return next(
                    (
                        m
                        for m in msgs
                        if m["role"] == "user" and text in json.dumps(m, ensure_ascii=False)
                    ),
                    None,
                )

        row = wait_until(completed, what=f"{sid} 聊天落盘")
        return row.get("turnId") or row["id"]

    def automatic(self, text=FIRST, value=OLD, corrects=None):
        sid = self.new_session()
        self.open(sid)
        tid = self.say(sid, text)
        self.gw.facts[tid] = [
            fact(
                "correction" if corrects else "decision", value, tid, text, 0.99, corrects=corrects
            )
        ]
        return tid

    def saved(self):
        return [c for c in self.changes() if c["action"] == "auto_saved"]

    def consumed(self, tid):
        wait_until(
            lambda: not any(s.get("user_message_id") == tid for s in read_pool(AGENT)),
            timeout=95,
            what=f"自动消费 {tid}",
        )
        assert sum(tid in self.gw.turn_ids(r) for r in self.gw.extractions()) == 1
        assert self.capture_http == 0


@pytest.fixture
def live(tmp_path, isolated_home, request, monkeypatch):
    assert (
        isolated_home.resolve()
        == paths.home().resolve()
        == Path(os.environ["GINNO_HOME"]).resolve()
        == tmp_path.resolve()
    )
    harness._require_runtime()
    if harness.RUNTIME_MODE != "source":
        assert harness.RUNTIME_MODE == "packaged" and harness.RUNTIME_BIN.is_file()
    monkeypatch.delenv("GINNO_FAKE_LLM", raising=False)
    lang = getattr(request, "param", "zh-CN")
    out = Path(os.environ.get("GINNO_AUTO_ARTIFACTS", tmp_path / "evidence")) / request.node.name
    out.mkdir(parents=True, exist_ok=True)
    gw = RecordingGateway()
    gw.start()
    request.addfinalizer(gw.stop)
    settings = harness._settings()
    settings["providers"]["custom"].update(base_url=gw.url, timeout_s=30)
    settings.update(language=lang, knowledge=dict(enabled=True, capture=True, auto_summarize=True))
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.set_default_timeout(15000)
        page.add_init_script(f"localStorage.setItem('ginno.language', '{lang}');")
        page.add_init_script("""window.autoEvents = [];
            window.addEventListener('ginno:memory-changed', e => {
                if (e.detail.action === 'auto_saved') window.autoEvents.push(e.detail);
            });""")
        manual = []
        page.on(
            "request",
            lambda r: (
                manual.append(r.url)
                if r.method == "POST" and r.url.endswith(("/memory/capture", "/memory/distill"))
                else None
            ),
        )
        env = Automatic(page, None, tmp_path, gw, lang, "light", page.viewport_size)
        env.out, env.health, env.sidecar = out, [], None
        try:
            env.start()
            for agent in (AGENT, "bob"):
                env.api(
                    "POST",
                    "/api/agents",
                    dict(
                        id=agent,
                        name=agent.title(),
                        description="验收",
                        system_prompt=f"You are {agent}.",
                        color="blue",
                        provider="custom",
                        model="m",
                    ),
                )
            yield env
            assert manual == []
        finally:
            try:
                if not page.is_closed():
                    env.shot("last")
                    page.close()
            finally:
                if env.sidecar:
                    env.sidecar.stop()
            (out / "health.json").write_text(json.dumps(env.health, indent=2))
            (out / "gateway.json").write_text(json.dumps(gw.requests, ensure_ascii=False, indent=2))
            browser.close()


@pytest.mark.parametrize("live", ["zh-CN", "en"], indirect=True)
def test_switch_notify_and_recall(live):
    a = live
    zh = a.lang == "zh-CN"
    a.set_policy("auto", "review")
    a.page.set_viewport_size({"width": 360, "height": 800})
    a.panel()
    card = a.page.get_by_test_id("mem-auto-card")
    switch = card.get_by_test_id("mem-auto-switch")
    expect(switch).to_have_attribute("aria-checked", "false")
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "true")
    expect(card.get_by_test_id("mem-auto-effective-mode")).to_have_text(
        "自动保存" if zh else "Auto-save"
    )
    assert a.api("GET", P1 + "/status")["status"]["policy"]["capture_mode"] == "auto-save"
    assert card.evaluate(
        "el => el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth"
    )
    a.shot("switch")
    tid = a.automatic()
    a.consumed(tid)
    (entry,) = a.entries().values()
    (change,) = a.saved()
    assert (
        entry["text"] == OLD
        and change["entry_id"] == entry["id"]
        and change["trigger"] == "automatic"
    )
    assert not a.proposals()
    expect(a.notice("已自动保存 1 条记忆" if zh else "Auto-saved 1 memories").first).to_be_visible(
        timeout=10000
    )
    (event,) = a.page.evaluate("window.autoEvents")
    assert event["run_id"] == change["run_id"] and event["agent_id"] == AGENT
    assert event["saved_count"] == 1 and OLD not in json.dumps(event, ensure_ascii=False)
    a.shot("notification")
    for agent in (AGENT, "bob"):
        prompt = f"{agent} 请确认部署窗口的具体时间"
        before = len(a.gw.chats())
        a.send(a.new_session(agent=agent), prompt)
        calls = [
            r["body"]["messages"]
            for r in a.gw.chats()[before:]
            if r["stream"] and r["body"]["messages"][-1]["content"] == prompt
        ]
        (messages,) = calls
        system = [m["content"] for m in messages if m["role"] == "system"]
        assert system and system[0].startswith(f"You are {agent}.")
        if agent == AGENT:
            assert OLD in json.dumps(system, ensure_ascii=False)
        else:
            assert OLD not in json.dumps(messages, ensure_ascii=False)
    a.panel()
    a.page.get_by_role("button", name="变更记录" if zh else "Changes", exact=True).click()
    row = a.page.locator(f'[data-change-id="{change["id"]}"]')
    row.get_by_test_id("mem-change-undo").click()
    a.page.get_by_role("dialog").get_by_role("button", name="撤销" if zh else "Undo").click()
    expect(row.get_by_test_id("mem-change-undone")).to_be_visible()
    assert not a.entries()
    assert [c["undo_of"] for c in a.changes() if c["action"] == "undo_auto_saved"] == [change["id"]]


def test_duplicate_correction_undo(live):
    a = live
    a.consumed(a.automatic())
    (original,) = a.entries().values()
    eid = original["id"]
    a.consumed(a.automatic())
    assert len(a.saved()) == 1 and list(a.entries()) == [eid] and not a.proposals()
    assert a.entries()[eid]["revision"] == original["revision"]
    a.consumed(a.automatic("部署窗口改到周四晚上", NEW, eid))
    assert f"{eid}: {OLD}" in a.gw.extractions()[-1]["body"]["messages"][-1]["content"]
    assert list(a.entries()) == [eid] and a.entries()[eid]["text"] == NEW
    assert a.entries()[eid]["revision"] == original["revision"] + 1
    assert len(a.saved()) == 2
    change = a.saved()[0]["id"]
    a.panel()
    a.page.get_by_role("button", name="变更记录", exact=True).click()
    row = a.page.locator(f'[data-change-id="{change}"]')
    row.get_by_test_id("mem-change-undo").click()
    a.page.get_by_role("dialog").get_by_role("button", name="撤销").click()
    expect(row.get_by_test_id("mem-change-undone")).to_be_visible()
    assert a.entries()[eid]["text"] == OLD
    assert [c["undo_of"] for c in a.changes() if c["action"] == "undo_auto_saved"] == [change]


def test_restart_recovers_only_proven_personal_turn(live):
    a = live
    for capture, target, mode in [
        ("off", "agent", "不采集"),
        ("review", "agent", "仅显式记住"),
        ("auto", "review", "先审后存"),
        ("auto-save", "review", "先审后存"),
    ]:
        a.set_policy(capture, target)
        a.panel()
        expect(a.page.get_by_test_id("mem-auto-effective-mode")).to_have_text(mode)
        a.shot(capture)
        a.send(a.new_session(), f"{capture} 以后部署窗口是周五")
    a.set_policy("auto-save", "agent")
    for mode in ("off", "hindsight"):
        sid = a.new_session(memory_mode=mode)
        a.send(sid, f"{mode} 以后部署窗口是周一")
        assert a.api("GET", f"/api/sessions/{sid}")["memory_mode"] == mode
    a.api("POST", "/api/teams", dict(name="验收团队", agent_id=AGENT, workspace=str(a.tmp / "ws")))
    index = a.tmp / "projects/default/sessions/_index.json"
    team = next(
        s["id"]
        for s in json.loads(index.read_text())
        if s.get("type") == "team" and s.get("agent_id") == AGENT
    )
    a.send(team, "团队决定以后部署窗口是周二")
    a.send(a.new_session(), "不要记住这条消息，以后部署窗口是周六")
    denied = read_pool(AGENT)
    assert sorted(s["capture_proof"]["policy"] for s in denied) == ["auto", "auto-save"]
    assert all(s["capture_proof"]["write_target"] == "review" for s in denied)
    assert not a.entries() and not a.gw.extractions()
    tid = a.automatic()
    a.page.goto("about:blank")
    a.sidecar.stop()
    assert not a.gw.extractions() and len(read_pool(AGENT)) == 3
    a.start()
    a.consumed(tid)
    assert [a.gw.turn_ids(r) for r in a.gw.extractions()] == [[tid]]
    assert read_pool(AGENT) == denied
    assert [e["text"] for e in a.entries().values()] == [OLD]
    assert len(a.saved()) == 1 and not a.proposals()
    a.panel()
    expect(a.page.get_by_test_id("mem-auto-effective-mode")).to_have_text("自动保存")
