"""Packaged-UI e2e 共用夹具：agent13 QA space（P06 / P08 / P09 / P13 补缺）。

本文件不是用例集，只提供夹具与断言工具；用例在
``test_packaged_ui_a13_space_*.py``。全部沿用 test_packaged_ui_tasks_overview
的隔离模型（隔离 HOME + 临时 GINNO_HOME + 假模型，零外部请求），在其上加三样：

* **模型输入台账**：``GINNO_FAKE_LLM_LOG`` 把 sidecar 进程内每一次模型请求的
  全部消息原文落到 jsonl——「模型输入里有没有某段文本」以台账为证，不看模型自述；
* **路由剧本**：``GINNO_FAKE_LLM_SCRIPTS`` 只放 ``when`` 路由条目，按用户消息里的
  针词（needle）返回预设回复——一次 sidecar 里并行多个会话各自拿到确定的回帖正文；
* **原始 WS 客户端**：从浏览器页面里开一条到 ``/api/ws/sessions/{sid}`` 的真实
  WebSocket 驱动个人会话 turn（不经 UI 的新建会话流），等 message.end / error 终态。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_tasks_overview import _require_runtime  # noqa: F401  (re-export)


def _api(port: int, method: str, path: str, body: dict | None = None, *, timeout: float = 60.0):
    """同 harness._api，但超时放宽到 60s：``/deliver`` 会同步等成员 turn 起跑
    （ack 窗口），10s 的默认值会在慢机器上把已成功的投递误报成超时。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode()) if r.status != 204 else {}

BUILD_INFO = harness._REPO / "dist" / "ginno-runtime" / "_internal" / "build-info.json"
EVIDENCE_ROOT = Path(__file__).resolve().parents[2] / "dist" / "a13-space-evidence"

_BASE_SETTINGS = dict(harness._settings())


def settings(lang: str = "en") -> dict:
    return {**_BASE_SETTINGS, "language": lang}


def spawn(tmp_path: Path, *, lang: str = "en", routed: dict[str, str] | None = None):
    """起隔离 sidecar。``routed``：{针词: 回复正文}，写成 when 路由剧本。

    返回 ``(sidecar, log_path)``；log_path 是模型输入台账（每次请求一行）。
    """
    import _isolated_sidecar as iso

    scripts = []
    for needle, body in (routed or {}).items():
        if isinstance(body, dict):  # 带工具调用的路由条目：{"content": ..., "tool_calls": [{name, args}]}
            scripts.append({"when": needle, **body})
        else:
            scripts.append({"when": needle, "content": body})
    log_path = tmp_path / "fake-llm-requests.jsonl"
    extra = {
        "GINNO_FAKE_LLM": "1",
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps(scripts, ensure_ascii=False),
        "GINNO_FAKE_LLM_LOG": str(log_path),
    }
    (tmp_path / "settings.json").write_text(json.dumps(settings(lang)), encoding="utf-8")
    sidecar = iso.spawn_isolated(
        tmp_path, str(harness.RUNTIME_BIN), port=iso.free_port(), extra_env=extra,
        err_log=tmp_path / "sidecar-stderr.log",
    )
    sidecar.wait_health()
    return sidecar, log_path


def build_fingerprint(port: int) -> str:
    return str(_api(port, "GET", "/api/health")["build"]["fingerprint"])


# ---- 模型输入台账 ----------------------------------------------------------- #

def read_requests(log_path: Path) -> list[dict]:
    """台账全部行；每行 {pid, messages:[{type, content}]}。文件不存在 = 尚无请求。"""
    if not log_path.exists():
        return []
    rows = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def wait_requests(log_path: Path, needle: str, *, at_least: int = 1, timeout: float = 60.0) -> list[dict]:
    """轮询到「至少 at_least 条请求的 human 消息含 needle」。超时附台账摘要。"""
    deadline = time.monotonic() + timeout
    rows: list[dict] = []
    while time.monotonic() < deadline:
        rows = [r for r in read_requests(log_path) if any(needle in m["content"] for m in r["messages"])]
        if len(rows) >= at_least:
            return rows
        time.sleep(0.3)
    raise AssertionError(
        f"model input ledger has {len(rows)} request(s) mentioning {needle!r} (need {at_least}); "
        f"ledger rows={len(read_requests(log_path))}")


