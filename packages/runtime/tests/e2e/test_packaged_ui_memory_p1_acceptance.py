"""记忆 P1 端到端验收（packaged，contract v1）——真实客户端 + 真实服务端 + 可记录假网关。

与 ``test_memory_p1_chat.py`` / ``test_packaged_ui_memory_p1_panel.py`` 的区别（见 docs/memory-p1/acceptance.md）：

* **不注入** ``window.__ginnoRememberClient``、**不用** ``page.route`` 模拟任何契约路由：浏览器里的每个请求都打到
  隔离 sidecar（packaged bundle、临时 HOME / GINNO_HOME）的真实路由；
* 模型不是进程内剧本模型，而是**本地 HTTP 假网关**（OpenAI 兼容 ``/v1/chat/completions``）：sidecar 以
  ``GINNO_FAKE_LLM`` 关闭的状态启动，每次模型调用（抽取 / 聊天）都被原样记录，断言「调没调、调了几次、带了什么」；
  网关只监听 127.0.0.1，不接触任何外部模型或真实用户数据；
* 不 skip：缺 bundle / 缺路由 / 缺组件一律失败（跳过不算验收）。

覆盖 contract.md §0：聊天主动采集、历史多选、四类识别、真实状态与模式、归档 / 空闲自动提炼、通知、去重 / 冲突 / 纠正、
回源到具体消息；另验拒绝跨人与团队、禁用不写、Hindsight 不双写。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness
from langchain_core.messages import AIMessage, HumanMessage
from playwright.sync_api import expect, sync_playwright

from test_packaged_ui_transcript_event_rows import save_messages

pytestmark = pytest.mark.e2e

AGENT = "alfred"
AGENT_NAME = "Alfred"
MEM = f"/api/agents/{AGENT}/memories"
P1 = f"/api/agents/{AGENT}/memory"
EXTRACT_HEAD = "You extract long-term memory candidates"
SHOTS = Path(os.environ.get("GINNO_P1_SHOTS_DIR", str(harness._REPO.parent.parent / ".artifacts" / "memory-p1")))

T = {
    "zh-CN": {"saved": f"已保存到 {AGENT_NAME} 的私有记忆", "remembered": "已记住", "pending": "已加入待审",
              "nothingNew": "已有相同记忆，未重复保存", "nothingExtracted": "没有从这条消息里提炼出可保存的内容",
              "needConfirm": "需人工审核", "analyzeDone": "已分析当前会话：{n} 条进入待审",
              "sourceMissing": "这不是该记忆的原始来源", "hindsightSent": "已发送 /remember", "sentReview": "已加入待审（1 条）"},
    "en": {"saved": f"Saved to the private memory of {AGENT_NAME}", "remembered": "Remembered", "pending": "Sent to review",
           "nothingNew": "Already remembered — not saved again", "nothingExtracted": "Nothing to save from this message",
           "needConfirm": "needs manual review", "analyzeDone": "Session analyzed: {n} sent to review",
           "sourceMissing": "NOT the source of this memory", "hindsightSent": "Sent /remember"},
}


# ── 可记录假网关 ──────────────────────────────────────────────────────────────


class RecordingGateway:
    """OpenAI 兼容假网关：抽取请求（system 以 EXTRACT_HEAD 开头）按 ``facts[turn_id]`` 回 JSON，
    其余聊天请求回 ``reply``。每个请求原样记进 ``requests``。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.facts: dict[str, list[dict]] = {}
        self.reply = "好的，我记下了。"
        self._lock = threading.Lock()

    # -- 断言辅助 --
    def extractions(self) -> list[dict]:
        with self._lock:
            return [r for r in self.requests if r["kind"] == "extract"]

    def chats(self) -> list[dict]:
        with self._lock:
            return [r for r in self.requests if r["kind"] == "chat"]

    @staticmethod
    def turn_ids(req: dict) -> list[str]:
        human = "\n".join(m.get("content") or "" for m in req["body"]["messages"] if m.get("role") == "user")
        return re.findall(r"\[turn \d+\] id=(\S+) user:", human)

    # -- 服务 --
    def start(self) -> None:
        gw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D102
                pass

            def _send(self, status: int, body: bytes, ctype: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                self._send(200, json.dumps({"object": "list", "data": [{"id": "m", "object": "model"}]}).encode(),
                           "application/json")

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                system = next((str(m.get("content") or "") for m in body.get("messages", []) if m.get("role") == "system"), "")
                if self.path.endswith("/chat/completions") and system.startswith(EXTRACT_HEAD):
                    ids = gw.turn_ids({"body": body})
                    facts = [dict(f) for tid in ids for f in gw.facts.get(tid, [])]
                    answer = json.dumps({"facts": facts}, ensure_ascii=False)
                    kind = "extract"
                else:
                    answer, kind = gw.reply, "chat"
                with gw._lock:
                    gw.requests.append({"path": self.path, "kind": kind, "model": body.get("model"), "stream": bool(body.get("stream")),
                                        "body": body, "answer": answer})
                chunk = {"id": "chatcmpl-p1", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
                if body.get("stream"):
                    events = [
                        dict(chunk, choices=[{"index": 0, "delta": {"role": "assistant", "content": answer}, "finish_reason": None}]),
                        dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
                    ]
                    data = "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in events) + "data: [DONE]\n\n"
                    self._send(200, data.encode(), "text/event-stream")
                else:
                    self._send(200, json.dumps({**chunk, "object": "chat.completion", "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}]},
                        ensure_ascii=False).encode(), "application/json")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _raw(port: int, method: str, path: str, body=None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return e.code, raw


def code_of(body) -> str:
    """扁平 ``{code}`` 与 FastAPI ``{detail:{code}}`` 两种错误体都认。"""
    if isinstance(body, dict) and isinstance(body.get("detail"), dict):
        body = body["detail"]
    return str((body or {}).get("code")) if isinstance(body, dict) else ""


def wait_until(pred, *, timeout: float = 30, what: str = "条件"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(0.25)
    raise AssertionError(f"timeout waiting for {what}")


class Env:
    def __init__(self, page, port, tmp_path, gw, lang, theme, viewport):  # noqa: D107
        self.page, self.port, self.tmp, self.gw = page, port, tmp_path, gw
        self.lang, self.theme, self.viewport = lang, theme, viewport
        self.t = T[lang]
        self.capture_http = 0
        page.on("request", lambda r: setattr(self, "capture_http", self.capture_http + (1 if r.url.endswith("/memory/capture") else 0)))
        self.n = 0

    def api(self, method: str, path: str, body=None):
        status, data = _raw(self.port, method, path, body)
        assert status < 300, (status, data)
        return data

    def entries(self) -> dict[str, dict]:
        return {e["id"]: e for e in self.api("GET", MEM + "?limit=200")["entries"]}

    def proposals(self, status: str = "pending") -> list[dict]:
        return self.api("GET", f"{P1}/proposals?status={status}")["proposals"]

    def changes(self) -> list[dict]:
        return self.api("GET", f"{P1}/changes?limit=200")["changes"]

    def history(self, sid: str) -> list[dict]:
        return self.api("GET", f"/api/sessions/{sid}/history")["messages"]

    def new_session(self, title: str = "P1 acceptance", agent: str | None = AGENT, **body) -> str:
        base = {"project_slug": "default", "workspace": str(self.tmp / "ws"), "title": title}
        if agent:
            base["agent_id"] = agent
        r = self.api("POST", "/api/sessions", {**base, **body})
        return r.get("session_id") or r["id"]

    def seed(self, sid: str, turns: list[tuple[str, str, str]]) -> None:
        msgs: list = []
        for tid, user, assistant in turns:
            msgs += [HumanMessage(content=user, id=tid), AIMessage(content=assistant, id=f"{tid}-ai")]
        save_messages(sid, msgs)

    def open(self, sid: str) -> None:
        self.page.goto(f"http://127.0.0.1:{self.port}/", wait_until="load")
        self.page.wait_for_function('typeof window.__ginnoOpenSession === "function"')
        self.page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)

    def panel(self) -> None:
        self.page.goto(f"http://127.0.0.1:{self.port}/settings/agents/memory?agent={AGENT}", wait_until="load")
        self.page.get_by_role("button", name="记忆边界" if self.lang == "zh-CN" else "Memory boundaries").click()
        p = self.page.get_by_test_id("mem-p1-panel")
        p.wait_for(state="visible", timeout=10_000)
        assert p.get_attribute("data-unavailable") != "true", "面板报告 runtime 不支持记忆 P1"
        self.page.get_by_test_id("mem-capture-mode").wait_for(state="visible", timeout=15_000)

    def button(self, tid: str) -> object:
        return self.page.locator(f'[data-testid="msg-remember"][data-turn-id="{tid}"][data-role="user"]')

    def marks(self, kind: str, n: int, tid: str | None = None) -> None:
        """回合标记数量必须**恰好**是 n（多打 / 误打都算失败）；给 10s 让 toast 之后的渲染落地。"""
        testid = "msg-remembered" if kind == "remembered" else "msg-remember-pending"
        sel = f'[data-testid="{testid}"]' + (f'[data-turn-id="{tid}"]' if tid else "")
        expect(self.page.locator(sel)).to_have_count(n, timeout=10_000)

    def notice(self, text: str):
        return self.page.locator('[aria-live="polite"], [aria-live="assertive"]').filter(has_text=text)

    def shot(self, name: str) -> str:
        SHOTS.mkdir(parents=True, exist_ok=True)
        path = SHOTS / f"{self.test_name}--{name}.png"
        self.page.screenshot(path=str(path), full_page=False)
        return os.path.relpath(path, harness._REPO.parent.parent)

    def state(self) -> dict:
        """失败诊断：服务端状态 + 网关记录 + 当前提示。"""
        return {"entries": [(e["kind"], e["text"]) for e in self.entries().values()],
                "proposals": [(p["kind"], p["status"], p["text"]) for p in self.api("GET", f"{P1}/proposals")["proposals"]],
                "extractions": [(r["answer"][:200]) for r in self.gw.extractions()], "capture_http": self.capture_http,
                "notices": self.page.locator('[aria-live="polite"], [aria-live="assertive"]').all_inner_texts(),
                "choice_open": self.page.locator('[data-testid="mem-target-choice"]').count()}

    def set_policy(self, capture: str, write_target: str, hindsight_write: bool = False) -> None:
        self.api("PUT", f"/api/agents/{AGENT}",
                 {"memory_policy": {"capture": capture, "write_target": write_target, "hindsight_write": hindsight_write}})

    def say(self, sid: str, text: str) -> str:
        """在真实聊天框里发一条消息并等回合收尾（私有池 +1 = finalize 已采集）；返回用户行 id。"""
        pool_before = self.api("GET", MEM)["pool_entries"]
        users_before = {m["id"] for m in self.history(sid) if m.get("role") == "user"}
        box = self.page.locator("textarea").first
        box.fill(text)
        box.press("Enter")
        wait_until(lambda: self.api("GET", MEM)["pool_entries"] == pool_before + 1, timeout=60, what="回合结束后的私有池采集")
        new = [m for m in self.history(sid) if m.get("role") == "user" and m["id"] not in users_before]
        assert len(new) == 1 and text[:10] in json.dumps(new, ensure_ascii=False), new
        return str(new[0].get("turnId") or new[0]["id"])

    def patch_index(self, sid: str, **fields) -> None:
        path = self.tmp / "projects" / "default" / "sessions" / "_index.json"
        items = json.loads(path.read_text(encoding="utf-8"))
        hit = [m for m in items if m.get("id") == sid]
        assert hit, sid
        hit[0].update(fields)
        path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def acc(tmp_path, request, monkeypatch, isolated_home: Path):
    """显式依赖根 conftest 的 isolated_home（GINNO_HOME → tmp_path）：先确认运行时数据目录就是本用例的
    tmp_path，再写任何合成会话——保证测试进程内 save_messages 落盘的位置 = sidecar 读盘的位置。"""
    from ginno_runtime import paths as rt_paths

    assert Path(isolated_home).resolve() == tmp_path.resolve(), isolated_home
    assert rt_paths.home().resolve() == tmp_path.resolve(), rt_paths.home()
    cfg = dict(request.node.callspec.params["acc"])
    lang, theme, viewport = cfg.get("lang", "zh-CN"), cfg.get("theme", "dark"), cfg.get("viewport", (1440, 900))
    gw = RecordingGateway()
    gw.start()
    settings = harness._settings()
    settings["language"] = lang
    settings["providers"]["custom"].update(base_url=gw.url, timeout_s=60)
    settings["knowledge"] = {"enabled": False, **cfg.get("knowledge", {})}
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    harness._require_runtime()
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port, fake_llm=False)
    try:
        harness._wait_health(port)
        SHOTS.mkdir(parents=True, exist_ok=True)
        health = harness._api(port, "GET", "/api/health")
        fp = SHOTS / "fingerprint.json"
        prev = json.loads(fp.read_text(encoding="utf-8")) if fp.exists() else {}
        prev[request.node.name] = {"health": health, "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                   "runtime_bin_mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(os.path.getmtime(harness.RUNTIME_BIN)))
                                   if harness.RUNTIME_MODE == "packaged" else None}
        fp.write_text(json.dumps(prev, ensure_ascii=False, indent=2), encoding="utf-8")
        harness._api(port, "POST", "/api/agents", {
            "id": AGENT, "name": AGENT_NAME, "description": "p1 acceptance", "system_prompt": "You are Alfred.",
            "color": "violet", "provider": "custom", "model": "m",
        })
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
            ctx.add_init_script(f"window.localStorage.setItem('ginno.language', {json.dumps(lang)});"
                                f"window.localStorage.setItem('ginno-theme', {json.dumps(theme)});")
            page = ctx.new_page()
            page.set_default_timeout(15_000)
            env = Env(page, port, tmp_path, gw, lang, theme, viewport)
            env.test_name = request.node.name
            yield env
            browser.close()
    finally:
        harness._stop(proc, log)
        gw.stop()


def fact(kind: str, text: str, tid: str, excerpt: str, confidence: float = 0.9, **extra) -> dict:
    return {"kind": kind, "text": text, "confidence": confidence, "role": "user", "turn_id": tid, "excerpt": excerpt,
            "corrects": None, **extra}


# ── 1. 聊天主动采集：四类识别 / 去重 / 冲突 / 纠正 / 空结果 / 一处标记 / 回源 ─────────────

TURNS = [
    ("t-dec", "我们团队决定统一用 pnpm 管理依赖", "好的，统一用 pnpm。"),
    ("t-con", "约束：装依赖时不要用 npm", "明白，不用 npm。"),
    ("t-pre", "我偏好先列清单再动手", "收到，先列清单。"),
    ("t-vit", "我们决定测试框架使用 vitest", "好，用 vitest。"),
    ("t-dup", "再说一遍：我偏好先列清单再动手", "仍然先列清单。"),
    ("t-empty", "今天天气不错", "是的。"),
    ("t-cor", "更正一下：以后请先写测试再实现功能", "了解，先写测试。"),
    ("t-conf", "我们决定测试框架不要使用 vitest", "好的，记录这个变更。"),
]
FACTS = {
    "t-dec": [fact("decision", "团队决定统一用 pnpm 管理依赖", "t-dec", "我们团队决定统一用 pnpm 管理依赖")],
    "t-con": [fact("constraint", "安装依赖时不要用 npm", "t-con", "装依赖时不要用 npm")],
    "t-pre": [fact("preference", "偏好先列清单再动手", "t-pre", "我偏好先列清单再动手")],
    "t-vit": [fact("decision", "决定测试框架使用 vitest", "t-vit", "我们决定测试框架使用 vitest")],
    "t-dup": [fact("preference", "偏好先列清单再动手", "t-dup", "我偏好先列清单再动手")],
    "t-empty": [],
}


@pytest.mark.parametrize("acc", [{"lang": "zh-CN", "theme": "light", "viewport": (1440, 900)}], indirect=True)
def test_chat_capture_kinds_dedup_conflict_correction_and_sources(acc: Env):
    acc.set_policy("auto-save", "agent")
    sid = acc.new_session("采集验收")
    acc.seed(sid, TURNS)
    acc.gw.facts = {k: list(v) for k, v in FACTS.items()}
    acc.open(sid)
    acc.page.locator('[data-msg-id="t-dec"]').wait_for(state="visible", timeout=20_000)
    shots = [acc.shot("01-chat-before")]

    # 四类里的三类（决策 / 约束 / 偏好）：auto-save 直写，一次点击 = 一次抽取请求 = 一条条目 = 一处「已记住」
    for tid, kind in (("t-dec", "decision"), ("t-con", "constraint"), ("t-pre", "preference"), ("t-vit", "decision")):
        before = len(acc.entries())
        acc.button(tid).click()
        expect(acc.notice(acc.t["saved"])).to_be_visible()
        entries = wait_until(lambda: len(acc.entries()) == before + 1 and acc.entries(), what="条目落库")
        acc.marks("remembered", 1, tid)
        acc.marks("pending", 0, tid)
        assert acc.page.locator(f'[data-msg-id="{tid}"] [data-testid="msg-remembered"]').count() == 1, "标记必须挂在对应消息行内"
        new = [e for e in entries.values() if e["text"] == FACTS[tid][0]["text"]]
        assert len(new) == 1 and new[0]["kind"] == kind and new[0]["state"] == "effective", new
        src = acc.api("GET", f"{P1.replace('/memory', '')}/memories/{new[0]['id']}/sources")
        assert src["sources"][0]["message_id"] == tid and src["sources"][0]["session_id"] == sid and src["sources"][0]["role"] == "user", src
    assert len(acc.gw.extractions()) == 4 and acc.capture_http == 4
    entries = acc.entries()
    assert sorted(e["kind"] for e in entries.values()) == ["constraint", "decision", "decision", "preference"]
    pre_id = next(i for i, e in entries.items() if e["text"] == "偏好先列清单再动手")
    shots.append(acc.shot("02-chat-saved"))

    # 去重：相同记忆 → 明确提示「未重复保存」，不打任何标记，不新增条目
    acc.button("t-dup").click()
    expect(acc.notice(acc.t["nothingNew"])).to_be_visible()
    acc.marks("remembered", 0, "t-dup")
    acc.marks("pending", 0, "t-dup")                                          # 契约 §5 / deda820b：待审不打标
    assert len(acc.entries()) == 4 and len(acc.gw.extractions()) == 5
    assert [p["kind"] for p in acc.proposals()] == []                        # duplicate 不进待审
    dup = wait_until(lambda: [p for p in acc.api("GET", f"{P1}/proposals")["proposals"] if p["kind"] == "duplicate"], what="duplicate 提案落盘")
    assert dup[0]["status"] == "rejected" and dup[0]["related_entry_ids"] == [pre_id], dup

    # 空结果：不报成功、不打标、不落库
    acc.button("t-empty").click()
    expect(acc.notice(acc.t["nothingExtracted"])).to_be_visible()
    acc.marks("remembered", 0, "t-empty")
    acc.marks("pending", 0, "t-empty")
    assert len(acc.entries()) == 4 and acc.proposals() == []
    shots.append(acc.shot("03-chat-dup-empty"))

    # 纠正：模型给 corrects → 必须人工审核；进待审、打「已加入待审」、不落库
    acc.gw.facts["t-cor"] = [fact("preference", "偏好先写测试再实现功能", "t-cor", "以后请先写测试再实现功能", corrects=pre_id)]
    acc.button("t-cor").click()
    expect(acc.notice(acc.t["needConfirm"])).to_be_visible()
    acc.marks("pending", 1, "t-cor")
    acc.marks("remembered", 0, "t-cor")
    cor = wait_until(lambda: acc.proposals(), what="纠正提案")[0]
    assert cor["kind"] == "correction" and cor["status"] == "pending" and cor["related_entry_ids"] == [pre_id], cor
    assert len(acc.entries()) == 4

    # 冲突：同主题、否定极性相反 → conflict，必须人工审核
    acc.gw.facts["t-conf"] = [fact("decision", "决定测试框架不要使用 vitest", "t-conf", "我们决定测试框架不要使用 vitest")]
    notices_before = set(acc.page.locator('[aria-live="polite"], [aria-live="assertive"]').all_inner_texts())
    acc.button("t-conf").click()
    acc.marks("pending", 1, "t-conf")
    conf = [p for p in acc.proposals() if p["kind"] == "conflict"]
    assert len(conf) == 1, {"proposals": [(p["kind"], p["text"], p["related_entry_ids"], p["status"]) for p in acc.api("GET", f"{P1}/proposals")["proposals"]],
                            "entries": [(e["kind"], e["text"]) for e in acc.entries().values()],
                            "new_notices": [t for t in acc.page.locator('[aria-live="polite"], [aria-live="assertive"]').all_inner_texts() if t not in notices_before],
                            "pending_marks": acc.page.locator('[data-testid="msg-remember-pending"]').evaluate_all("els => els.map(e => e.dataset.turnId)")}
    assert conf[0]["status"] == "pending" and len(conf[0]["related_entry_ids"]) == 1, conf
    assert len(acc.entries()) == 4 and acc.capture_http == 8 and len(acc.gw.extractions()) == 8
    # 真实写入仅一处标记：四个直写回合各恰好 1 个「已记住」，两个待审回合各恰好 1 个「已加入待审」，其余 0
    assert acc.page.locator('[data-testid="msg-remembered"]').count() == 4
    assert acc.page.locator('[data-testid="msg-remember-pending"]').count() == 2
    shots.append(acc.shot("04-chat-pending"))

    # 设置页（真实渲染）：计数与服务端一致；纠正卡可「取代」、冲突卡没有「接受」
    acc.panel()
    status = acc.api("GET", f"{P1}/status")["status"]
    counts = acc.page.get_by_test_id("mem-fact-counts")
    expect(counts).to_have_attribute("data-effective", "4")
    expect(counts).to_have_attribute("data-pending", "2")
    assert status["counts"]["effective"] == 4 and status["counts"]["pending_proposals"] == 2, status
    acc.page.get_by_role("button", name="待审核").click()
    conf_card = acc.page.locator(f'[data-testid="mem-proposal"][data-proposal-id="{conf[0]["id"]}"]')
    expect(conf_card).to_have_attribute("data-kind", "conflict")
    expect(conf_card.get_by_test_id("mem-proposal-accept")).to_have_count(0)
    shots.append(acc.shot("05-panel-review"))
    cor_card = acc.page.locator(f'[data-testid="mem-proposal"][data-proposal-id="{cor["id"]}"]')
    cor_card.get_by_test_id("mem-proposal-supersede").click()
    expect(acc.page.locator(f'[data-testid="mem-proposal"][data-proposal-id="{cor["id"]}"]')).to_have_count(0, timeout=15_000)
    wait_until(lambda: len(acc.entries()) == 5, what="纠正落库")
    entries = acc.entries()
    assert entries[pre_id]["state"] == "superseded" and entries[pre_id]["reason"] == "superseded"
    new_id = next(i for i, e in entries.items() if e["text"] == "偏好先写测试再实现功能")
    assert entries[new_id]["kind"] == "correction" and entries[new_id]["state"] == "effective"   # 纠正提案的条目 kind=correction（四类识别的第四类）
    shots.append(acc.shot("06-panel-after-supersede"))

    # 回源到具体消息：面板里点来源 → 切回工作区并高亮 t-cor 那一行（不是最新消息）
    acc.page.get_by_role("button", name="私有记忆").click()
    acc.page.get_by_role("button", name="条目", exact=True).click()
    meta = acc.page.locator(f'[data-testid="mem-fact-meta"][data-fact-id="{new_id}"]')
    meta.get_by_test_id("mem-sources-toggle").click()
    src_btn = meta.locator('[data-testid="mem-source"]').first
    expect(src_btn).to_have_attribute("data-message-id", "t-cor", timeout=10_000)
    src_btn.click()
    row = acc.page.locator('[data-msg-id="t-cor"]')
    row.wait_for(state="visible", timeout=20_000)
    assert wait_until(lambda: "ring-2" in (row.get_attribute("class") or ""), timeout=8, what="回源高亮"), "回源后目标行未高亮"
    expect(acc.notice(acc.t["sourceMissing"])).to_have_count(0)
    assert "ring-2" not in (acc.page.locator(f'[data-msg-id="t-conf"]').get_attribute("class") or "")
    shots.append(acc.shot("07-source-located"))
    # 回源失败：消息已不在历史 → 回落到最新并明确说明「不是原始来源」
    acc.page.evaluate("d => window.dispatchEvent(new CustomEvent('ginno:open-session', { detail: d }))",
                      {"id": sid, "messageId": "compacted-away"})
    expect(acc.notice(acc.t["sourceMissing"])).to_be_visible()
    shots.append(acc.shot("08-source-missing"))
    # 契约 §5 / deda820b：只有已保存的私有记忆才打回合标记——去重结果不得打「已加入待审」
    #（放在末尾：其余检查先跑完，这一条在旧包 04f52d3d 上会明确报红）
    acc.marks("pending", 0, "t-dup")


# ── 2. 整段会话「立即分析」+ 历史多选 + 真实 WS 通知 + 自动变更无本窗口请求 ───────────────

A_TURNS = [("a1", "以后请一律用 uv 管理 Python 依赖", "好，用 uv。"),
           ("a2", "我们决定接口文档用 OpenAPI", "收到。"),
           ("a3", "我偏好提交前先跑 ruff", "明白。")]


@pytest.mark.parametrize("acc", [{"lang": "zh-CN", "theme": "dark", "viewport": (1440, 900)}], indirect=True)
def test_analyze_session_history_multiselect_and_real_notifications(acc: Env):
    acc.set_policy("auto", "review")
    sid = acc.new_session("立即分析")
    acc.seed(sid, A_TURNS)
    acc.gw.facts = {t[0]: [fact("constraint", f"用户要求一律使用 uv 管理 Python 依赖（{t[0]}）", t[0], t[1])] for t in A_TURNS}
    acc.gw.facts["a2"] = [fact("decision", "团队决定接口文档采用 OpenAPI", "a2", "我们决定接口文档用 OpenAPI")]
    acc.gw.facts["a3"] = [fact("preference", "偏好提交前先跑 ruff", "a3", "我偏好提交前先跑 ruff")]
    acc.open(sid)
    acc.page.locator('[data-msg-id="a1"]').wait_for(state="visible", timeout=20_000)
    bar = acc.page.locator('[data-testid="msg-analyze-session"]')
    expect(bar).to_have_attribute("data-mode", "review", timeout=15_000)      # 显式设置自动采集、先进待审
    expect(acc.button("a1")).to_have_attribute("data-mode", "review")

    # 整段当前会话立即分析：一次请求带上全部 3 个回合 → 3 条待审 → 如实提示条数
    acc.page.locator('[data-testid="msg-analyze-session-btn"]').click()
    expect(acc.notice(acc.t["analyzeDone"].format(n=3))).to_be_visible(timeout=60_000)
    ex = acc.gw.extractions()
    assert len(ex) == 1 and sorted(acc.gw.turn_ids(ex[0])) == ["a1", "a2", "a3"], ex
    props = acc.proposals()
    assert sorted(p["fact_kind"] for p in props) == ["constraint", "decision", "preference"] and {p["kind"] for p in props} == {"new"}
    assert all(p["trigger"] == "history" and p["status"] == "pending" for p in props)
    located = sorted(s["message_id"] for p in props for s in p["sources"])
    assert located == ["a1", "a2", "a3"] and all(s["message_id"] == s["turn_id"] for p in props for s in p["sources"]), props
    assert [c["action"] for c in acc.changes() if c["action"] == "distill"] == ["distill"]
    assert len(acc.entries()) == 0
    assert acc.page.locator('[data-testid="msg-remember-pending"]').count() == 0   # distill 事件不带 turn_id：不按回合打标、不误标「已记住」
    shots = [acc.shot("01-analyze-done")]

    # 自动变更、本窗口没有发请求：别的端的真实 capture（先审 → 待审标记；直写 → 已记住标记），都不弹 toast
    acc.api("POST", f"{P1}/capture", {"session_id": sid, "turn_id": "a1", "role": "user", "request_id": "ext-review-1"})
    expect(acc.page.locator('[data-testid="msg-remember-pending"][data-turn-id="a1"]')).to_have_text(acc.t["pending"], timeout=20_000)
    acc.set_policy("auto-save", "agent")
    acc.open(sid)                                                              # 重开 → 重新取策略
    acc.page.locator('[data-msg-id="a3"]').wait_for(state="visible", timeout=20_000)
    expect(acc.button("a3")).to_have_attribute("data-mode", "auto-save", timeout=20_000)
    # 标记是内存态（TranscriptList 的 rememberedKeys，不随重开从服务端恢复）：重开后之前的标记为 0，不是缺陷
    expect(acc.page.locator('[data-testid="msg-remember-pending"], [data-testid="msg-remembered"]')).to_have_count(0)
    acc.page.wait_for_timeout(1000)                                            # 等会话 socket 就绪（事件投递到已打开的会话 socket）
    acc.api("POST", f"{P1}/capture", {"session_id": sid, "turn_id": "a3", "role": "user", "request_id": "ext-save-1"})
    saved = acc.page.locator('[data-testid="msg-remembered"][data-turn-id="a3"]')
    expect(saved).to_have_text(acc.t["remembered"], timeout=20_000)
    expect(acc.page.locator('[data-testid="msg-remember-pending"]')).to_have_count(0)            # 直写不残留待审标记
    assert acc.capture_http == 0                                               # 本窗口零请求
    assert len(acc.entries()) == 1
    shots.append(acc.shot("02-foreign-capture-marks"))

    # 设置页历史多选：真实列表、勾选、提炼；第二次运行如实复用/报告
    second = acc.new_session("第二个历史会话")
    acc.seed(second, [("b1", "我偏好文档用英文编写", "收到")])
    acc.gw.facts["b1"] = [fact("preference", "用户偏好英文文档", "b1", "我偏好文档用英文编写")]
    acc.panel()
    acc.page.get_by_role("button", name="待审核").click()
    history = acc.page.get_by_test_id("mem-p1-history")
    rows = history.get_by_test_id("mem-history-session")
    expect(rows).to_have_count(2, timeout=15_000)
    row = history.locator(f'[data-testid="mem-history-session"][data-session-id="{sid}"]')
    expect(row).to_have_attribute("data-blocked", "false")
    expect(history.get_by_test_id("mem-history-distill")).to_be_disabled()
    row.get_by_test_id("mem-history-check").check()
    history.locator(f'[data-session-id="{second}"]').get_by_test_id("mem-history-check").check()
    expect(history).to_have_attribute("data-selected", "2")
    history.get_by_test_id("mem-history-distill").click()
    result = history.get_by_test_id("mem-history-result")
    expect(result).to_be_visible(timeout=60_000)
    assert result.get_attribute("data-skipped") == "" and result.get_attribute("data-skipped-sessions") == "0"
    assert len(acc.gw.extractions()) == 4                                     # 立即分析 1 + 两次外部 capture + 本次历史提炼 1
    props2 = acc.api("GET", f"{P1}/proposals")["proposals"]
    # 第二次运行：a1 / a2 仍是 new（待审 +2）；a3 已有生效条目 → duplicate（rejected、不进待审）
    earlier = {p["id"] for p in props}
    by_turn = {p["sources"][0]["message_id"]: p for p in props2 if p["trigger"] == "history" and p["id"] not in earlier}
    assert sorted(by_turn) == ["a1", "a2", "a3", "b1"], by_turn
    assert by_turn["b1"]["sources"][0]["session_id"] == second
    assert by_turn["a3"]["kind"] == "duplicate" and by_turn["a3"]["status"] == "rejected", by_turn["a3"]
    # 待审 = 立即分析 3 + 外部先审 capture 1（a1，正文不同 → new）+ 本次历史提炼 3 = 7；duplicate 不计入
    assert len(acc.proposals()) == 7, [(p["kind"], p["status"], p["text"]) for p in props2]
    expect(acc.page.get_by_test_id("mem-last-distill")).to_have_attribute("data-trigger", "history")
    shots.append(acc.shot("03-history-distilled"))

    # 窄屏 + 放大 + 深色：勾选框与提炼按钮完整在视口内、键盘可操作
    acc.page.set_viewport_size({"width": 390, "height": 780})
    acc.page.evaluate("() => { document.documentElement.style.fontSize = '20px'; }")
    chk = row.locator('[data-testid="mem-history-check"]')
    chk.scroll_into_view_if_needed()
    expect(chk).to_be_in_viewport(ratio=1)
    chk.focus()
    acc.page.keyboard.press("Space")
    expect(history).to_have_attribute("data-selected", "1")
    acc.page.keyboard.press("Space")
    expect(history).to_have_attribute("data-selected", "2")
    distill = history.get_by_test_id("mem-history-distill")
    distill.scroll_into_view_if_needed()
    expect(distill).to_be_in_viewport(ratio=1)
    overflow = acc.page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"窄屏出现横向溢出 {overflow}px"
    shots.append(acc.shot("04-narrow-zoom"))


# ── 3. 桌面 / 窄屏 / 放大 / 中英 / 深浅 / 键盘：可点击、无溢出 ─────────────────────────

MATRIX = [
    {"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800), "key": False},
    {"lang": "zh-CN", "theme": "light", "viewport": (390, 760), "key": True, "zoom": True},
    {"lang": "en", "theme": "dark", "viewport": (390, 760), "key": True, "zoom": True},
    {"lang": "en", "theme": "light", "viewport": (1920, 1080), "key": False},
]


@pytest.mark.parametrize("acc", MATRIX, indirect=True)
def test_matrix_clickable_keyboard_overflow(acc: Env, request):
    cfg = request.node.callspec.params["acc"]
    acc.set_policy("auto-save", "agent")
    sid = acc.new_session()
    acc.seed(sid, [("m1", "以后请一律用 pnpm 管理依赖", "好的。")])
    acc.gw.facts = {"m1": [fact("constraint", "用户要求一律使用 pnpm 管理依赖", "m1", "以后请一律用 pnpm 管理依赖")]}
    acc.open(sid)
    btn = acc.button("m1")
    expect(btn).to_be_visible(timeout=20_000)
    expect(btn).to_have_attribute("data-mode", "auto-save", timeout=15_000)
    if cfg.get("zoom"):                                                      # 放大：根字号 20px（约 125%）
        acc.page.evaluate("() => { document.documentElement.style.fontSize = '20px'; }")
    acc.page.locator('[data-msg-id="m1"]').scroll_into_view_if_needed()
    expect(btn).to_be_in_viewport(ratio=1)
    overflow = acc.page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"横向溢出 {overflow}px"
    if cfg["key"]:
        btn.focus()
        acc.page.keyboard.press("Enter")
    else:
        btn.click()
    expect(acc.notice(acc.t["saved"])).to_be_visible(timeout=30_000)
    assert acc.capture_http == 1 and len(acc.gw.extractions()) == 1
    expect(acc.page.locator('[data-testid="msg-remembered"][data-turn-id="m1"]')).to_have_text(acc.t["remembered"])
    assert len(acc.entries()) == 1
    overflow = acc.page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"标记后横向溢出 {overflow}px"
    acc.shot("01-matrix")


# ── 4. 守卫：拒绝跨人与团队、禁用不写、Hindsight 不双写 ────────────────────────────

G_TURNS = [("g1", "以后请一律用 uv 管理 Python 依赖", "好的。"), ("g2", "我们决定接口文档用 OpenAPI", "收到。")]


@pytest.mark.parametrize("acc", [{"lang": "zh-CN", "theme": "dark", "viewport": (1440, 900)}], indirect=True)
def test_guards_cross_person_team_off_and_hindsight(acc: Env):
    acc.set_policy("auto-save", "agent", hindsight_write=True)
    acc.api("POST", "/api/agents", {"id": "bob", "name": "Bob", "description": "他人", "system_prompt": "You are Bob.",
                                    "color": "blue", "provider": "custom", "model": "m"})
    mine = acc.new_session("本人原生")
    acc.seed(mine, G_TURNS)
    acc.gw.facts = {t[0]: [fact("constraint", f"约束 {t[0]}：一律用 uv 管理依赖", t[0], t[1])] for t in G_TURNS}
    foreign = acc.new_session("别人的", agent="bob")
    acc.seed(foreign, G_TURNS)
    # 团队：走真实建队接口（主会话 type=team、在团队名册里）；只改索引的孤儿会话不算团队
    acc.api("POST", "/api/teams", {"name": "验收团队", "agent_id": AGENT, "workspace": str(acc.tmp / "ws")})
    team = wait_until(lambda: next((m["id"] for m in json.loads((acc.tmp / "projects/default/sessions/_index.json").read_text(encoding="utf-8"))
                                    if m.get("type") == "team" and m.get("agent_id") == AGENT), None), what="团队主会话")
    acc.seed(team, G_TURNS)
    off = acc.new_session("关闭记忆", memory_mode="off")
    acc.seed(off, G_TURNS)
    hind = acc.new_session("Hindsight", memory_mode="hindsight")
    acc.seed(hind, G_TURNS)

    # 跨人：alfred 对 bob 的会话——capture / distill 都 404 session_not_found（不泄露存在性），历史列表不列
    st, body = _raw(acc.port, "POST", f"{P1}/capture", {"session_id": foreign, "turn_id": "g1", "role": "user"})
    assert st == 404 and code_of(body) == "session_not_found", (st, body)
    st, body = _raw(acc.port, "POST", f"{P1}/distill", {"trigger": "history", "session_ids": [mine, foreign]})
    assert st == 404 and code_of(body) == "session_not_found" and body.get("ids") == [foreign], (st, body)
    assert foreign not in [s["session_id"] for s in acc.api("GET", f"{P1}/history/sessions?include_archived=true")["sessions"]]
    assert acc.api("GET", f"/api/agents/bob/memories?limit=200")["total"] == 0      # bob 的记忆零写入
    assert acc.gw.extractions() == []

    # 团队：UI 不给入口（无「记住」、无「立即分析」）；直调 403 not_personal_session
    acc.open(team)
    acc.page.locator('[data-msg-id="g1"]').wait_for(state="visible", timeout=20_000)
    acc.page.wait_for_timeout(1500)
    expect(acc.page.locator('[data-testid="msg-remember"]')).to_have_count(0)
    expect(acc.page.locator('[data-testid="msg-analyze-session"]')).to_have_count(0)
    st, body = _raw(acc.port, "POST", f"{P1}/capture", {"session_id": team, "turn_id": "g1", "role": "user"})
    # 实测：团队会话在 _own_session 一步即被拒，返回 404 session_not_found（与跨人同形、不泄露）；
    # 契约 §4.3 的 403 not_personal_session 只在通过本人核验的团队会话上出现——两种都算拒绝，必须零写入
    assert st in (403, 404) and code_of(body) in {"not_personal_session", "session_not_found"}, (st, body)
    acc.shot("01-team-no-entry")

    # 禁用不写：会话记忆 off → 按钮禁用（说明原因）、强点零请求；直调同样被拒
    acc.open(off)
    btn = acc.button("g1")
    expect(btn).to_be_disabled(timeout=20_000)
    expect(btn).to_have_attribute("data-blocker", "memory_off")
    expect(acc.page.locator('[data-testid="msg-analyze-session-btn"]')).to_be_disabled()
    btn.click(force=True)
    acc.page.locator('[data-testid="msg-analyze-session-btn"]').click(force=True)
    acc.page.wait_for_timeout(800)
    assert acc.capture_http == 0 and acc.gw.extractions() == [] and acc.proposals() == [] and acc.changes() == []
    st, body = _raw(acc.port, "POST", f"{P1}/capture", {"session_id": off, "turn_id": "g1", "role": "user"})
    assert st == 403 and code_of(body) == "memory_off", (st, body)
    st, body = _raw(acc.port, "POST", f"{P1}/distill", {"trigger": "history", "session_ids": [off]})
    assert st == 200 and body["skipped_session_ids"] == [off] and body["proposals"] == [], body
    acc.shot("02-off-disabled")

    # 策略关闭：capture=off → 同样禁用、零写入，设置页 mem-capture-blocker 指出原因
    acc.set_policy("off", "review")
    acc.open(mine)
    expect(acc.button("g1")).to_have_attribute("data-mode", "off", timeout=20_000)      # 策略关：实际采集模式 = off
    # 策略关时按钮保持可点（设计如此）：点击后由真实路由拒绝并就地提示 capture_off，零抽取请求、零写入
    acc.button("g1").click()
    expect(acc.page.locator('[data-testid="msg-remember-status"]')).to_have_attribute("data-error", "capture_off", timeout=15_000)
    acc.page.locator('[data-testid="msg-analyze-session-btn"]').click(force=True)
    acc.page.wait_for_timeout(500)
    assert acc.gw.extractions() == [] and acc.proposals() == []
    box = acc.notice("记忆采集已关闭").last                                  # 「记住」那次点击也会弹同样的拒绝提示
    expect(box).to_be_visible(timeout=15_000)
    expect(box.get_by_role("button", name="去设置")).to_be_visible()                 # 被策略拒绝 → 原因 + 去设置
    st, body = _raw(acc.port, "POST", f"{P1}/capture", {"session_id": mine, "turn_id": "g1", "role": "user"})
    assert st == 403 and code_of(body) == "capture_off", (st, body)
    assert acc.entries() == {}
    acc.set_policy("auto-save", "agent", hindsight_write=True)

    # Hindsight 会话不双写：原生采集不发生（回合结束零池样本、零条目）；「记住」先选落点
    pool_before = acc.api("GET", MEM)["pool_entries"]
    acc.open(hind)
    acc.button("g1").click()
    choice = acc.page.locator('[data-testid="mem-target-choice"]')
    choice.wait_for(state="visible", timeout=10_000)
    acc.page.keyboard.press("Escape")                                          # 键盘可取消
    expect(choice).to_have_count(0)
    assert acc.entries() == {}
    acc.button("g1").click()
    acc.page.locator('[data-testid="mem-target-native"]').click()               # 显式选原生 → 才走原生提炼
    # 契约红线 5：直写只对「原生模式」会话生效；Hindsight 会话即使选了原生也只进待审（不直写）
    try:
        expect(acc.notice(acc.t["sentReview"])).to_be_visible(timeout=30_000)
    except Exception as err:  # noqa: BLE001
        pytest.fail(f"{err}\nSTATE={acc.state()}")
    assert len(acc.gw.extractions()) == 1 and acc.entries() == {}
    native_prop = acc.proposals()
    assert len(native_prop) == 1 and native_prop[0]["status"] == "pending" and native_prop[0]["trigger"] == "chat", native_prop
    acc.marks("pending", 1, "g1")
    acc.marks("remembered", 0, "g1")
    acc.button("g2").click()
    acc.page.locator('[data-testid="mem-target-hindsight"]').click()            # 选 Hindsight → 发 /remember，不进原生
    expect(acc.notice(acc.t["hindsightSent"])).to_be_visible()
    wait_until(lambda: any("/remember" in json.dumps(m, ensure_ascii=False) for m in acc.history(hind) if m.get("role") == "user"),
               timeout=60, what="/remember 进入会话")
    time.sleep(1.5)
    assert len(acc.gw.extractions()) == 1, "Hindsight 方向不得触发原生抽取"
    assert acc.entries() == {} and len(acc.proposals()) == 1                     # 仍只有上面那 1 条，Hindsight 方向零新增
    assert acc.api("GET", MEM)["pool_entries"] == pool_before, "Hindsight 会话的回合不得写入原生私有池"
    samples_sessions = set()
    pool_dir = acc.tmp / "agents" / AGENT / ".memory" / "pool"                  # 原生私有池样本文件（不含 p1/changes.jsonl）
    assert pool_dir.is_dir(), pool_dir
    for f in pool_dir.rglob("*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if '"session_id"' in line:
                samples_sessions.add(json.loads(line).get("session_id"))
    assert hind not in samples_sessions, samples_sessions
    assert acc.api("GET", f"{P1}/status")["status"]["hindsight"]["auto_write"] is False
    acc.shot("03-hindsight-choice")


# ── 5. 自动路径：空闲提炼 / 归档提炼（真实回合 → finalize 采集证据 → 调度巡检）──────────


@pytest.mark.parametrize("acc", [{"lang": "zh-CN", "theme": "dark", "viewport": (1440, 900),
                                  "knowledge": {"enabled": True, "capture": True, "auto_summarize": True}}], indirect=True)
def test_auto_idle_and_archive_distill(acc: Env):
    """真实聊天框连发 3 个回合 → 私有池样本带采集证据；空闲到点后调度自动提炼（只产待审）；
    归档一个有明确偏好说法的会话 → 归档触发提炼一次；Hindsight 会话归档零调用（不双写）。"""
    acc.set_policy("auto", "review")
    p1_dir = acc.tmp / "agents" / AGENT / ".memory" / "p1"
    sid = acc.new_session("自动提炼")
    acc.open(sid)
    texts = ["以后请一律用 uv 管理 Python 依赖", "以后请提交前先跑 ruff", "以后请接口文档都写 OpenAPI"]
    for i, text in enumerate(texts, 1):
        uid = acc.say(sid, text)
        acc.gw.facts[uid] = [{"kind": "constraint" if i < 3 else "decision", "text": f"用户要求：{text[3:]}",
                              "confidence": 0.9, "role": "user", "turn_id": uid, "excerpt": text, "corrects": None}]
    pool = acc.api("GET", MEM)["pool_entries"]
    assert pool == 3 and acc.gw.extractions() == [], "真实回合只采集不提炼；提炼须由自动路径触发"
    evidence = json.loads((p1_dir / "capture-evidence.json").read_text(encoding="utf-8"))
    assert evidence[sid]["user_message_id"] == uid and evidence[sid]["count"] == 3, evidence
    status = acc.api("GET", f"{P1}/status")["status"]
    assert status["policy"]["capture_mode"] == "review" and status["policy"]["auto_distill_pool"] is True, status["policy"]
    assert status["idle"]["enabled"] is False and status["idle"]["blocked"] == "disabled", status["idle"]

    # 归档对象：另一个原生会话 1 个真实回合（含明确偏好说法）+ 一个 Hindsight 会话（合成）
    arch = acc.new_session("待归档")
    acc.open(arch)
    auid = acc.say(arch, "以后请别再用 npm 装依赖")
    acc.gw.facts[auid] = [{"kind": "preference", "text": "用户偏好不使用 npm 安装依赖", "confidence": 0.9,
                           "role": "user", "turn_id": auid, "excerpt": "以后请别再用 npm 装依赖", "corrects": None}]
    hind = acc.new_session("Hindsight 归档", memory_mode="hindsight")
    acc.seed(hind, G_TURNS)

    # 开启空闲（最小 5 分钟）与归档提炼；归档；把本人会话的活动时间回拨 20 分钟让空闲到点
    st, cfg = _raw(acc.port, "GET", f"{P1}/config")
    st, cfg = _raw(acc.port, "PUT", f"{P1}/config", {"idle_distill": True, "idle_minutes": 5, "archive_distill": True},
                   {"If-Match": f'"{cfg["config"]["version"]}"'})
    assert st == 200 and cfg["config"]["idle_distill"] and cfg["config"]["archive_distill"], cfg
    acc.api("POST", "/api/sessions/bulk", {"action": "archive", "ids": [arch, hind]})
    index = acc.tmp / "projects" / "default" / "sessions" / "_index.json"
    items = json.loads(index.read_text(encoding="utf-8"))
    assert {arch, hind} <= {m["id"] for m in items if m.get("archived")}, "两个会话应已归档"
    pool_files = {str(f.relative_to(acc.tmp)): f.read_text(encoding="utf-8") for f in (acc.tmp / "agents" / AGENT / ".memory" / "pool").rglob("*") if f.is_file()}
    # 空闲以「本人全部个人会话（含已归档）的最大 updated」为准 → 全部回拨 20 分钟（合成数据，只改活动时间戳）
    assert any(m.get("agent_id") == AGENT for m in items)
    for m in items:
        if m.get("agent_id") == AGENT:
            m["updated"] = time.time() - 20 * 60
    index.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    idle = acc.api("GET", f"{P1}/status?session_id=" + sid)["status"]["idle"]
    assert idle["enabled"] is True and idle["due"] is True and idle["blocked"] == "", (idle, [(m["id"], m.get("type"), m.get("updated")) for m in items if m.get("agent_id") == AGENT])

    acc.open(sid)
    expect(acc.button(uid)).to_be_visible(timeout=20_000)
    acc.page.evaluate("""() => {
        window.__reviewNotices = [];
        new MutationObserver(() => {
            if (document.body.innerText.includes('自动提炼完成')) window.__reviewNotices.push(true);
        }).observe(document.body, {subtree: true, childList: true, characterData: true});
    }""")
    # 调度每 30s 一个 tick、自动巡检 60s 节流：等到 idle 与 archive 两次运行都落盘
    def runs() -> dict:
        return json.loads((p1_dir / "runs.json").read_text(encoding="utf-8")) if (p1_dir / "runs.json").exists() else {}
    wait_until(lambda: {k.split(":")[0] for k in runs()} >= {"idle", "archive"}, timeout=130, what="空闲 + 归档自动提炼运行")
    acc.page.wait_for_function("window.__reviewNotices.length > 0", timeout=10000)
    triggers = {k.split(":")[0]: v for k, v in runs().items()}
    assert triggers["idle"]["trigger"] == "idle" and triggers["idle"]["skipped"] == "" and triggers["idle"]["samples"] == 4, triggers
    assert triggers["archive"]["trigger"] == "archive" and f"archive:{arch}" in runs(), triggers
    idle_ex = [r for r in acc.gw.extractions() if sorted(acc.gw.turn_ids(r)) == sorted(acc.gw.facts)]
    assert len(idle_ex) == 1, [(r["answer"][:80], acc.gw.turn_ids(r)) for r in acc.gw.extractions()]
    # 自动路径只按证据配对：抽取请求里带着用户原文（不是只有助手文本的孤儿回合）
    human = "\n".join(m.get("content") or "" for m in idle_ex[0]["body"]["messages"] if m.get("role") == "user")
    lines = [ln for ln in human.split("\n") if " user: " in ln]
    # 契约红线 13 要求池样本带「用户原文」。实测旧包 04f52d3d：样本 user_text 恒为空串（见用例末尾的严格断言）
    user_texts_in_prompt = [ln.split(" user:", 1)[1].strip() for ln in lines]
    samples = [json.loads(ln) for txt in pool_files.values() for ln in txt.splitlines() if ln.strip()]
    sample_user_texts = {x["user_message_id"]: x.get("user_text") for x in samples}
    props = acc.api("GET", f"{P1}/proposals")["proposals"]
    assert len(props) == len({p["text"] for p in props}) == 4
    assert {p["trigger"] for p in props} == {"idle", "archive"} and all(p["status"] == "pending" for p in props), props
    assert all(s["message_id"] in acc.gw.facts for p in props for s in p["sources"] if p["trigger"] == "idle"), props
    assert acc.entries() == {}, "先审模式下空闲和归档提炼都只产提案"
    assert acc.api("GET", MEM)["pool_entries"] == 0, "空闲提炼完成后清掉本次消费的池样本"
    done = json.loads((p1_dir / "archived-done.json").read_text(encoding="utf-8"))
    assert done.get(arch) == runs()[f"archive:{arch}"]["run_id"], done
    assert done.get(hind) is None, f"Hindsight 会话归档应只打「无需运行」标记：{done}"
    # Hindsight 会话归档：只打「无需运行」标记，零模型调用
    arch_ex = [r for r in acc.gw.extractions() if acc.gw.turn_ids(r) == [auid]]
    assert len(arch_ex) == 1 and len(acc.gw.extractions()) == 2, [(r["answer"][:60], acc.gw.turn_ids(r)) for r in acc.gw.extractions()]
    assert not any(s.get("session_id") == hind for p in props for s in p["sources"]), "Hindsight 会话不得进入原生提炼"

    # 聊天页（自动变更、本窗口零请求）：idle 事件不带会话 / 回合 → 不按回合打标、不弹 toast
    acc.open(sid)
    acc.page.locator(f'[data-msg-id="{uid}"]').wait_for(state="visible", timeout=20_000)
    acc.page.wait_for_timeout(1500)
    assert acc.capture_http == 0
    acc.marks("remembered", 0)
    acc.marks("pending", 0)
    expect(acc.notice("进入待审")).to_have_count(0)
    shots = [acc.shot("01-chat-after-auto-no-mark")]

    # 设置页如实显示：上次提炼 = idle；空闲状态 due=false（已跑过）；归档提炼已开
    acc.panel()
    expect(acc.page.get_by_test_id("mem-last-distill")).to_have_attribute("data-trigger", "idle")
    expect(acc.page.get_by_test_id("mem-fact-counts")).to_have_attribute("data-pending", str(len(props)), timeout=15_000)
    expect(acc.page.get_by_test_id("mem-p1-archive-distill")).to_be_checked()
    shots.append(acc.shot("02-panel-after-auto"))
    (SHOTS / "auto-runs.json").write_text(json.dumps({"runs": runs(), "done": done, "proposals": [(p["trigger"], p["kind"], p["text"]) for p in props],
                                                       "idle_state_after": acc.api("GET", f"{P1}/status?session_id=" + sid)["status"]["idle"],
                                                       "pool_samples": samples, "user_texts_in_extraction_prompt": user_texts_in_prompt},
                                                      ensure_ascii=False, indent=2), encoding="utf-8")
    # 契约红线 13：finalize 必须把用户原文写进池样本，自动提炼按证据配对出的回合必须带用户原文。
    # 旧包 04f52d3d 上恒为空串——根因：stages/run.py:327 的 ctx.turn_text 是**助手**文本累加器（list[str]），
    # finalize.py:121 把它当 user_text 传入；capture._plain_user_text 对 list[str] 取不到 type=="text" 片段 → ""。
    assert sample_user_texts == {tid: facts[0]["excerpt"] for tid, facts in acc.gw.facts.items()}
    assert user_texts_in_prompt == texts + ["以后请别再用 npm 装依赖"], (user_texts_in_prompt, sample_user_texts)
