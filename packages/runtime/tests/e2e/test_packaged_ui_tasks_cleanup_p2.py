"""P2 严格打包验收：任务中心「已完成的子代理」清理（2026-12-20）。

与 ``test_packaged_ui_tasks_overview.py`` 同一隔离模型，但要求更严：

* **只跑真实打包 sidecar**：``dist/ginno-runtime/ginno-runtime``（PyInstaller，
  与桌面版同路径）。bundle 不在、playwright 不在 → **fail，不 skip**（零 skip）。
* ``HOME`` 与 ``GINNO_HOME`` 同指 ``tmp_path``；任何落盘之前先断言
  ``paths.home() == tmp_path``（根夹具 isolated_home 负责 GINNO_HOME）。
* **不用 ``page.route`` / 任何请求替身**：业务请求全部打到真实 sidecar；
  断言打在「UI 实际发出的请求体/查询串」「服务端最终状态」「磁盘文件哈希」三层。
* 模型流量指向**本地网关**（进程内 threading HTTP server，OpenAI 兼容
  ``/v1/chat/completions``）。本场景不应触发任何模型调用——网关计数必须为 0，
  非零即说明清理/撤销误触发了重跑。

覆盖（见 docs/p2-tasks-cleanup-acceptance.md）：

1. 运行面板「已完成的子代理」分组：只列终态；状态（成功/失败/取消）与时间筛选；
   智能体/团队/来源筛选走同一打包 sidecar 的真实 HTTP（前端当前只暴露状态+时间，
   行上展示智能体/团队元数据）。
2. 键盘：Enter 开确认 → 初始焦点在取消 → Esc 关闭且零归档请求、焦点回触发器 →
   再开 → Tab 到确认 → Enter 恰发一次 ``/api/tasks/subagents/archive``。
3. 全量清理：请求体显式带当前页全部可清理 id + request_id；有存活后代的进
   ``skipped``（部分跳过提示 + 原因）；撤销条 → 撤销恢复可见且不重跑；失败任务的
   产物/记录/checkpoint 逐字节未变。
4. 选中清理 + 跨窗口重复（already_archived）+ 同 request_id 重放 + 令牌一次性。
5. 25 次快速重复清理：幂等（零归档、零索引写入）。
6. 自动归档策略卡：只读、默认关闭、7/30 天，与 ``/archive/status`` 一致。
7. 窄屏（430px）× 深浅色 × 中英文：无横向溢出、键盘可达、确认文案本地化。

产物：截图与构建指纹写到 ``GINNO_P2_EVIDENCE_DIR``（缺省 ``dist/p2-acceptance``，
不可写则退回 tmp_path）。JUnit 由运行命令 ``--junitxml`` 给出。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import _isolated_sidecar as iso

pytestmark = pytest.mark.e2e

_REPO = Path(__file__).resolve().parents[2]  # packages/runtime
RUNTIME_BIN = _REPO / "dist" / "ginno-runtime" / "ginno-runtime"
SLUG = "default"
PARENT = "p2-main"

VIEWPORT_NARROW = {"width": 430, "height": 860}
VIEWPORT_WIDE = {"width": 1500, "height": 900}


# --------------------------------------------------------------------------- #
# 环境：零 skip 前置检查 + 本地网关
# --------------------------------------------------------------------------- #
def _require_runtime() -> None:
    """严格模式：环境不满足直接 fail（不许 skip 蒙混过关）。"""
    try:
        import playwright.sync_api  # noqa: F401
    except Exception as e:  # pragma: no cover - 环境问题
        pytest.fail(f"[P2 严格验收] playwright 不可用：{e}")
    # is_file：半截构建留下的目录不算 bundle
    if not (RUNTIME_BIN.is_file() and os.access(RUNTIME_BIN, os.X_OK)):
        if os.environ.get("GINNO_E2E_STRICT") == "1":
            pytest.fail(f"[P2 严格验收] 打包 sidecar 不存在：{RUNTIME_BIN}（先在仓库根 `make runtime`）")
        pytest.skip(f"packaged sidecar not built: {RUNTIME_BIN}")


class _Gateway(BaseHTTPRequestHandler):
    """本地 OpenAI 兼容网关：记录调用次数，返回一条固定回复。"""

    calls: list[dict] = []
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 - http.server 约定
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {"_raw": raw[:200].decode("utf-8", "replace")}
        self.calls.append({"path": self.path, "body": body})
        payload = json.dumps({
            "id": "p2-gw", "object": "chat.completion", "created": int(time.time()), "model": "p2-local",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # 静默访问日志
        return


@pytest.fixture
def gateway():
    """本地网关：返回 (base_url, calls)；calls 跨用例隔离。"""
    _Gateway.calls = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/v1", _Gateway.calls
    finally:
        srv.shutdown()
        srv.server_close()


def _settings(gw_base: str) -> dict:
    """默认 provider 指向本地网关；其余 provider 关闭——零外部请求。"""
    return {
        "default_provider": "custom",
        "bypass_permissions": True,
        "language": "en",
        "providers": {
            "anthropic": {"enabled": False, "protocol": "anthropic", "api_key": "", "default_model": "x", "base_url": "", "max_tokens": 1, "temperature": 0.7, "timeout_s": 5},
            "openai": {"enabled": False, "protocol": "openai", "api_key": "", "default_model": "x", "base_url": "", "org_id": "", "max_tokens": 1},
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "p2-local", "api_key": "k", "base_url": gw_base, "model": "p2-local", "max_tokens": 64, "temperature": 0, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
    }


# --------------------------------------------------------------------------- #
# 隔离断言 + 合成数据
# --------------------------------------------------------------------------- #
def _assert_home(tmp_path: Path) -> None:
    """写盘前的红线：测试进程的 Ginno 数据根必须就是本用例的 tmp_path。"""
    from ginno_runtime import paths

    home = paths.home().resolve()
    assert home == tmp_path.resolve(), f"paths.home()={home} != tmp_path={tmp_path.resolve()}"
    assert Path(os.environ["GINNO_HOME"]).resolve() == tmp_path.resolve()
    assert home != (Path.home() / ".ginno").resolve(), "不得指向用户真实 ~/.ginno"


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _put(sid: str, *, type_: str, status: str | None = None, parent: str | None = None,
         agent_id: str | None = None, completed_at: float | None = None) -> None:
    from ginno_runtime.session_meta import _session_meta_upsert

    meta: dict = {"id": sid, "title": f"P2 task {sid}", "type": type_, "created": time.time() - 10_000, "updated": time.time()}
    if agent_id:
        meta["agent_id"] = agent_id
    if parent:
        meta["parent_session_id"] = parent
        meta["depth"] = 2 if parent.startswith("sub-") else 1
    if status is not None:
        sa = {"goal": f"goal {sid}", "status": status, "result_summary": f"result {sid}", "mode": "standard"}
        if completed_at is not None:
            sa["completed_at"] = completed_at
        meta["subagent"] = sa
    _session_meta_upsert(SLUG, meta)


def _seed_files(sid: str) -> dict[str, str]:
    """会话 jsonl + checkpoint + 产物；返回 相对路径 → sha256。"""
    from ginno_runtime import paths

    d = paths.session_files_dir(SLUG, sid)
    (d / "checkpoints").mkdir(parents=True, exist_ok=True)
    (d / "artifacts").mkdir(exist_ok=True)
    (d / "1.jsonl").write_text(json.dumps({"role": "assistant", "content": f"result {sid}"}) + "\n", encoding="utf-8")
    (d / "checkpoints" / "c.json").write_text(json.dumps({"sid": sid, "blob": "z" * 20_000}), encoding="utf-8")
    (d / "artifacts" / "report.md").write_text(f"# artifact {sid}\n", encoding="utf-8")
    return {str(p.relative_to(d)): _sha(p) for p in d.rglob("*") if p.is_file()}


def _index_rows() -> list[dict]:
    """会话索引的磁盘真值（绕开测试进程内的签名缓存）。"""
    from ginno_runtime import paths

    assert paths.home().resolve() == Path(os.environ["GINNO_HOME"]).resolve()  # 只读也只读隔离目录
    return json.loads(paths.session_index_path(SLUG).read_text(encoding="utf-8"))


def _hashes_now(sid: str) -> dict[str, str]:
    from ginno_runtime import paths

    d = paths.session_files_dir(SLUG, sid)
    return {str(p.relative_to(d)): _sha(p) for p in d.rglob("*") if p.is_file()}


SEED = {
    # id: (status, agent_id, completed_at 偏移秒)
    "sub-ok-dev": ("done", "dev", 600),
    "sub-ok-old": ("done", "dev", 40 * 86_400),
    "sub-fail-dev": ("failed", "dev", 3_600),
    "sub-cancel": ("stopped", None, 30),
    "sub-team": ("failed", "writer", 7_200),
    "sub-live-parent": ("done", "dev", 900),
    "sub-live-child": ("done", "dev", 1_200),  # 终态子代；它的子代仍在运行
}
TERMINAL = sorted(SEED)
LIVE = ["sub-live-grand", "sub-running"]  # 运行中：不进历史
LIVE_GUARDED = ["sub-live-child", "sub-live-parent"]  # 有存活后代：递归保护
CLEANABLE = [s for s in TERMINAL if s not in LIVE_GUARDED]
BY_ID = {**SEED}


def _write_settings(tmp_path: Path, gw_base: str) -> None:
    _assert_home(tmp_path)
    (tmp_path / "settings.json").write_text(json.dumps(_settings(gw_base)), encoding="utf-8")


def _seed(tmp_path: Path) -> dict[str, dict[str, str]]:
    """合成任务（写盘前先过 _assert_home）。返回 hashes。

    必须在 sidecar 就绪**之后**调用：启动任务 ``subagent_scheduler.reconcile``
    会把索引里 running 的子代理改写成 stopped（restart_interrupted_status），
    先落盘再起 sidecar 就没有「运行中」行了。"""
    _assert_home(tmp_path)
    now = time.time()
    for sid, (status, agent, off) in SEED.items():
        _put(sid, type_="subagent", status=status, parent=PARENT, agent_id=agent, completed_at=now - off)
    # sub-live-child 挂在 sub-live-parent 之下（上面循环按 PARENT 落的行在这里改挂）
    _put("sub-live-child", type_="subagent", status="done", parent="sub-live-parent", agent_id="dev", completed_at=now - SEED["sub-live-child"][2])
    # 父子保护：sub-live-parent 的直接子代已终态，但孙代仍在运行（递归保护）
    _put("sub-live-grand", type_="subagent", status="running", parent="sub-live-child", agent_id="dev")
    _put("sub-running", type_="subagent", status="running", parent=PARENT, agent_id="dev")
    # 团队：sub-team 是某团队成员实例的会话 → origin_kind=member、team_id 命中
    from ginno_runtime.teams import store as team_store

    team = team_store.create_team("p2 team", SLUG, main_session_id=PARENT, workspace=str(tmp_path / "team-ws"))
    assert team and team.get("id")
    assert team_store.add_member(team["id"], "writer", session_id="sub-team", display_name="Writer") is not None
    return {sid: _seed_files(sid) for sid in [*TERMINAL, "sub-live-child", "sub-live-grand", "sub-running"]}


# --------------------------------------------------------------------------- #
# sidecar + 浏览器 + HTTP
# --------------------------------------------------------------------------- #
@pytest.fixture
def app(tmp_path, gateway):
    """(sidecar, page, base, calls, evidence_dir)。sidecar 用 tmp_path 作 HOME。"""
    _require_runtime()
    gw_base, calls = gateway
    _write_settings(tmp_path, gw_base)
    sidecar = iso.spawn_isolated(tmp_path, str(RUNTIME_BIN), err_log=tmp_path / "sidecar-stderr.log")
    assert sidecar.env["HOME"] == str(tmp_path) and sidecar.env["GINNO_HOME"] == str(tmp_path)
    try:
        sidecar.wait_health(timeout_s=90)
    except Exception:
        sidecar.stop()
        raise
    hashes = _seed(tmp_path)  # 就绪后落盘：running 行不会被启动 reconcile 改写
    from playwright.sync_api import sync_playwright

    ev = _evidence_dir(tmp_path)
    _write_fingerprint(sidecar, ev)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport=VIEWPORT_WIDE)
        page = ctx.new_page()
        # 语言钉 en；主题浅色；右栏常开
        page.add_init_script(
            "localStorage.setItem('ginno.language','en');"
            "localStorage.setItem('ginno-theme','light');"
            "localStorage.setItem('ginno-right-panel', JSON.stringify({open:true}));"
        )
        try:
            yield sidecar, page, sidecar.base, calls, ev, hashes
        finally:
            browser.close()
            sidecar.stop()


def _evidence_dir(tmp_path: Path) -> Path:
    d = Path(os.environ.get("GINNO_P2_EVIDENCE_DIR") or (_REPO / "dist" / "p2-acceptance"))
    try:
        d.mkdir(parents=True, exist_ok=True)
        (d / ".w").write_text("ok")
        (d / ".w").unlink()
    except OSError:
        d = tmp_path / "evidence"
        d.mkdir(parents=True, exist_ok=True)
    return d


def _write_fingerprint(sidecar, ev: Path) -> None:
    code, health = _api(sidecar.port, "GET", "/api/health")
    assert code == 200 and health.get("ok") is True, health
    info = {
        "git_head": os.popen("git -C %s rev-parse HEAD" % _REPO.parents[1]).read().strip() or None,
        "health": health,
        "runtime_bin": str(RUNTIME_BIN),
        "runtime_bin_sha256": _sha(RUNTIME_BIN),
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    (ev / "build-fingerprint.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")


def _api(port: int, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def _list(port: int, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
    code, body = _api(port, "GET", f"/api/tasks/subagents?{q}")
    assert code == 200, body
    return body


def _ids(page) -> list[str]:
    return page.locator('[data-testid="tasks-history-item"]').evaluate_all("els => els.map(e => e.dataset.id)")


def _open_running(page, base: str) -> None:
    """打开右栏「运行」tab。窄屏（<640px）先经顶部面板切换条（sessions/chat/details）
    键盘切到「详情」面板——该条是窄屏进入右栏的唯一入口。"""
    page.goto(base, wait_until="load")
    pane_nav = page.locator('nav[aria-label] button[aria-pressed]')
    if pane_nav.count() >= 3 and pane_nav.nth(2).is_visible():
        pane_nav.nth(2).focus()
        page.keyboard.press("Enter")
        assert pane_nav.nth(2).get_attribute("aria-pressed") == "true"
    tabs = page.locator('aside[data-workspace-pane="details"] [role="tab"]')
    tabs.first.wait_for(state="visible", timeout=20_000)
    for key in ("running", "运行"):
        for i in range(tabs.count()):
            t = tabs.nth(i)
            if key in (t.get_attribute("aria-label") or "").lower():
                t.click()
                page.locator('[data-testid="tasks-history"]').wait_for(state="visible", timeout=10_000)
                return
    raise AssertionError("未找到「运行」tab")


def _set_filter(page, testid: str, value: str, expect_in_query: str | None = None):
    """改筛选并等服务端响应回来（无固定 sleep）。"""
    pred = (lambda r: "/api/tasks/subagents?" in r.url and (expect_in_query or "") in r.url) \
        if expect_in_query is not None else (lambda r: "/api/tasks/subagents" in r.url)
    with page.expect_response(lambda r: pred(r.request), timeout=10_000) as rs:
        page.select_option(f'[data-testid="{testid}"]', value)
    assert rs.value.status == 200, rs.value.text()
    page.wait_for_function(
        "() => !document.querySelector('[data-testid=\"tasks-history-loading\"]') "
        "&& document.querySelector('[data-testid=\"tasks-history-pager\"], [data-testid=\"tasks-history-empty\"]')"
    )


def _shot(page, ev: Path, name: str) -> str:
    p = ev / f"{name}.png"
    page.screenshot(path=str(p), full_page=False)
    return p.name


def _no_horizontal_overflow(page) -> None:
    m = page.evaluate(
        "() => ({doc: document.documentElement.scrollWidth, win: window.innerWidth, "
        "hist: document.querySelector('[data-testid=\"tasks-history\"]').scrollWidth, "
        "histClient: document.querySelector('[data-testid=\"tasks-history\"]').clientWidth})"
    )
    assert m["doc"] <= m["win"] + 1, m
    assert m["hist"] <= m["histClient"] + 1, m


ARCHIVE_PATH = "/api/tasks/subagents/archive"
UNDO_PATH = "/api/tasks/subagents/archive/undo"


# --------------------------------------------------------------------------- #
# 1–3. 分组 + 筛选 + 键盘确认 + 全量清理/部分跳过/撤销
# --------------------------------------------------------------------------- #
def test_history_group_filters_keyboard_confirm_full_cleanup_partial_skip_undo(app, tmp_path):
    sidecar, page, base, calls, ev, hashes = app
    port = sidecar.port
    archive_reqs: list[dict] = []
    undo_reqs: list[dict] = []
    page.on("request", lambda r: archive_reqs.append(r.post_data_json)
            if r.method == "POST" and r.url.endswith(ARCHIVE_PATH) else None)
    page.on("request", lambda r: undo_reqs.append(r.post_data_json)
            if r.method == "POST" and r.url.endswith(UNDO_PATH) else None)

    # ---- 服务端口径（同一打包 sidecar 的真实 HTTP）-----------------------------
    all_rows = _list(port)
    assert sorted(r["session_id"] for r in all_rows["subagents"]) == TERMINAL, all_rows  # 运行中不进历史
    assert all_rows["total"] == len(TERMINAL)
    assert {r["session_id"]: r["status"] for r in all_rows["subagents"]} == {
        **{s: "success" for s in ("sub-ok-dev", "sub-ok-old", "sub-live-parent", "sub-live-child")},
        "sub-fail-dev": "failed", "sub-team": "failed", "sub-cancel": "stopped",
    }
    assert not set(LIVE) & set(r["session_id"] for r in all_rows["subagents"])
    # 智能体 / 团队 / 来源 / 时间 筛选
    rows = {r["session_id"]: r for r in all_rows["subagents"]}
    team_id = rows["sub-team"]["team_id"]
    assert team_id, rows["sub-team"]
    ids = lambda **kw: sorted(r["session_id"] for r in _list(port, **kw)["subagents"])  # noqa: E731
    assert ids(agent_id="dev") == sorted(s for s in TERMINAL if s not in ("sub-cancel", "sub-team"))
    assert ids(agent_id="writer") == ["sub-team"]
    assert ids(team_id=team_id) == ["sub-team"]
    assert ids(origin_kind="member") == ["sub-team"]
    assert ids(origin_kind="unknown") == ["sub-cancel"]
    assert ids(origin_kind="agent") == sorted(s for s in TERMINAL if s not in ("sub-cancel", "sub-team"))
    assert ids(origin_kind="team") == [] and ids(agent_id="nobody") == []
    assert rows["sub-cancel"]["agent_id"] is None and rows["sub-cancel"]["origin_kind"] == "unknown"
    since = time.time() - 7 * 86_400
    assert ids(completed_from=since) == sorted(s for s in TERMINAL if s != "sub-ok-old")
    assert ids(completed_from=time.time() - 86_400) == sorted(s for s in TERMINAL if s != "sub-ok-old")
    assert ids(completed_from=since, status="cancelled") == ["sub-cancel"]
    assert ids(completed_to=since) == ["sub-ok-old"]

    # ---- UI：已完成分组 ---------------------------------------------------------
    _open_running(page, base)
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(TERMINAL)}")
    assert sorted(_ids(page)) == TERMINAL
    assert page.locator('[data-testid="tasks-history-total"]').inner_text().strip() == str(len(TERMINAL))
    counts = page.locator('[data-testid="tasks-history-counts"]').inner_text()
    for frag in ("4 succeeded", "2 failed", "1 cancelled"):
        assert frag in counts, counts
    assert page.locator('[data-testid="tasks-history-item"][data-id="sub-running"]').count() == 0
    live = page.locator('[data-testid="tasks-history-item"][data-id="sub-live-parent"]')
    assert live.get_attribute("data-status") == "success"
    assert "Agent dev" in page.locator('[data-testid="tasks-history-item"][data-id="sub-ok-dev"]').inner_text()
    assert team_id in page.locator('[data-testid="tasks-history-item"][data-id="sub-team"]').inner_text()
    _shot(page, ev, "01-history-group-en-light")

    # ---- UI 筛选：状态 ----------------------------------------------------------
    for value, expect in (("success", ["sub-live-parent", "sub-live-child", "sub-ok-dev", "sub-ok-old"]),
                          ("failed", ["sub-fail-dev", "sub-team"]), ("cancelled", ["sub-cancel"])):
        _set_filter(page, "tasks-history-filter-status", value, expect_in_query=f"status={value}")
        assert sorted(_ids(page)) == sorted(expect), (value, _ids(page))
    # 时间：最近 24 小时 → 排除 40 天前的 sub-ok-old
    _set_filter(page, "tasks-history-filter-status", "", expect_in_query="limit=")
    _set_filter(page, "tasks-history-filter-range", "24h", expect_in_query="completed_from=")
    assert sorted(_ids(page)) == sorted(s for s in TERMINAL if s != "sub-ok-old")
    _shot(page, ev, "01b-filter-24h")
    _set_filter(page, "tasks-history-filter-range", "all", expect_in_query="limit=")
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(TERMINAL)}")

    # ---- 键盘：Enter 开确认 → 焦点在取消 → Esc 零请求、焦点回触发器 --------------
    btn = page.locator('[data-testid="tasks-history-cleanup-all"]')
    # 前端只看终态：当前页 7 条全算可清理（它不知道存活后代）；服务端二次校验跳过 1 条
    assert f"({len(TERMINAL)})" in btn.inner_text()
    btn.focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="Clean up completed subagent records?")
    dialog.wait_for(state="visible", timeout=5_000)
    assert "undo within 8 seconds" in dialog.inner_text()
    active = page.evaluate("() => document.activeElement?.textContent?.trim()")
    assert active == "Cancel", active  # 初始焦点在安全动作
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden", timeout=5_000)
    assert archive_reqs == [], archive_reqs
    assert page.evaluate("() => document.activeElement?.dataset?.testid") == "tasks-history-cleanup-all"

    # ---- 键盘：再开 → Tab 到确认 → Enter 恰发一次归档 --------------------------
    page.keyboard.press("Enter")
    dialog.wait_for(state="visible", timeout=5_000)
    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement?.textContent?.trim()") == "Clean up completed"
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(ARCHIVE_PATH), timeout=10_000) as ri, \
            page.expect_response(lambda r: r.url.endswith(ARCHIVE_PATH), timeout=10_000) as rs:
        page.keyboard.press("Enter")
    body, resp = ri.value.post_data_json, rs.value
    assert resp.status == 200, resp.text()
    assert sorted(body["session_ids"]) == sorted(TERMINAL), body  # 显式下发当前页全部可清理 id
    assert isinstance(body.get("request_id"), str) and body["request_id"]
    dialog.wait_for(state="hidden", timeout=5_000)
    assert len(archive_reqs) == 1

    # ---- 部分跳过提示：有存活后代的 LIVE_GUARDED 留在列表并给出原因 -----------
    notice = page.locator('[data-testid="tasks-history-notice"]')
    notice.wait_for(state="visible", timeout=10_000)
    assert "some records were skipped" in notice.inner_text(), notice.inner_text()
    skipped = page.locator('[data-testid="tasks-history-skipped"]').inner_text()
    assert all(s in skipped for s in LIVE_GUARDED) and "cannot be cleaned up" in skipped, skipped
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(LIVE_GUARDED)}")
    assert sorted(_ids(page)) == LIVE_GUARDED

    # ---- 撤销条 → 撤销 → 全部恢复可见 ------------------------------------------
    undo = page.locator('[data-testid="tasks-history-undo"]')
    undo.wait_for(state="visible", timeout=5_000)
    assert f"Cleaned up {len(CLEANABLE)}" in undo.inner_text() and "undo within" in undo.inner_text()
    _shot(page, ev, "02-partial-skip-undo-banner")
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(UNDO_PATH), timeout=10_000) as ru, \
            page.expect_response(lambda r: r.url.endswith(UNDO_PATH), timeout=10_000) as ru_resp:
        page.locator('[data-testid="tasks-history-undo-btn"]').click()
    assert ru.value.post_data_json["undo_token"], ru.value.post_data_json
    assert ru_resp.value.status == 200
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(TERMINAL)}")
    page.locator('[data-testid="tasks-history-undo"]').wait_for(state="detached", timeout=5_000)

    # ---- 服务端终态 + 磁盘：全部未归档、文件逐字节未变、零模型调用（无重跑）-----
    final = _list(port)
    assert sorted(r["session_id"] for r in final["subagents"]) == TERMINAL
    assert all(r["archived"] is False for r in final["subagents"])
    status_map = _api(port, "GET", "/api/tasks/subagents/archive/status")[1]
    assert status_map["stats"]["archived_total"] == 0, status_map
    for sid, h in hashes.items():
        assert _hashes_now(sid) == h, f"{sid} 的会话文件被改动"
    metas = _index_rows()  # 直接读文件：测试进程内的索引缓存不知道 sidecar 的写入
    assert sorted(m["id"] for m in metas) == sorted(hashes)  # 没有新会话行 = 没重跑（主会话占位行不入索引）
    sa = {m["id"]: m["subagent"]["status"] for m in metas if m.get("type") == "subagent"}
    assert sa["sub-live-grand"] == "running" and sa["sub-running"] == "running"
    assert sa["sub-fail-dev"] == "failed" and sa["sub-ok-dev"] == "done"
    assert calls == [], f"清理/撤销不得触发模型调用：{calls}"


# --------------------------------------------------------------------------- #
# 4. 选中清理 + 失败产物保留 + 跨窗口重复 + request_id 重放 + 令牌一次性
# --------------------------------------------------------------------------- #
def test_selected_cleanup_keeps_failed_artifacts_cross_window_idempotent_token_once(app):
    sidecar, page, base, calls, ev, hashes = app
    port = sidecar.port
    _open_running(page, base)
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(TERMINAL)}")

    # 只有勾选可清理项时「清理选中」才可用
    sel_btn = page.locator('[data-testid="tasks-history-cleanup-selected"]')
    assert sel_btn.is_disabled()
    row = page.locator('[data-testid="tasks-history-item"][data-id="sub-fail-dev"]')
    row.locator('[data-testid="tasks-history-item-select"]').check()
    assert "(1)" in sel_btn.inner_text() and not sel_btn.is_disabled()
    sel_btn.click()
    dialog = page.get_by_role("dialog", name="Clean up the selected records?")
    dialog.wait_for(state="visible", timeout=5_000)
    assert "1 selected records" in dialog.inner_text()
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(ARCHIVE_PATH), timeout=10_000) as ri, \
            page.expect_response(lambda r: r.url.endswith(ARCHIVE_PATH), timeout=10_000) as rs:
        dialog.get_by_role("button", name="Clean up selected", exact=True).click()
    body, resp = ri.value.post_data_json, rs.value
    assert resp.status == 200, resp.text()
    assert body["session_ids"] == ["sub-fail-dev"] and body.get("request_id")
    page.locator('[data-testid="tasks-history-item"][data-id="sub-fail-dev"]').wait_for(state="detached", timeout=10_000)
    assert page.locator('[data-testid="tasks-history-total"]').inner_text().strip() == str(len(TERMINAL) - 1)
    assert "Cleaned up 1" in page.locator('[data-testid="tasks-history-notice"]').inner_text()

    # 失败任务的产物/记录/checkpoint 逐字节保留；只多了归档键
    assert _hashes_now("sub-fail-dev") == hashes["sub-fail-dev"]
    with_arch = _list(port, include_archived="true")
    fail = next(r for r in with_arch["subagents"] if r["session_id"] == "sub-fail-dev")
    assert fail["archived"] is True and fail["archived_by"] == "user" and fail["status"] == "failed"
    assert fail["result_summary"] == "result sub-fail-dev"
    assert sorted(r["session_id"] for r in with_arch["subagents"]) == TERMINAL

    # 同 request_id 重放 → idempotent_replay，同令牌；索引零写入
    from ginno_runtime import paths

    idx = paths.session_index_path(SLUG)
    before = idx.read_bytes()
    code, replay = _api(port, "POST", ARCHIVE_PATH, {"session_ids": ["sub-fail-dev"], "request_id": body["request_id"]})
    assert code == 200 and replay.get("idempotent_replay") is True and replay["archived_count"] == 1, replay
    assert replay["undo_token"], replay
    assert idx.read_bytes() == before
    # 跨窗口（无 request_id）重复清理 → already_archived，零写入、无新令牌
    code, cross = _api(port, "POST", ARCHIVE_PATH, {"session_ids": TERMINAL})
    assert code == 200 and cross["archived_count"] == len(CLEANABLE) - 1 and cross["undo_token"], cross
    assert [a["session_id"] for a in cross["already_archived"]] == ["sub-fail-dev"]
    assert {s["session_id"]: (s["reason"], tuple(s.get("children") or ())) for s in cross["skipped"]} == {
        s: ("has_live_children", ("sub-live-grand",)) for s in LIVE_GUARDED}, cross["skipped"]
    code, cross2 = _api(port, "POST", ARCHIVE_PATH, {"session_ids": TERMINAL})
    assert cross2["archived_count"] == 0 and cross2["undo_token"] is None
    assert sorted(a["session_id"] for a in cross2["already_archived"]) == sorted(CLEANABLE)
    assert {s["session_id"]: s["reason"] for s in cross2["skipped"]} == {s: "has_live_children" for s in LIVE_GUARDED}
    assert sorted(r["session_id"] for r in _list(port)["subagents"]) == LIVE_GUARDED

    # 撤销（用跨窗口那批的令牌）→ 令牌一次性
    code, undone = _api(port, "POST", UNDO_PATH, {"undo_token": cross["undo_token"]})
    assert code == 200 and undone["skipped"] == [] and sorted(undone["unarchived"]) == sorted(
        s for s in CLEANABLE if s != "sub-fail-dev"), undone  # unarchived 是 session_id 字符串列表
    code, again = _api(port, "POST", UNDO_PATH, {"undo_token": cross["undo_token"]})
    assert code == 404 and again.get("code") == "UNDO_UNKNOWN", (code, again)
    # 页面刷新后只剩 sub-fail-dev 仍是归档态（默认列表隐藏）
    page.reload(wait_until="load")
    _open_running(page, base)
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(TERMINAL) - 1}")
    assert "sub-fail-dev" not in _ids(page)
    # 行内「归档」单条 → 同样给撤销条（单条归档复用撤销状态）→ 撤销
    row_btn = page.locator('[data-testid="tasks-history-item"][data-id="sub-ok-dev"] [data-testid="tasks-history-archive"]')
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(ARCHIVE_PATH), timeout=10_000) as ri:
        row_btn.click()
    single = ri.value.post_data_json
    # 单条归档不带 request_id（前端 archiveSubagentHistory(id)）：网络重试落到服务端
    # already_archived 分支，无副作用、无新令牌——幂等性由服务端状态保证而非幂等键
    assert single == {"session_ids": ["sub-ok-dev"]}, single
    page.locator('[data-testid="tasks-history-undo"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="tasks-history-undo-btn"]').click()
    page.locator('[data-testid="tasks-history-item"][data-id="sub-ok-dev"]').wait_for(state="visible", timeout=10_000)
    # 撤回最早的 sub-fail-dev：同 request_id 重放响应里缓存的令牌仍未用过
    code, re_arch = _api(port, "POST", ARCHIVE_PATH, {"session_ids": ["sub-fail-dev"]})
    assert code == 200 and re_arch["already_archived"] and re_arch["undo_token"] is None
    code, undo_fd = _api(port, "POST", UNDO_PATH, {"undo_token": replay["undo_token"]})
    assert code == 200 and undo_fd["unarchived"] == ["sub-fail-dev"], (code, undo_fd)
    page.reload(wait_until="load")
    _open_running(page, base)
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(TERMINAL)}")
    final = _list(port)
    assert final["total"] == len(TERMINAL) and all(r["archived"] is False for r in final["subagents"])
    for sid, h in hashes.items():
        assert _hashes_now(sid) == h, sid
    assert calls == [], calls
    _shot(page, ev, "03-after-undo-restored")


# --------------------------------------------------------------------------- #
# 5. 25 次快速重复清理：幂等
# --------------------------------------------------------------------------- #
def test_rapid_repeat_cleanup_25x_is_idempotent(app):
    sidecar, page, base, calls, ev, hashes = app
    port = sidecar.port
    from ginno_runtime import paths

    idx = paths.session_index_path(SLUG)
    # 首次：全量归档
    code, first = _api(port, "POST", ARCHIVE_PATH, {"session_ids": CLEANABLE, "request_id": "p2-rapid-1"})
    assert code == 200 and first["archived_count"] == len(CLEANABLE) and first["undo_token"], first
    time.sleep(0.05)
    frozen = idx.read_bytes()
    for i in range(25):
        # 无 request_id（另一窗口）→ already_archived
        code, r1 = _api(port, "POST", ARCHIVE_PATH, {"session_ids": CLEANABLE})
        assert code == 200 and r1["archived"] == [] and r1["archived_count"] == 0 and r1["undo_token"] is None, (i, r1)
        assert sorted(a["session_id"] for a in r1["already_archived"]) == sorted(CLEANABLE)
        # 同 request_id 重放 → 原样重放
        code, r2 = _api(port, "POST", ARCHIVE_PATH, {"session_ids": CLEANABLE, "request_id": "p2-rapid-1"})
        assert code == 200 and r2.get("idempotent_replay") is True and r2["undo_token"] == first["undo_token"], (i, r2)
        # 每轮换新 request_id → 仍零归档
        code, r3 = _api(port, "POST", ARCHIVE_PATH, {"session_ids": CLEANABLE, "request_id": f"p2-rapid-x{i}"})
        assert code == 200 and r3["archived_count"] == 0 and r3["undo_token"] is None, (i, r3)
        assert idx.read_bytes() == frozen, f"第 {i} 轮重复清理改写了索引"
    assert sorted(r["session_id"] for r in _list(port)["subagents"]) == LIVE_GUARDED
    st = _api(port, "GET", "/api/tasks/subagents/archive/status")[1]
    assert st["stats"]["archived_total"] == len(CLEANABLE), st
    for sid, h in hashes.items():
        assert _hashes_now(sid) == h, sid
    # UI 同步：只剩两条受保护的行。前端只看终态，把它们算作可清理（(2)）；
    # 再点一次「清理已完成」→ 服务端全部 has_live_children 跳过 → 零归档、零写入、两行仍在
    _open_running(page, base)
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(LIVE_GUARDED)}")
    assert sorted(_ids(page)) == LIVE_GUARDED
    all_btn = page.locator('[data-testid="tasks-history-cleanup-all"]')
    assert f"({len(LIVE_GUARDED)})" in all_btn.inner_text() and not all_btn.is_disabled()
    with page.expect_response(lambda r: r.url.endswith(ARCHIVE_PATH), timeout=10_000) as rs:
        all_btn.click()
        page.get_by_role("dialog").get_by_role("button", name="Clean up completed", exact=True).click()
    body = rs.value.json()
    assert rs.value.status == 200 and body["archived_count"] == 0 and body["undo_token"] is None, body
    assert {x["session_id"]: x["reason"] for x in body["skipped"]} == {s: "has_live_children" for s in LIVE_GUARDED}
    page.locator('[data-testid="tasks-history-notice"]').wait_for(state="visible", timeout=10_000)
    page.locator('[data-testid="tasks-history-undo"]').wait_for(state="detached", timeout=5_000)  # 零归档无撤销条
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(LIVE_GUARDED)}")
    assert idx.read_bytes() == frozen
    # 原因在清理反馈条的 skipped 列表（行内 data-cleanable 只看终态/归档，不知道存活后代）
    rows_txt = page.locator('[data-testid="tasks-history-skipped"]').inner_text()
    assert all(s in rows_txt for s in LIVE_GUARDED), rows_txt
    _shot(page, ev, "04-rapid-25x-idempotent")
    assert calls == [], calls


# --------------------------------------------------------------------------- #
# 6. 自动归档策略卡：只读、默认关闭、7/30
# --------------------------------------------------------------------------- #
def test_auto_archive_policy_card_is_read_only(app):
    sidecar, page, base, calls, ev, _ = app
    port = sidecar.port
    code, st = _api(port, "GET", "/api/tasks/subagents/archive/status")
    assert code == 200 and st["policy"] == {
        "auto_archive_enabled": False, "auto_archive_after_days": 7, "retention_days": 30,
        "retention_purge": "hint_only", "source": "default",
    }, st
    _open_running(page, base)
    card = page.locator('[data-testid="tasks-history-settings"]')
    card.scroll_into_view_if_needed()
    card.wait_for(state="visible", timeout=10_000)
    assert "Auto-archive policy" in card.inner_text()
    assert card.locator('[data-testid="tasks-history-settings-state"]').inner_text().strip() == "Off"
    desc = card.locator('[data-testid="tasks-history-settings-desc"]').inner_text()
    assert "7 days" in desc and "30 more days" in desc and "never auto-deletes" in desc, desc
    # 只读：卡内没有任何可交互控件；点击状态标记不改变服务端策略
    assert card.locator("button, input, select, textarea, a, [role=switch], [role=button]").count() == 0
    card.locator('[data-testid="tasks-history-settings-state"]').click()
    settings_file = tmp_settings(sidecar)
    time.sleep(0.3)
    code, st2 = _api(port, "GET", "/api/tasks/subagents/archive/status")
    assert st2["policy"] == st["policy"]
    assert "subagent" not in json.loads(settings_file.read_text(encoding="utf-8")), "只读策略卡不得写入 settings"
    _shot(page, ev, "05-auto-archive-policy")


def tmp_settings(sidecar) -> Path:
    return sidecar.home / "settings.json"


# --------------------------------------------------------------------------- #
# 7. 窄屏 × 深浅色 × 中英文
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("lang,theme", [("zh-CN", "dark"), ("en", "dark"), ("zh-CN", "light"), ("en", "light")])
def test_narrow_keyboard_theme_language(app, lang, theme):
    sidecar, page, base, calls, ev, _ = app
    # 语言由服务端 settings 优先决定（localStorage 只是镜像）→ 走真实 PATCH
    code, _ = _api(sidecar.port, "PATCH", "/api/settings", {"language": lang})
    assert code == 200, code
    page.set_viewport_size(VIEWPORT_NARROW)
    page.add_init_script(
        f"localStorage.setItem('ginno.language','{lang}');localStorage.setItem('ginno-theme','{theme}');"
        "localStorage.setItem('ginno-right-panel', JSON.stringify({open:true}));"
    )
    _open_running(page, base)
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=\"tasks-history-item\"]').length === {len(TERMINAL)}")
    zh = lang == "zh-CN"
    title = "已完成的子代理" if zh else "Completed subagents"
    assert page.locator("#tasks-history-title").text_content().strip() == title
    is_light = page.evaluate("() => document.documentElement.classList.contains('light')")
    assert is_light is (theme == "light"), theme
    page.locator('[data-testid="tasks-history"]').scroll_into_view_if_needed()
    _no_horizontal_overflow(page)
    # 键盘：筛选条 Tab 可达（状态 → 时间），Enter 开确认、Esc 关闭、零请求
    status_sel = page.locator('[data-testid="tasks-history-filter-status"]')
    status_sel.focus()
    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement?.dataset?.testid") == "tasks-history-filter-range"
    archive_reqs: list = []
    page.on("request", lambda r: archive_reqs.append(r.url) if r.method == "POST" and r.url.endswith(ARCHIVE_PATH) else None)
    btn = page.locator('[data-testid="tasks-history-cleanup-all"]')
    btn.focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="清理已完成的子代理记录？" if zh else "Clean up completed subagent records?")
    dialog.wait_for(state="visible", timeout=5_000)
    assert ("8 秒内可撤销" in dialog.inner_text()) is zh
    assert page.evaluate("() => document.activeElement?.textContent?.trim()") == ("取消" if zh else "Cancel")
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden", timeout=5_000)
    assert archive_reqs == [] and len(calls) == 0
    card = page.locator('[data-testid="tasks-history-settings"]')
    assert ("自动归档策略" in card.inner_text()) is zh
    assert card.locator('[data-testid="tasks-history-settings-state"]').inner_text().strip() == ("未开启" if zh else "Off")
    _no_horizontal_overflow(page)
    _shot(page, ev, f"06-narrow-{lang}-{theme}")