def request_text(row: dict) -> str:
    return "\n".join(m["content"] for m in row["messages"])


# ---- 会话 / 团队 / 记忆 ------------------------------------------------------ #

def create_session(port: int, *, agent_id: str, slug: str = "default", workspace: str,
                   title: str, body_extra: dict | None = None) -> str:
    body = {"project_slug": slug, "workspace": workspace, "agent_id": agent_id, "title": title}
    body.update(body_extra or {})
    return _api(port, "POST", "/api/sessions", body)["id"]


def create_team(port: str, name: str, *, slug: str = "default", mode: str = "mention") -> dict:
    created = _api(port, "POST", "/api/teams", {"name": name, "project_slug": slug, "mode": mode})
    assert created["ok"], created
    return created["team"]


def chat_turn(page, port: int, session_id: str, text: str, *, timeout_ms: int = 90_000) -> list[str]:
    """用真实 WS 驱动一条个人会话 turn；返回收到的事件名序列（以终态事件收尾）。

    页面须先停在同源 URL 上（about:blank 的 null origin 会被 WS 握手拒绝）。"""
    if not page.url.startswith(f"http://127.0.0.1:{port}/"):
        page.goto(f"http://127.0.0.1:{port}/404-chat-turn", wait_until="load")
    return page.evaluate(
        """async ([url, text, timeout]) => {
          const events = [];
          const ws = new WebSocket(url);
          let finished = false;
          const finish = () => {
            if (finished) { return; }
            finished = true;
            try { ws.close(); } catch (err) { /* already closed */ }
            resolve(events);
          };
          let resolve;
          const promise = new Promise((r) => { resolve = r; });
          ws.onopen = () => ws.send(JSON.stringify({ type: "invoke", message: text }));
          ws.onmessage = (e) => {
            let ev = null;
            try { ev = JSON.parse(e.data); } catch (err) { ev = null; }
            if (!ev) { return; }
            events.push(ev.event);
            if (ev.event === "message.end" || ev.event === "error") { finish(); }
          };
          ws.onerror = () => { events.push("ws_error"); finish(); };
          setTimeout(finish, timeout);
          return await promise;
        }""",
        [f"ws://127.0.0.1:{port}/api/ws/sessions/{session_id}", text, timeout_ms],
    )


def memory_usage(port: int, session_id: str) -> dict:
    return _api(port, "GET", f"/api/sessions/{session_id}/memory-usage")


def topic(port: int, team_id: str, topic_id: str) -> dict:
    return next(tp for tp in _api(port, "GET", f"/api/teams/{team_id}/topics")["topics"]
                if tp["topic_id"] == topic_id)


def deliveries(port: int, team_id: str, topic_id: str) -> list[dict]:
    return _api(port, "GET", f"/api/teams/{team_id}/topics/{topic_id}/deliveries")["deliveries"]


def wait_delivery_settled(port: int, team_id: str, topic_id: str, *, timeout: float = 60.0) -> list[dict]:
    """等该话题的回执离开 pending/queued，且台账行数稳定（回帖落账在 finalize 之后）。"""
    deadline = time.monotonic() + timeout
    rows: list[dict] = []
    while time.monotonic() < deadline:
        rows = deliveries(port, team_id, topic_id)
        if rows and all(r["state"] not in ("pending", "queued") for r in rows):
            return rows
        time.sleep(0.3)
    raise AssertionError(f"deliveries did not settle: {rows}")


def http_raw(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def history_messages(port: int, session_id: str) -> list[dict]:
    """公共流 history 里的消息行（原始形状，供按 id / ginno_team_reply 断言）。"""
    data = _api(port, "GET", f"/api/sessions/{session_id}/history")
    msgs = data.get("messages") if isinstance(data, dict) else None
    assert isinstance(msgs, list), f"unexpected history shape: {str(data)[:200]}"
    return msgs


# ---- 显示验收工具 ----------------------------------------------------------- #

VIEWPORTS = {"desktop": (1280, 800), "narrow": (390, 844)}


def new_page(pw, *, width: int, height: int, locale: str, theme: str, zoom: float = 1.0):
    """独立 context：CSS 视口 = 物理视口 ÷ zoom、DPR × zoom（放大 = 等效 CSS 视口缩小）。"""
    browser = pw.chromium.launch()
    ctx = browser.new_context(viewport={"width": round(width / zoom), "height": round(height / zoom)},
                              locale=locale, device_scale_factor=2 * zoom, color_scheme=theme)
    ctx.add_init_script(
        f"window.localStorage.setItem('ginno.language', {json.dumps(locale)});"
        f"window.localStorage.setItem('ginno-theme', {json.dumps(theme)});")
    return browser, ctx.new_page()


def no_horizontal_overflow(page, label: str) -> None:
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"{label}: 横向溢出 {overflow}px"


def in_viewport(loc, label: str) -> None:
    loc.scroll_into_view_if_needed()
    bb = loc.bounding_box()
    vw = loc.page.evaluate("window.innerWidth")
    vh = loc.page.evaluate("window.innerHeight")
    assert bb, f"{label}: 元素无几何边界"
    assert bb["x"] >= -1 and bb["x"] + bb["width"] <= vw + 1, f"{label}: 水平越界 {bb} / vw={vw}"
    assert bb["y"] >= -1 and bb["y"] + bb["height"] <= vh + 1, f"{label}: 垂直越界 {bb} / vh={vh}"


def evidence_dir(case_id: str) -> Path:
    """某条用例的证据目录（截图 + json 实测表）；不存在则建。"""
    out = EVIDENCE_ROOT / case_id
    out.mkdir(parents=True, exist_ok=True)
    return out


def save_evidence(case_id: str, name: str, payload: dict) -> Path:
    out = EVIDENCE_ROOT / case_id
    out.mkdir(parents=True, exist_ok=True)
    path = out / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def open_team(page, port: int, name: str) -> None:
    page.goto(f"http://127.0.0.1:{port}/team")
    _switch_team(page, name)


def _switch_team(page, name: str) -> None:
    """从团队列表选中目标团队。<640px 视口列表是收起的抽屉（默认不可见）：先用
    顶栏开关打开再点行；选中后抽屉自动收起。桌面视口列表常驻，行为不变。"""
    rows = page.locator('#ginno-team-list [role="button"]').filter(has_text=name)
    page.locator('[data-testid="team-teams-aside"], aside [role="button"]').first.wait_for(
        state="attached", timeout=20_000)
    opened = False
    if not rows.first.is_visible():
        page.get_by_test_id("team-teams-toggle").click()
        opened = True
    rows.first.wait_for(timeout=20_000)
    current = page.locator('#ginno-team-list [aria-current="true"][role="button"]')
    # 抽屉是我们打开的就一定点一次行：选中即收起（即使目标就是当前团队）。
    if opened or current.count() == 0 or name not in (current.first.text_content() or ""):
        rows.first.click()
    # 选中后以右栏顶栏的团队名为准（抽屉模式下行会随抽屉收起而不可见）。
    deadline = time.time() + 20
    while time.time() < deadline and team_header_name(page) != name:
        page.wait_for_timeout(100)
    assert team_header_name(page) == name, team_header_name(page)


def switch_team(page, name: str) -> None:
    _switch_team(page, name)


def team_header_name(page) -> str:
    """右栏顶栏的团队名（data-testid；旧包没有时回落到 h-12 顶栏里的 font-semibold 文本）。"""
    named = page.locator('[data-testid="team-name"]')
    if named.count():
        return named.first.inner_text().strip()
    return page.locator("div.h-12 span.font-semibold").first.inner_text().strip()


def topic_tab(page, title: str):
    """话题条上的 tab（按 title 属性定位：tab 的可访问名随语言/状态后缀变化）。"""
    return page.locator(f'[role="tab"][title={json.dumps(title, ensure_ascii=False)}]')


def select_topic(page, title: str) -> None:
    from playwright.sync_api import expect

    topic_tab(page, title).click()
    expect(topic_tab(page, title)).to_have_attribute("aria-selected", "true")


def send_in_topic(page, member: dict, text: str, *, session_id: str) -> None:
    """在当前话题的公共流里经 @ 菜单点名成员并发送（真实 UI 路径）。"""
    ta = page.locator(f'[data-chat-session="{session_id}"] textarea:visible')
    ta.click()
    ta.press_sequentially("@")
    page.locator('[role="option"]').filter(
        has_text=f"#{member['instance_id'][-4:]}").first.click()
    ta.click()
    ta.press_sequentially(text, delay=2)
    ta.press("Enter")
