"""Packaged-UI e2e（agent-product-review v1.3 P04 设置中的智能体目录）+ 共享夹具。

本文件同时是 ``test_packaged_ui_a13_config_*.py`` 四个文件的共享夹具层：

* ``A13Env`` —— 隔离 sidecar（复用指纹 bundle，不重建）+ **可记录的本地假模型网关**
  （两家供应商 甲=custom / 乙=beta 指向同一个 ThreadingHTTPServer，按 api key
  区分来源；每次请求的 model / Authorization / messages 全量留档）；
* ``audit_display`` —— 《端到端测试用例》「显示验收与留证」§2–4 的自动化实现：
  双视口 × 中英 × 浅深 × 200% 缩放，横向溢出 ≤1px、控件不重叠、正文对比度 ≥4.5:1
  （大字 ≥3:1）、焦点可见、最后一项可达、按「用例 ID-构建-视口-主题-语言-状态」
  命名截图。

纪律：用例函数体带 ``case("P04-01")`` 标签即证据表口径的「函数级」；显示矩阵每个
格子是一条独立 pytest 用例（junit 里逐格可见，失败不 skip、不放宽）。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest
import _isolated_sidecar as iso
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

# ---- 证据落盘 ---------------------------------------------------------------

EVIDENCE_ROOT = Path(os.environ.get("GINNO_A13_QA_EVIDENCE") or "/tmp/ginno-a13-qa-evidence")
AGENT_URL = "/settings/agents"
INSTINCTS_URL = "/instincts"
_REPO_WEB = smoke._REPO.parents[1] / "apps" / "web" / "messages"


def tr(key: str) -> list[str]:
    """agents 目录文案的中英两版（tools.json → settings.agents.dir.<key>；点号路径）。"""
    out = []
    for lang in ("en", "zh-CN"):
        agents = json.loads((_REPO_WEB / lang / "tools.json").read_text(encoding="utf-8"))["settings"]["agents"]
        d = agents["dir"] if key.split(".")[0] in agents["dir"] else agents
        for part in key.split("."):
            d = d[part]
        out.append(d)
    return out


def any_lang(*keys: str):
    """双语名称正则（get_by_role(name=...) 用）：任一语言的文案命中即可。"""
    names = [n for k in keys for n in tr(k)]
    return re.compile("^(" + "|".join(re.escape(n) for n in names) + ")")


def case(*ids: str):
    """函数级用例标签（证据表口径）：pytest.mark.a13_case(ids)。"""
    return pytest.mark.a13_case(ids)


def _sse_text(model: str, text: str) -> bytes:
    chunk = {"id": "chatcmpl_a13", "object": "chat.completion.chunk", "created": 1, "model": model}
    events = [
        dict(chunk, choices=[{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]),
        dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
    ]
    body = "".join("data: " + json.dumps(e) + "\n\n" for e in events)
    return (body + "data: [DONE]\n\n").encode()


def _sse_tool_call(model: str, name: str, args: dict, call_id: str = "call_a13_1") -> bytes:
    chunk = {"id": "chatcmpl_a13", "object": "chat.completion.chunk", "created": 1, "model": model}
    events = [
        dict(chunk, choices=[{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]),
        dict(
            chunk,
            choices=[
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        ),
        dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]),
    ]
    body = "".join("data: " + json.dumps(e) + "\n\n" for e in events)
    return (body + "data: [DONE]\n\n").encode()


class Recorder:
    """假模型网关：记录 + 按剧本回包。

    ``script(req) -> ("text", str) | ("tool", name, args)``，缺省回 ``"Gateway answered"``。
    ``req`` = {key, model, path, body}；``key`` 是 Authorization 头（区分甲 / 乙）。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: Callable[[dict], tuple] | None = None
        self.fail_next: dict[str, int] = {}  # path -> 剩余失败次数
        self.holds: dict[str, threading.Event] = {}  # ("hold", k) → 阻塞到 release(k)
        self.held: dict[str, int] = {}  # 已进入阻塞的请求数

    def release(self, key: str) -> None:
        if key in self.holds:
            self.holds[key].set()

    def by_key_model(self, key: str, model: str | None = None) -> list[dict]:
        return [c for c in self.calls if c["key"] == key and (model is None or c["model"] == model)]

    def clear(self) -> None:
        self.calls.clear()


def start_gateway(rec: Recorder):
    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *a):  # noqa: D102 — 安静
            pass

        def _write(self, body: bytes, ctype: str, status: int = 200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            rec.calls.append({"kind": "get", "path": self.path, "key": self.headers.get("Authorization") or ""})
            if self.path.endswith("/models"):
                payload = {"object": "list", "data": [{"id": m, "object": "model"} for m in ("M1", "M2", "M3")]}
                return self._write(json.dumps(payload).encode(), "application/json")
            self._write(b"{}", "application/json", 404)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            req = {
                "kind": "post",
                "path": self.path,
                "key": self.headers.get("Authorization") or "",
                "model": body.get("model", ""),
                "body": body,
            }
            rec.calls.append(req)
            left = rec.fail_next.get(self.path)
            if left:
                rec.fail_next[self.path] = left - 1
                return self._write(json.dumps({"error": {"message": "injected failure"}}).encode(), "application/json", 503)
            if not self.path.endswith("/chat/completions"):
                return self._write(json.dumps({"ok": True}).encode(), "application/json")
            out = rec.script(req) if rec.script else ("text", "Gateway answered " + str(req["model"]))
            if out[0] == "hold":
                rec.holds.setdefault(out[1], threading.Event())
                rec.held[out[1]] = rec.held.get(out[1], 0) + 1
                rec.holds[out[1]].wait(timeout=120)
                out = ("text", "released")
            if out[0] == "tool":
                return self._write(_sse_tool_call(req["model"], out[1], out[2]), "text/event-stream")
            return self._write(_sse_text(req["model"], out[1]), "text/event-stream")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


KEY_A = "Bearer key-alpha"
KEY_B = "Bearer key-beta"
LONG_MODEL = "M" + str("x" * 79)  # 连续 80 字符模型名（显示验收 §2）


def a13_settings(gateway_port: int, *, lang: str = "en") -> dict:
    s = smoke._settings()
    s["language"] = lang
    s["providers"]["custom"].update(
        name="甲 Provider Alpha", api_key="key-alpha", model="M1", default_model="M1",
        models=["M1", "M2", LONG_MODEL], base_url=f"http://127.0.0.1:{gateway_port}/v1",
    )
    s["providers"]["beta"] = {
        "enabled": True, "protocol": "openai-compatible", "name": "乙 Provider Beta",
        "api_key": "key-beta", "base_url": f"http://127.0.0.1:{gateway_port}/v1",
        "model": "M3", "default_model": "M3", "models": ["M3"], "max_tokens": 100,
        "temperature": 0.7, "timeout_s": 30,
    }
    return s


@dataclass
class A13Env:
    tmp_path: Path
    rec: Recorder
    gateway: ThreadingHTTPServer
    home: Path
    sidecar: Any
    build: str = ""
    _pw: Any = field(default=None, repr=False)
    _browser: Any = field(default=None, repr=False)
    # 本轮（本模块的夹具实例）的显示审计记录；汇总断言只读它，不回读磁盘上可能残留的旧证据。
    audit_reports: list[dict] = field(default_factory=list, repr=False)
    _audit_reset: set[str] = field(default_factory=set, repr=False)

    # -- sidecar / HTTP -----------------------------------------------------
    @property
    def port(self) -> int:
        return self.sidecar.port

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def api(self, method: str, path: str, body: dict | list | None = None) -> Any:
        return smoke._api(self.port, method, path, body)

    def api_raw(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, raw.decode("utf-8", "replace")

    def restart(self) -> None:
        """同 HOME 重启 sidecar（P04-01「保存并重启」）。"""
        self.sidecar.stop()
        self._spawn(rewrite_settings=False)  # 重启 = 同一磁盘设置重新拉起

    def _spawn(self, rewrite_settings: bool = True) -> None:
        if rewrite_settings:
            (self.tmp_path / "settings.json").write_text(json.dumps(a13_settings(self.gateway.server_port)), encoding="utf-8")
        self.sidecar = iso.spawn_isolated(
            self.tmp_path, ["uv", "run", "--no-sync", "ginno-runtime"] if smoke.RUNTIME_MODE == "source" else str(smoke.RUNTIME_BIN),
            cwd=str(smoke._REPO) if smoke.RUNTIME_MODE == "source" else None,
            extra_env={"NO_PROXY": "127.0.0.1,localhost"},
            err_log=self.tmp_path / "sidecar-stderr.log",
        )
        self.sidecar.wait_health()
        h = self.api("GET", "/api/health")
        self.build = str(((h.get("build") or {}).get("fingerprint")) or h.get("build") or "")
        assert self.build, f"health 无构建指纹：{h}"

    # -- browser ------------------------------------------------------------
    def browser(self):
        from playwright.sync_api import sync_playwright

        if self._browser is None:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch()
        return self._browser

    def new_page(self, *, viewport=(1280, 800), lang="en", theme="dark", scale=1):
        ctx = self.browser().new_context(
            viewport={"width": viewport[0], "height": viewport[1]}, device_scale_factor=scale,
        )
        ctx.add_init_script(
            f"window.localStorage.setItem('ginno.language', {json.dumps(lang)});"
            f"window.localStorage.setItem('ginno-theme', {json.dumps(theme)});"
        )
        page = ctx.new_page()
        page.set_default_timeout(15_000)
        page._a13_scale = scale  # type: ignore[attr-defined]
        return ctx, page

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
        if self._pw is not None:
            self._pw.stop()
        self.sidecar.stop()
        self.gateway.shutdown()

    # -- 显示验收 -----------------------------------------------------------
    def shot_dir(self, case_id: str) -> Path:
        d = EVIDENCE_ROOT / self.build[:7] / case_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _audit_sink(self, case_id: str) -> Path:
        """audit.jsonl 句柄：本轮首次写某用例时清空其证据目录（旧截图 / 旧 audit.jsonl），
        之后追加。单独重跑不会把上一次（甚至上一个构建同名指纹）的记录算进本轮。"""
        d = self.shot_dir(case_id)
        f = d / "audit.jsonl"
        if case_id not in self._audit_reset:
            if f.exists():
                f.unlink()
            for old in d.glob(f"{case_id}-*-*.png"):
                old.unlink()
            self._audit_reset.add(case_id)
        return f


@pytest.fixture(scope="module")
def a13(tmp_path_factory):
    """模块级隔离环境：一个 sidecar + 一个网关服务整个模块（状态由用例自行重置）。"""
    smoke._require_runtime()
    tmp = tmp_path_factory.mktemp("a13")
    rec = Recorder()
    gw = start_gateway(rec)
    env = A13Env(tmp_path=tmp, rec=rec, gateway=gw, home=tmp, sidecar=None)
    try:
        env._spawn()
        yield env
    finally:
        env.close()


def reset_agents(env: A13Env, bindings: dict | None = None):
    """恢复基线快照：三内置角色、dev 默认、无覆盖、类型默认 researcher→M2。"""
    for a in env.api("GET", "/api/agents?include_archived=1"):
        if a["id"] not in ("dev", "research", "writer"):
            env.api("DELETE", f"/api/agents/{a['id']}")
        elif a.get("archived_at"):
            env.api("POST", f"/api/agents/{a['id']}/restore")
    for a in env.api("GET", "/api/agents"):
        env.api("PUT", f"/api/agents/{a['id']}", {
            "name": {"dev": "Dev Agent", "research": "Research Agent", "writer": "Writer Agent"}[a["id"]],
            "color": {"dev": "violet", "research": "blue", "writer": "green"}[a["id"]],
            "description": "", "system_prompt": "", "provider": "", "model": "", "thinking_effort": "",
            "subagent_models": bindings or {}, "tools_allow": ["*"],
        })
    ids_all = [a["id"] for a in env.api("GET", "/api/agents?include_archived=1")]
    order = ["dev", "research", "writer"] + [i for i in ids_all if i not in ("dev", "research", "writer")]
    r = env.api("POST", "/api/agents/reorder", {"order": order})
    assert r["ok"], (r, order)
    if env.api("GET", "/api/agents/default")["id"] != "dev":
        env.api("POST", "/api/agents/dev/default")
    env.api("PUT", "/api/subagent_types/researcher", {"model": "M2"})
    env.api("PUT", "/api/subagent_types/reviewer", {"model": ""})
    env.api("PUT", "/api/subagent_types/implementer", {"model": ""})
    env.rec.clear()


# ---------------------------------------------------------------------------
# 显示验收矩阵（《端到端测试用例》「显示验收与留证」§2–4）
# ---------------------------------------------------------------------------

MATRIX = [
    pytest.param((1280, 800), 1, id="1280x800"),
    pytest.param((390, 844), 1, id="390x844"),
    pytest.param((640, 400), 2, id="1280x800@200pct"),
    pytest.param((195, 422), 2, id="390x844@200pct"),
]
LANGS = ["en", "zh-CN"]
THEMES = ["light", "dark"]


def matrix_ids(cell, lang, theme):
    return f"{cell.id}-{lang}-{theme}"


def all_cells():
    return [pytest.param(c, l, t, id=f"{c.id}-{l}-{t}") for c in MATRIX for l in LANGS for t in THEMES]


_AUDIT_JS = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  // 只认 rgb()/rgba()（含空格分隔）；oklch / color() 等返回 null 并计入 unparsed（调用方按不可靠处理）
  const parse = (c) => { const m = (c || '').match(/^rgba?\(([^)]+)\)$/); if (!m) return null;
    const p = m[1].split(/[,/ ]+/).filter(Boolean).map(Number); if (p.length < 3 || p.some((x) => Number.isNaN(x))) return null;
    return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1}; };
  const lum = ({r, g, b}) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  const ratio = (a, b) => { const la = lum(a), lb = lum(b); return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05); };
  const over = (top, under) => ({r: top.r * top.a + under.r * (1 - top.a), g: top.g * top.a + under.g * (1 - top.a), b: top.b * top.a + under.b * (1 - top.a), a: 1});
  const themeLight = document.documentElement.classList.contains('light');
  // 页面底色：--base token（随主题）；缺失时按主题兜底。暗色主题绝不能兜底成白色。
  const baseBg = () => { const t = getComputedStyle(document.documentElement).getPropertyValue('--base').trim();
    const c = t ? parse('rgb(' + t.split(/\s+/).join(',') + ')') : null; if (c) return {r: c.r, g: c.g, b: c.b};
    return themeLight ? {r: 248, g: 248, b: 250} : {r: 10, g: 10, b: 15}; };
  // 真实背景 = 自元素向上收集每一层 background-color（含半透明），到首个不透明层止，
  // 再自最远层起逐层叠加到底色。祖先带 background-image（渐变等）时无法从计算样式还原，标 img=true。
  const bgOf = (el) => { const layers = []; let img = false; let e = el;
    while (e) { const s = getComputedStyle(e); if (s.backgroundImage && s.backgroundImage !== 'none') img = true;
      const c = parse(s.backgroundColor); if (c && c.a > 0) { layers.push(c); if (c.a >= 0.999) break; } e = e.parentElement; }
    let bg = (layers.length && layers[layers.length - 1].a >= 0.999) ? layers.pop() : baseBg();
    for (let i = layers.length - 1; i >= 0; i--) bg = over(layers[i], bg);
    return {bg, img}; };
  // 1) 横向溢出
  const overflow = document.documentElement.scrollWidth - window.innerWidth;
  // 2) 可见交互控件两两重叠
  const root = document.querySelector('[role="dialog"]') || document.querySelector('main') || document.body;
  const ctrls = Array.from(root.querySelectorAll('button, select, input:not([type="hidden"]), textarea, [role="tab"], a[href]'))
    .filter(vis).filter((e) => !e.disabled);
  // 浮动层 = 自身或「到最近滚动容器之前」的祖先为 fixed/sticky（页头 / 保存条 / FAB）。
  // 滚动容器内部的普通控件不算：它们从粘性条下方滚过是合法的。
  // 纵向滚动容器（横向滚动的页签行不算：overflow-x:auto 会让 overflowY 也计算为 auto）
  const scroller = (x) => { const o = getComputedStyle(x).overflowY; return (o === 'auto' || o === 'scroll') && x.scrollHeight > x.clientHeight + 1; };
  // anchor = 最近的 sticky/fixed 祖先（或自身）；null = 普通流内控件。
  const anchorOf = (e) => { let x = e; while (x && x !== document.body) { if (x !== e && scroller(x)) return null; const p = getComputedStyle(x).position; // 只把「条」（高度 ≤320px 的 sticky/fixed：页头 / 页签栏 / 保存条 / FAB）当浮动层；粘性整栏不算。
    if ((p === 'fixed' || p === 'sticky') && x.getBoundingClientRect().height <= 320) return x; x = x.parentElement; } return null; };
  // 可见矩形 = 与所有裁剪祖先（overflow 非 visible）的交集：被滚动容器裁掉的部分不算重叠。
  const visRect = (e) => { let r = e.getBoundingClientRect(); let x = e.parentElement;
    while (x && x !== document.documentElement) { const s = getComputedStyle(x); if (s.overflowX !== 'visible' || s.overflowY !== 'visible') { const c = x.getBoundingClientRect();
      const l = Math.max(r.left, c.left), t = Math.max(r.top, c.top), rr = Math.min(r.right, c.right), b = Math.min(r.bottom, c.bottom);
      if (rr <= l || b <= t) return null; r = {left: l, top: t, right: rr, bottom: b, width: rr - l, height: b - t}; } x = x.parentElement; }
    const vw = window.innerWidth, vh = window.innerHeight; const l = Math.max(r.left, 0), t = Math.max(r.top, 0), rr = Math.min(r.right, vw), b = Math.min(r.bottom, vh);
    if (rr <= l || b <= t) return null; return {left: l, top: t, right: rr, bottom: b, width: rr - l, height: b - t}; };
  const boxes = ctrls.map((e) => ({e, r: visRect(e), an: anchorOf(e)})).filter((b) => b.r);
  const overlaps = [];
  for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
    const a = boxes[i], b = boxes[j];
    if (a.e.contains(b.e) || b.e.contains(a.e)) continue;
    // 粘性 / 固定条（保存条、页头、页签栏）合法地盖在滚动内容之上，同一浮动层内的控件是同一条；
    // 只在「两者都在普通流」或「分属两个不同浮动层」时算重叠。
    // 浮动层是否遮住正文由 reach（最后一项滚入视口且中心点不被遮挡）单独把关。
    if ((a.an === null) !== (b.an === null)) continue;
    if (a.an !== null && a.an === b.an) continue;
    const ix = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
    const iy = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);  // 仅视口内可见部分
    if (ix > 2 && iy > 2) overlaps.push([a.e.outerHTML.slice(0, 60), b.e.outerHTML.slice(0, 60),
      [Math.round(a.r.left), Math.round(a.r.top), Math.round(a.r.width), Math.round(a.r.height)],
      [Math.round(b.r.left), Math.round(b.r.top), Math.round(b.r.width), Math.round(b.r.height)]]);
  }
  // 3) 正文对比度（遍历可见文本节点的直接父元素）
  //    - 前景：color 的 alpha 与「自身 + 祖先 opacity 连乘」合成到真实背景上再算（半透明文字不再被跳过）；
  //    - 背景：半透明层逐层叠加（bg-violet/10 之类淡色底会真实压低对比度）；
  //    - 排除：禁用 / aria-hidden / sr-only / 裁剪隐藏；字号 ≥24px（或 ≥18.66px 粗体）按大字 3:1。
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const low = []; const seen = new Set(); let n; let unparsed = 0; let bgImage = 0;
  while ((n = walker.nextNode())) {
    const t = n.textContent.trim(); if (!t) continue;
    const el = n.parentElement; if (!el || !vis(el) || seen.has(el)) continue; seen.add(el);
    if (el.closest('[disabled], [aria-disabled="true"], [aria-hidden="true"], script, style, .sr-only')) continue;
    const s = getComputedStyle(el);
    if (s.clip === 'rect(0px, 0px, 0px, 0px)' || s.clipPath === 'inset(50%)') continue;
    const fg0 = parse(s.color); if (!fg0) { unparsed++; continue; }
    let op = 1; for (let x = el; x && x !== document.documentElement; x = x.parentElement) op *= parseFloat(getComputedStyle(x).opacity);
    const fg = {r: fg0.r, g: fg0.g, b: fg0.b, a: fg0.a * op}; if (fg.a < 0.05) continue;
    const {bg, img} = bgOf(el); if (img) bgImage++;
    const eff = over(fg, bg);
    const size = parseFloat(s.fontSize); const bold = parseInt(s.fontWeight, 10) >= 700;
    const large = size >= 24 || (size >= 18.66 && bold);
    const cr = ratio(eff, bg);
    if (cr < (large ? 3 : 4.5)) low.push({text: t.slice(0, 40), cr: Math.round(cr * 100) / 100, size, cls: (el.className || '').toString().slice(0, 60),
      fg: [Math.round(eff.r), Math.round(eff.g), Math.round(eff.b)], bg: [Math.round(bg.r), Math.round(bg.g), Math.round(bg.b)], ...(img ? {img: true} : {})});
  }
  return {overflow, overlaps, low, unparsed, bgImage, lang: document.documentElement.lang, theme: themeLight ? 'light' : 'dark'};
}
"""


def audit_display(env: A13Env, page, case_id: str, state: str, *, reach: Any = None, contrast: str = "record"):
    """执行显示检查 + 截图。返回 report dict；结构性不达标（溢出 / 重叠 / 焦点）直接 assert 失败。

    reach：必须「滚入视口且完整可见」的 Locator（窄屏最后一项可达性）。
    contrast="record"：对比度违规写入 audit.jsonl，由各文件末尾的
    ``assert_no_contrast_issues`` 汇总断言（同一系统性问题不在每个矩阵格子重复红）；
    contrast="strict"：当场失败。
    审计方法见 ``_AUDIT_JS``：背景按真实叠色（半透明层逐层合成、底色取 --base token）、
    前景合成 alpha 与祖先 opacity、禁用 / 隐藏 / sr-only 不计；颜色格式解析不了
    （unparsed>0）或祖先带背景图（bgImage>0）视为「不可靠」，当场失败而不是放过。
    """
    page.evaluate("() => document.fonts ? document.fonts.ready.then(() => true) : true")
    if reach is not None:
        reach.scroll_into_view_if_needed()
        reach.wait_for(state="visible")
        # 「能到达最后一项」= 完整进入视口 且 中心点不被任何浮动层 / 其它控件遮挡
        covered = reach.evaluate(
            "e => { const r = e.getBoundingClientRect(); const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);"
            " if (!t) return 'outside-viewport'; return (t === e || e.contains(t)) ? null : (t.outerHTML || '').slice(0, 80); }"
        )
        assert covered is None, f"目标控件被遮挡或不在视口：{covered}"
    rep = page.evaluate(_AUDIT_JS)
    errors: list[str] = []
    if rep["overflow"] > 1:
        errors.append(f"横向溢出 {rep['overflow']}px")
    if rep["overlaps"]:
        errors.append(f"控件重叠 {len(rep['overlaps'])} 处：{rep['overlaps'][:3]}")
    if rep.get("unparsed"):
        errors.append(f"{rep['unparsed']} 处文字颜色无法解析（非 rgb()），对比度结论不可靠")
    if rep.get("bgImage"):
        errors.append(f"{rep['bgImage']} 处文字所在层有背景图，对比度结论不可靠")
    if rep["low"] and contrast == "strict":
        errors.append(f"对比度不足 {len(rep['low'])} 处：{rep['low'][:5]}")
    # 焦点可见：Tab 到第一个可聚焦控件
    page.keyboard.press("Tab")
    focused = page.evaluate(
        "() => { const e = document.activeElement; if (!e || e === document.body) return null;"
        " const s = getComputedStyle(e); const fv = e.matches(':focus-visible');"
        " const o = s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0; const bs = s.boxShadow !== 'none';"
        " return {tag: e.tagName, fv, o, bs, name: e.getAttribute('aria-label') || (e.textContent||'').trim().slice(0,30)}; }"
    )
    if focused and not (focused["o"] or focused["bs"]):
        errors.append(f"焦点不可见：{focused}")
    vp = page.viewport_size
    cell = f"{vp['width']}x{vp['height']}@{page._a13_scale}x"
    theme = "light" if rep["theme"] == "light" else "dark"
    # 本轮首次准备目录会清理旧图，必须先于截图执行。
    sink = env._audit_sink(case_id)
    shot = sink.parent / f"{case_id}-{env.build[:7]}-{cell}-{theme}-{rep['lang']}-{state}.png"
    # 只遮罩动态时间字段（<time> / datetime），角色标签 / 错误 / 计数全部保留
    time_sel = "time, [data-a13-mask]"
    mask = [time_sel] if page.locator(time_sel).count() else []
    page.screenshot(path=str(shot), full_page=True, mask=mask)
    report = {"case": case_id, "state": state, "cell": cell, "theme": theme, "lang": rep["lang"],
              "overflow": rep["overflow"], "overlaps": rep["overlaps"], "low": rep["low"],
              "focus": focused, "shot": str(shot), "unparsed": rep.get("unparsed", 0), "bgImage": rep.get("bgImage", 0)}
    assert shot.is_file() and shot.stat().st_size > 0, f"审计截图未保存 {shot}"
    with sink.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(report, ensure_ascii=False) + "\n")
    env.audit_reports.append(report)
    assert not errors, f"[{case_id} {cell} {theme} {rep['lang']} {state}] " + "；".join(errors) + f" 证据：{shot}"
    return report


TAB_INDEX = {"overview": 0, "identity": 1, "tools": 2, "skills": 3, "memory": 4, "instincts": 5, "subagents": 6}


def open_agents(page, env: A13Env, *, agent: str | None = None, tab: str | None = None):
    """进入 /settings/agents；窄屏点行进入详情态。tab 为 TAB_INDEX 的键（双语无关）。"""
    page.goto(env.base + AGENT_URL, wait_until="load")
    page.wait_for_selector("li[data-agent-id]", timeout=20_000)
    if agent:
        page.click(f"li[data-agent-id='{agent}'] [role='option']")
        page.wait_for_selector(f"[data-agent-detail='{agent}']")
    if tab:
        detail_tab(page, tab)


def detail_tab(page, key: str):
    tabs = page.locator("[data-agent-detail] [role='tab']")
    tabs.nth(TAB_INDEX[key]).click()


def more_action(page, key):
    header = page.locator("[data-agent-detail] header")
    header.get_by_role("button", name=any_lang("more")).click()
    header.get_by_role("button", name=any_lang(key)).click()


def identity_tab(page):
    detail_tab(page, "identity")
    page.wait_for_selector("[id$='-name']")


def wait_saved(page):
    page.wait_for_selector("[data-agent-feedback=ok]", timeout=10_000)
    assert page.locator("[data-agent-save]").is_disabled()


def save_and_wait_put(page, env: A13Env, agent_id: str, *, expect_status: int = 200):
    puts = []
    page.on("request", lambda r: puts.append(r.post_data) if r.method == "PUT" and r.url.endswith(f"/api/agents/{agent_id}") else None)
    page.click("[data-agent-save]")
    wait_saved(page)
    return puts


# ---------------------------------------------------------------------------
# 会话 / 聊天辅助（UI 发消息；网关请求是模型侧证据）
# ---------------------------------------------------------------------------


def create_session(env: A13Env, *, agent_id: str | None = None, title: str, provider: str | None = None, model: str | None = None, slug: str = "default") -> str:
    """API 建会话（slug 缺省 default：侧栏 / 列表只列默认项目）。"""
    body: dict = {"project_slug": slug, "workspace": str(env.tmp_path / "ws"), "title": title}
    if agent_id:
        body["agent_id"] = agent_id
    if provider and model:
        body.update({"provider": provider, "model": model})
    r = env.api("POST", "/api/sessions", body)
    assert r.get("ok") is not False, r
    return r.get("session_id") or r["id"]


def ws_invoke(env: A13Env, session_id: str, message: str, *, agent_id: str | None = None, timeout: float = 90) -> list[dict]:
    """测试客户端直连 WS（并发 / 断线 / 故障类步骤）；等 message.end / error。"""
    from websockets.sync.client import connect

    ws = connect(f"ws://127.0.0.1:{env.port}/api/ws/sessions/{session_id}", open_timeout=timeout, max_size=None)
    payload = {"type": "invoke", "message": message}
    if agent_id:
        payload["agent_id"] = agent_id
    ws.send(json.dumps(payload))
    events: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ev = json.loads(ws.recv())
        events.append(ev)
        if ev.get("event") in ("message.end", "error"):
            break
    ws.close()
    return events


def wait_calls(env: A13Env, pred, *, timeout: float = 60) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for c in env.rec.calls:
            if c.get("kind") == "post" and pred(c):
                return c
        time.sleep(0.2)
    raise AssertionError(f"网关在 {timeout}s 内未收到匹配请求；calls={[ (c.get('key'), c.get('model')) for c in env.rec.calls ]}")


def wait_until(pred, *, timeout: float = 20, what: str = "条件"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = pred()
        if last:
            return last
        time.sleep(0.25)
    raise AssertionError(f"{what} 在 {timeout}s 内未满足；last={last!r}")


def system_text(call: dict) -> str:
    return "\n".join(str(m.get("content") or "") for m in call["body"].get("messages", []) if m.get("role") == "system")


def open_session_ui(page, env: A13Env, session_id: str):
    page.add_init_script(f"localStorage.setItem('ginno-last-session', {json.dumps(session_id)})")
    page.goto(env.base + "/", wait_until="load")


def ui_send(page, text: str):
    ta = page.locator("textarea").first
    ta.wait_for(state="visible", timeout=30_000)
    ta.click()
    ta.fill(text)
    ta.press("Enter")


def labels_in_detail(page) -> list[str]:
    return page.eval_on_selector_all(
        "[data-agent-detail] label", "els => els.map(e => (e.textContent||'').trim())",
    )


# ---------------------------------------------------------------------------
# P04 设置中的智能体目录
# ---------------------------------------------------------------------------


LONG_DUTY = "负责发布窗口的值守与回归核对，" * 12  # 长职责：必须换行不溢出
ROLE_PROMPT = "You are the QA ops engineer. Always list risks before acting. P04-MARKER."


@case("P04-01")
def test_p04_01_create_persist_restart_and_chat(a13):
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    try:
        page.goto(env.base + AGENT_URL, wait_until="load")
        page.wait_for_selector("li[data-agent-id]")
        n0 = len(env.api("GET", "/api/agents"))
        # 新建（空白模板）：名称 / 职责 / 提示词
        page.click("[data-agent-new]")
        page.wait_for_selector("[role='dialog']")
        page.click("[data-new-agent-mode='blank']")
        page.fill("[data-agent-name]", "QA Ops Engineer")
        dlg = page.get_by_role("dialog")
        dlg.locator("input").nth(2).fill(LONG_DUTY)  # 名称 / id / 职责
        page.click("[data-new-agent-submit]")
        page.wait_for_selector("[role='dialog']", state="detached", timeout=10_000)
        agents = env.api("GET", "/api/agents")
        assert len(agents) == n0 + 1
        new = next(a for a in agents if a["name"] == "QA Ops Engineer")
        aid = new["id"]
        assert aid and aid != "dev" and new["description"] == LONG_DUTY
        # 身份页签：颜色 / 模型 / 思考档位 → 保存恰好 1 次 PUT
        open_agents(page, env, agent=aid)
        identity_tab(page)
        assert page.input_value("[id$='-name']") == "QA Ops Engineer"
        assert page.input_value("[id$='-desc']") == LONG_DUTY
        page.fill("[id$='-prompt']", ROLE_PROMPT)
        page.locator("[data-agent-detail] header [data-icon-studio] > button").click()
        dlg.get_by_role("button", name="orange", exact=True).click()
        dlg.get_by_role("button", name="Apply icon").click()
        page.select_option("[id$='-provider']", "custom")
        page.select_option("[id$='-model']", "M2")
        page.select_option("[id$='-effort']", "high")
        puts = save_and_wait_put(page, env, aid)
        assert len(puts) == 1, puts
        saved = env.api("GET", f"/api/agents/{aid}")
        assert saved["color"] == "orange" and saved["provider"] == "custom" and saved["model"] == "M2"
        assert saved["system_prompt"] == ROLE_PROMPT
        assert saved["thinking_effort"] == "high"
        # 角色表单没有个人知识库 / 默认目录字段
        labels = " | ".join(labels_in_detail(page)).lower()
        for forbidden in ("knowledge", "知识库", "default agent", "默认智能体", "directory", "目录"):
            assert forbidden not in labels, (forbidden, labels)
        # 重启后 ID 稳定、值不丢
        env.restart()
        again = env.api("GET", f"/api/agents/{aid}")
        assert again["id"] == aid and again["color"] == "orange" and again["model"] == "M2" and again["thinking_effort"] == "high"
        # 重启后对话：模型请求与表单吻合（M2 · 甲 · 系统提示含角色提示词 · 档位 high）
        env.rec.clear()
        page.goto(env.base + AGENT_URL, wait_until="load")
        open_agents(page, env, agent=aid)
        tabs = page.locator("[data-agent-detail] [role='tab']")
        for i in range(tabs.count()):  # 七页签重启后逐个可达
            tabs.nth(i).click()
            assert page.locator("[data-agent-detail] [role='tabpanel']").count() == 1
        assert tabs.count() == 7
        page.get_by_role("button", name="Start chat").click()
        ui_send(page, "p04-01 hello after restart")
        call = wait_calls(env, lambda c: c["model"] == "M2" and "P04-MARKER" in system_text(c))
        assert call["key"] == KEY_A
        assert LONG_DUTY in system_text(call) or "QA Ops Engineer" in system_text(call)
        eff = call["body"].get("reasoning_effort") or call["body"].get("thinking") or call["body"].get("reasoning")
        assert "high" in json.dumps(eff), eff
    finally:
        ctx.close()


@case("P04-02")
def test_p04_02_mouse_drag_reorder_shows_placeholder_and_keeps_default(a13):
    """鼠标拖拽排序（用例「将研究员拖到第一位」）。拖动期间出现占位 / 落点高亮，落位后顺序持久化、默认不变。"""
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    try:
        page.goto(env.base + AGENT_URL, wait_until="load")
        page.wait_for_selector("li[data-agent-id]")
        assert env.api("GET", "/api/agents/default")["id"] == "dev"
        src = page.locator("li[data-agent-id='research'] [role='option']")
        dst = page.locator("li[data-agent-id='dev'] [role='option']")
        sb, db = src.bounding_box(), dst.bounding_box()
        page.mouse.move(sb["x"] + 40, sb["y"] + sb["height"] / 2)
        page.mouse.down()
        page.mouse.move(sb["x"] + 40, sb["y"] - 10, steps=5)
        page.mouse.move(db["x"] + 40, db["y"] + 4, steps=10)
        page.mouse.move(db["x"] + 60, db["y"] + 8, steps=5)
        # 拖动占位（ghost 带角色名）+ 落点高亮
        ghost = page.locator(".ginno-card-drag-ghost")
        ghost.wait_for(state="visible", timeout=5_000)
        assert "Research" in ghost.inner_text()
        assert "ginno-card-dragging" in (page.evaluate("() => document.body.className") or "")
        page.wait_for_selector("li[data-agent-id='dev'] [role='option'].ring-2", timeout=5_000)
        page.mouse.up()
        wait_until(lambda: [a["id"] for a in env.api("GET", "/api/agents")][:3] == ["research", "dev", "writer"], what="拖动后顺序")
        assert env.api("GET", "/api/agents/default")["id"] == "dev"
        page.wait_for_selector("li[data-agent-id='dev'] >> text=Default")
    finally:
        ctx.close()


@case("P04-02")
def test_p04_02_keyboard_reorder_keeps_focus_on_moved_row(a13):
    """显示验收「键盘焦点清晰」：Alt+↑/↓ 移动一行后焦点必须留在被移动的行上（可连续移动）。"""
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    try:
        page.goto(env.base + AGENT_URL, wait_until="load")
        page.wait_for_selector("li[data-agent-id]")
        row = page.locator("li[data-agent-id='research'] [role='option']")
        row.focus()
        page.keyboard.press("Alt+ArrowUp")
        wait_until(lambda: env.api("GET", "/api/agents")[0]["id"] == "research", what="键盘排序")
        focused = page.evaluate(
            "() => { const li = document.activeElement?.closest('li[data-agent-id]'); return li ? li.dataset.agentId : null; }"
        )
        assert focused == "research", f"移动后焦点落在：{page.evaluate('() => document.activeElement?.tagName')} / {focused}"
    finally:
        ctx.close()


@case("P04-02")
def test_p04_02_keyboard_reorder_default_binding_and_new_sessions(a13):
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    try:
        page.goto(env.base + AGENT_URL, wait_until="load")
        page.wait_for_selector("li[data-agent-id]")
        assert env.api("GET", "/api/agents/default")["id"] == "dev"
        base_order = [a["id"] for a in env.api("GET", "/api/agents")]
        # 键盘排序：research Alt+↑ 到第一位；焦点留在被移动的行
        row = page.locator("li[data-agent-id='research'] [role='option']")
        row.focus()
        page.keyboard.press("Alt+ArrowUp")
        wait_until(lambda: [a["id"] for a in env.api("GET", "/api/agents")] == [base_order[1], base_order[0], *base_order[2:]], what="键盘排序")
        assert env.api("GET", "/api/agents/default")["id"] == "dev"
        page.wait_for_selector("li[data-agent-id='dev'] >> text=Default")
        assert page.locator("li[data-agent-id='research'] >> text=Default").count() == 0
        # 清空筛选后新建 → 绑定 dev（显式默认），旧会话不变
        page.get_by_label("Search name, id or duties").fill("zzz")
        page.get_by_text("No matching agents.").wait_for(timeout=3_000)
        page.get_by_label("Search name, id or duties").fill("")
        page.wait_for_selector("li[data-agent-id='dev']")
        s1 = create_session(env, agent_id=None, title="p04-02 after reorder")
        assert env.api("GET", f"/api/sessions/{s1}")["agent_id"] == "dev"
        # 显式设 research 为默认后新建 → 绑定 research；旧会话 s1 不变
        page.click("li[data-agent-id='research'] [role='option']")
        more_action(page, "setDefault")
        wait_until(lambda: env.api("GET", "/api/agents/default")["id"] == "research", what="设默认")
        page.wait_for_selector("li[data-agent-id='research'] >> text=Default")
        assert page.locator("li[data-agent-id='dev'] >> text=Default").count() == 0
        s2 = create_session(env, agent_id=None, title="p04-02 after default")
        assert env.api("GET", f"/api/sessions/{s2}")["agent_id"] == "research"
        assert env.api("GET", f"/api/sessions/{s1}")["agent_id"] == "dev"
    finally:
        ctx.close()


@case("P04-03")
def test_p04_03_clone_identity_boundary(a13):
    env = a13
    reset_agents(env)
    # 前置：源角色有专属技能 + 记忆 + 本能 + 写权限
    env.api("POST", "/api/skills", {"name": "K", "body": "---\nname: K\ndescription: skill K\n---\nK-BODY\n"})
    own = "---\nname: src-private\ndescription: exclusive of research\n---\nPRIVATE\n"
    assert env.api("POST", "/api/agents/research/skills/exclusive", {"name": "src-private", "body": own})["ok"]
    r = env.api("PUT", "/api/agents/research/skills", {"policy": {"mode": "selected", "refs": [
        {"scope": "global", "source_id": "local", "name": "K"},
    ], "deny": []}})
    assert r["ok"], r
    assert r["view"]["own_names"] == ["src-private"]  # 专属技能恒属于本人，不走 refs
    st, _ = env.api_raw("POST", "/api/agents/research/memories", {"text": "private fact of research"})
    assert st in (200, 201), st
    st, _ = env.api_raw("POST", "/api/agents/research/instincts", {
        "id": "r1", "trigger": "when releasing", "behavior": "run the checklist", "scope": "project", "project_slug": "a13", "source": "manual", "status": "active",
    })
    assert st in (200, 201), st
    env.api("PUT", "/api/agents/research", {"tools_allow": ["*"]})
    ctx, page = env.new_page()
    try:
        open_agents(page, env, agent="research")
        more_action(page, "clone")
        page.wait_for_selector("[data-clone-opt]")
        dlg = page.get_by_role("dialog")
        # 复制弹窗标明来源和目标
        assert "Research Agent" in dlg.inner_text()
        assert dlg.locator("input").first.input_value() == "Research Agent (copy)"
        # 隐私范围说明 + 选项逐行显示
        opts = page.locator("[data-clone-opt]")
        assert opts.count() == 3
        tops = [o.bounding_box()["y"] for o in opts.all()]
        assert tops == sorted(tops) and len(set(tops)) == 3
        # 第一份：只保留公共技能（默认：技能策略随行但专属原件不带入）、不带权限
        page.get_by_role("button", name="Duplicate", exact=True).last.click()
        page.wait_for_selector("[role='dialog']", state="detached", timeout=10_000)
        copies = [a for a in env.api("GET", "/api/agents") if a["id"].startswith("research")]
        assert len(copies) == 2, copies
        c1 = next(a for a in copies if a["id"] != "research")
        assert c1["id"] != "research" and c1["tools_allow"] == ["read_file", "glob_files", "grep_files", "todo_*"]
        assert not (env.home / "agents" / c1["id"] / "memory").exists()
        assert not (env.home / "agents" / c1["id"] / "skills").exists()
        v = env.api("GET", f"/api/agents/{c1['id']}/skills")
        assert v["own_names"] == [] and [r["name"] for r in v["policy"]["refs"]] == ["K"]  # 公共 K 随行，专属不带入
        st, inst = env.api_raw("GET", f"/api/agents/{c1['id']}/instincts")
        assert st == 200 and inst == [], inst  # 本能不带入
        mem = env.api("GET", f"/api/agents/{c1['id']}/memories")
        assert mem["total"] == 0 and not mem.get("items") and not mem.get("entries"), mem  # 副本个人数据计数为零
        # 第二份：勾选工具权限复制（复制弹窗无「专属技能」选项：专属原件按隐私边界永不带入）
        page.click("li[data-agent-id='research'] [role='option']")
        more_action(page, "clone")
        page.wait_for_selector("[data-clone-opt='tools']")
        page.locator("[data-clone-opt='tools']").check()
        dlg.get_by_role("button", name="Duplicate", exact=True).last.click()
        page.wait_for_selector("[role='dialog']", state="detached", timeout=10_000)
        copies = [a for a in env.api("GET", "/api/agents") if a["id"].startswith("research")]
        assert len(copies) == 3
        c2 = sorted(copies, key=lambda a: a["id"])[-1]
        assert c2["id"] not in ("research", c1["id"])
        # 概览：个人数据计数为零（记忆 / 会话）
        open_agents(page, env, agent=c2["id"])
        page.locator("[data-agent-detail] [role='tab']").filter(has_text="Overview").click()
        page.wait_for_selector(f"[data-agent-overview='{c2['id']}']")
        ov = page.locator(f"[data-agent-overview='{c2['id']}']").inner_text()
        assert "private fact of research" not in ov
        assert env.api("GET", f"/api/agents/{c2['id']}/skills")["own_names"] == []
        assert not (env.home / "agents" / c2["id"] / "skills").exists()
        # 原件保持独立；源角色两份副本均无记忆目录 / 会话
        src_body = (env.home / "agents" / "research" / "skills" / "src-private" / "SKILL.md").read_text(encoding="utf-8")
        assert "PRIVATE" in src_body
        for c in (c1, c2):
            assert not (env.home / "agents" / c["id"] / "memory").exists()
        assert all(s.get("agent_id") not in (c1["id"], c2["id"]) for s in env.api("GET", "/api/sessions"))
    finally:
        ctx.close()


@case("P04-05")
def test_p04_05_archive_lists_schedule_dependency_and_blocks(a13):
    """前置「角色有定时任务依赖」：归档对话框必须先列出阻塞项并禁用确认。"""
    env = a13
    reset_agents(env)
    task = env.api("POST", "/api/schedule/tasks", {
        "name": "p04-05 schedule of research",
        "target": {"type": "prompt", "prompt": "hi", "agent_id": "research"},
        "schedule": {"kind": "interval", "minutes": 60},
    })
    tid = task["id"]
    ctx, page = env.new_page()
    try:
        imp = env.api("GET", "/api/agents/research/impact")
        # 服务端：绑定 research 的启用定时任务必须出现在依赖里
        assert any(s["id"] == tid for s in imp["schedules"]), imp
        assert any(b["kind"] == "schedule" and b["id"] == tid for b in imp["blocks"]), imp
        open_agents(page, env, agent="research")
        more_action(page, "archive")
        page.wait_for_selector("[role='dialog'] [data-archive-blocked='true']", timeout=10_000)
        dlg = page.get_by_role("dialog")
        items = dlg.locator("[data-archive-blocked='true'] li")
        # 依赖清单分项显示：类别标签 + 任务名
        assert any("p04-05 schedule of research" in i.inner_text() for i in items.all())
        assert any("schedule" in i.inner_text().lower() for i in items.all())
        btn = dlg.get_by_role("button", name="Archive", exact=True).last
        assert btn.is_disabled()
        assert btn.get_attribute("title")  # 禁用操作有原因说明
        # 服务端同样拒绝（不是只靠前端禁用）
        code, body = env.api_raw("POST", "/api/agents/research/archive", {})
        assert code == 409 and body["code"] == "AGENT_ARCHIVE_BLOCKED", (code, body)
        # 反例：禁用该定时任务后依赖解除 → 阻塞清单为空，归档放行
        env.api("PATCH", f"/api/schedule/tasks/{tid}", {"enabled": False})
        imp2 = env.api("GET", "/api/agents/research/impact")
        assert imp2["blocks"] == [] and [x["id"] for x in imp2["schedules"]] == [tid]  # 仍列出、不阻塞
        dlg.get_by_role("button", name="Cancel").click()
        more_action(page, "archive")
        page.wait_for_selector("[role='dialog'] dl", timeout=10_000)
        assert page.get_by_role("dialog").locator("[data-archive-blocked='true']").count() == 0
        page.get_by_role("dialog").get_by_role("button", name="Archive", exact=True).last.click()
        wait_until(lambda: "research" not in [a["id"] for a in env.api("GET", "/api/agents")], what="解除依赖后归档")
    finally:
        env.api("DELETE", f"/api/schedule/tasks/{tid}")
        ctx.close()


@case("P04-05")
def test_p04_05_archive_lists_running_session_dependency(a13):
    env = a13
    reset_agents(env)
    sid = create_session(env, agent_id="research", title="p04-05 running")
    env.rec.script = lambda req: ("hold", "p04-05")
    ctx, page = env.new_page()
    try:
        import threading as _th
        th = _th.Thread(target=ws_invoke, args=(env, sid, "p04-05 long running"), daemon=True)
        th.start()
        wait_until(lambda: env.rec.held.get("p04-05", 0) >= 1, timeout=30, what="模型请求进入阻塞")
        open_agents(page, env, agent="research")
        more_action(page, "archive")
        page.wait_for_selector("[role='dialog'] [data-archive-blocked='true']", timeout=10_000)
        items = page.get_by_role("dialog").locator("[data-archive-blocked='true'] li")
        assert any("p04-05 running" in i.inner_text() for i in items.all())
        assert page.get_by_role("dialog").get_by_role("button", name="Archive", exact=True).last.is_disabled()
        page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
        code, body = env.api_raw("POST", "/api/agents/research/archive", {})
        assert code == 409 and body["code"] == "AGENT_ARCHIVE_BLOCKED", (code, body)
        assert [b["id"] for b in body["blocks"]] == [sid], body
        env.rec.release("p04-05")
        th.join(timeout=60)
        assert not th.is_alive()
        # 反例：turn 结束（注册表摘除）后不再阻塞
        wait_until(lambda: env.api("GET", "/api/agents/research/impact")["blocks"] == [], timeout=30, what="在途结束后阻塞清空")
        assert env.api("POST", "/api/agents/research/archive", {})["ok"] is True
    finally:
        env.rec.release("p04-05")
        ctx.close()


@case("P04-05")
def test_p04_05_archive_restore_readonly_history_and_last_usable(a13):
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    try:
        open_agents(page, env, agent="research")
        more_action(page, "archive")
        page.wait_for_selector("[role='dialog'] dl", timeout=10_000)
        dlg = page.get_by_role("dialog")
        assert dlg.locator("[data-archive-blocked='true']").count() == 0
        dlg.get_by_role("button", name="Archive", exact=True).last.click()
        page.wait_for_selector("[role='dialog']", state="detached", timeout=10_000)
        assert "research" not in [a["id"] for a in env.api("GET", "/api/agents")]
        # 归档后无法新建
        n_before = len(env.api("GET", "/api/sessions"))
        code, body = env.api_raw("POST", "/api/sessions", {"project_slug": "a13", "workspace": str(env.tmp_path / "ws"), "title": "x", "agent_id": "research"})
        assert code >= 400 and len(env.api("GET", "/api/sessions")) == n_before, (code, body)
        # 归档条目标记只读：Archived 徽标 + 详情只读 + 无 Start chat
        page.locator("label").filter(has_text="Show archived").click()
        page.wait_for_selector("li[data-agent-id='research']", timeout=5_000)
        page.click("li[data-agent-id='research'] [role='option']")
        page.wait_for_selector("[data-agent-archived='true']")
        assert "Archived" in page.locator("li[data-agent-id='research']").inner_text()
        detail = page.locator("[data-agent-detail]")
        assert page.get_by_role("button", name="Start chat").is_disabled()
        assert "read-only" in detail.inner_text()  # 禁用有原因说明
        identity_tab(page)
        assert page.locator("[id$='-name']").is_disabled()
        # 历史只读：归档期间开过会话不可续聊 —— 先恢复，再建旧会话验证「原 ID 可续聊」
        page.get_by_role("button", name="Restore").click()
        page.wait_for_function("() => document.querySelector('[data-agent-detail]')?.dataset.agentArchived === 'false'", timeout=10_000)
        assert "Archived" not in page.locator("li[data-agent-id='research']").inner_text()
        sid = create_session(env, agent_id="research", title="p04-05 after restore")
        env.rec.script = lambda req: ("text", "restored")
        ev = ws_invoke(env, sid, "p04-05 continue after restore")
        assert not [e for e in ev if e.get("event") == "error"], ev[-3:]
        assert env.api("GET", f"/api/sessions/{sid}")["agent_id"] == "research"
        # 历史只读：再归档后，旧会话续聊被拒（错误指明归档）
        env.api_raw("POST", "/api/agents/research/archive")
        ev = ws_invoke(env, sid, "p04-05 should be refused")
        errs = [e for e in ev if e.get("event") == "error"]
        assert errs, ev[-3:]
        # 最后一个可用角色不允许归档
        env.api_raw("POST", "/api/agents/research/restore")
        for a in ("dev", "writer"):
            if env.api("GET", "/api/agents/default")["id"] == a:
                assert env.api("POST", "/api/agents/research/default")["ok"]
            code, body = env.api_raw("POST", f"/api/agents/{a}/archive")
            assert code == 200, (code, body)
        assert [a["id"] for a in env.api("GET", "/api/agents")] == ["research"]
        code, body = env.api_raw("POST", "/api/agents/research/archive", {})
        assert code == 409 and body["code"] == "AGENT_LAST_USABLE", (code, body)
    finally:
        ctx.close()


@case("P04-06")
def test_p04_06_two_window_conflict_dialog_displays(a13):
    """功能流已由 test_packaged_ui_agents_directory 覆盖；这里补 P04-06 的显示断言：
    未保存提示与版本冲突弹窗分别显示、差异可读、取消后焦点回原控件。"""
    env = a13
    reset_agents(env)
    browser = env.browser()
    try:
        ca, a = env.new_page()
        cb, b = env.new_page()
        for p in (a, b):
            p.goto(env.base + AGENT_URL, wait_until="load")
            p.wait_for_selector("[role='option']")
            open_agents(p, env, agent="research")
            identity_tab(p)
        a.fill("[id$='-name']", "Research A")
        a.wait_for_selector("[data-agent-save]:not([disabled])")
        a.click("li[data-agent-id='writer'] [role='option']")
        dlg = a.get_by_role("dialog")
        dlg.wait_for(timeout=3_000)
        assert "Unsaved changes" in dlg.inner_text()
        assert dlg.locator("table").count() == 0  # 未保存提示 ≠ 版本冲突（无差异表）
        audit_display(env, a, "P04-06", "unsaved-prompt", reach=dlg.get_by_role("button", name="Cancel"))
        dlg.get_by_role("button", name="Cancel").click()
        a.wait_for_selector("[role='dialog']", state="detached")
        assert a.input_value("[id$='-name']") == "Research A"
        a.click("[data-agent-save]")
        wait_saved(a)
        b.fill("[id$='-name']", "Research B")
        b.click("[data-agent-save]")
        b.wait_for_selector("[data-conflict-diff]", timeout=5_000)
        conf = b.get_by_role("dialog")
        assert "Version conflict" in conf.inner_text()
        rows = conf.locator("tbody tr")
        assert rows.count() >= 1 and '"Research A"' in rows.first.inner_text()
        audit_display(env, b, "P04-06", "conflict", reach=conf.get_by_role("button", name="Cancel"))
        conf.get_by_role("button", name="Cancel").click()
        b.wait_for_selector("[data-conflict-diff]", state="detached")
        b.wait_for_function("() => document.activeElement?.hasAttribute('data-agent-save')")
        assert b.input_value("[id$='-name']") == "Research B"
        assert env.api("GET", "/api/agents/research")["name"] == "Research A"
        ca.close()
        cb.close()
    finally:
        browser  # 模块级 browser 由夹具关闭


def set_lang(env: A13Env, lang: str) -> None:
    """界面语言以 settings.language 为真源（挂载后校正 localStorage 镜像）。"""
    env.api("PATCH", "/api/settings", {"language": lang})


def assert_language(page, lang: str) -> None:
    got = page.evaluate("() => document.documentElement.lang")
    assert got.lower().replace("_", "-").startswith(lang.lower()[:2]), (got, lang)


def contrast_key(v: dict) -> tuple:
    """对比度违规的去重键：主题 + 类名 + 字号 + 前景 / 背景实测值（同一系统性问题跨格子只列一条）。"""
    return (tuple(v.get("bg") or ()), tuple(v.get("fg") or ()), v.get("cls"), v.get("size"), round(v.get("cr", 0), 2))


def audit_summary(env: A13Env, *case_ids: str) -> dict:
    """本轮显示审计统计（只读 env.audit_reports，不回读磁盘）：

    ``{build, cells, by_case: {case: {cells, themes, langs, overflow_max, overlaps,
    focus_fail, contrast, contrast_dedup: [...]}}}``；同时落 summary.json 供证据包引用。
    """
    by_case: dict[str, dict] = {}
    for r in env.audit_reports:
        if r["case"] not in case_ids:
            continue
        assert Path(r["shot"]).is_file(), f"显示审计截图缺失 {r['shot']}"
        c = by_case.setdefault(r["case"], {"cells": 0, "themes": set(), "langs": set(), "overflow_max": 0,
                                           "overlaps": 0, "focus_fail": 0, "contrast": 0, "contrast_dedup": {}})
        c["cells"] += 1
        c["themes"].add(r["theme"])
        c["langs"].add(r["lang"])
        c["overflow_max"] = max(c["overflow_max"], r["overflow"])
        c["overlaps"] += len(r["overlaps"])
        c["focus_fail"] += 1 if r["focus"] and not (r["focus"]["o"] or r["focus"]["bs"]) else 0
        c["contrast"] += len(r["low"])
        for v in r["low"]:
            c["contrast_dedup"].setdefault(contrast_key(v), v)
    out = {"build": env.build, "cells": sum(c["cells"] for c in by_case.values()),
           "by_case": {k: {**v, "themes": sorted(v["themes"]), "langs": sorted(v["langs"]),
                           "contrast_dedup": list(v["contrast_dedup"].values())} for k, v in by_case.items()}}
    summary = EVIDENCE_ROOT / env.build[:7] / "summary.json"
    summary.parent.mkdir(parents=True, exist_ok=True)
    # 多个模块文件并行（各自一个进程）时对 summary.json 做「读-合并-写」：flock 串行化，
    # 避免后写者覆盖先写者的用例段。断言本身只读本进程的 env.audit_reports（见上）。
    import fcntl

    with summary.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        try:
            prev = json.loads(fh.read() or "{}")
        except ValueError:
            prev = {}
        merged = {**(prev.get("by_case") or {}), **out["by_case"]}  # 四个文件各写自己的用例段
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"build": env.build, "by_case": merged}, ensure_ascii=False, indent=1))
        fh.flush()
    return out


def assert_no_contrast_issues(env: A13Env, *case_ids: str):
    """显示矩阵跑完后汇总：对比度违规（正文 <4.5:1，大字 <3:1）必须为 0。

    只统计**本轮**（env.audit_reports）；指定用例在本轮没有任何审计记录时直接失败——
    不再回读磁盘，避免把上一次运行 / 上一个构建残留的 audit.jsonl 当成本轮结果
    （既不会误报，也不会凭旧证据蒙混过关）。
    """
    st = audit_summary(env, *case_ids)
    assert st["cells"] > 0, f"本轮没有 {case_ids} 的显示审计记录：需先跑对应显示矩阵（audit_display）"
    bad: list[str] = []
    for cid, c in st["by_case"].items():
        for v in c["contrast_dedup"]:
            n = sum(1 for r in env.audit_reports if r["case"] == cid and any(contrast_key(x) == contrast_key(v) for x in r["low"]))
            bad.append(f"{cid} ×{n}: fg={v.get('fg')} bg={v.get('bg')} cr={v['cr']} size={v['size']} cls={v['cls']!r} 例：{v['text']!r}")
    assert not bad, f"对比度违规 {sum(c['contrast'] for c in st['by_case'].values())} 处，去重 {len(bad)} 类：{sorted(bad)}"


# ---------------------------------------------------------------------------
# P04 显示矩阵：双视口 × 中英 × 浅深 × 200%（每格一条用例；截图按 ID 命名）
# ---------------------------------------------------------------------------

NAME40 = ("QA Release Ops Engineer 长名称角色 ")[:40].ljust(40, "x")  # 40 字角色名


_SEQ = [0]


def _seed_long_role(env: A13Env) -> str:
    reset_agents(env)
    _SEQ[0] += 1
    aid = f"qa-long-{_SEQ[0]}"  # 已删除 id 的目录残留会让同 id 重建 409（registry 设计），每格用新 id
    r = env.api("POST", "/api/agents", {
        "id": aid, "name": NAME40, "description": LONG_DUTY, "system_prompt": ROLE_PROMPT,
        "color": "orange", "provider": "custom", "model": LONG_MODEL, "thinking_effort": "high",
    })
    assert r.get("ok"), r
    return aid


def _st_identity_initial(env, page):
    aid = _seed_long_role(env)
    open_agents(page, env, agent=aid)
    identity_tab(page)
    page.select_option("[id$='-provider']", "custom")
    page.select_option("[id$='-model']", LONG_MODEL)
    return "P04-01", "initial", page.locator("[id$='-effort']")


def _st_identity_unsaved(env, page):
    aid = _seed_long_role(env)
    open_agents(page, env, agent=aid)
    identity_tab(page)
    page.fill("[id$='-name']", NAME40 + " edited")
    page.wait_for_selector("[data-agent-save]:not([disabled])")
    return "P04-01", "edited-unsaved", page.locator("[data-agent-save]")


def _st_keyboard_reorder(env, page):
    reset_agents(env)
    page.goto(env.base + AGENT_URL, wait_until="load")
    page.wait_for_selector("li[data-agent-id]")
    row = page.locator("li[data-agent-id='research'] [role='option']")
    row.focus()
    page.keyboard.press("Alt+ArrowUp")
    wait_until(lambda: env.api("GET", "/api/agents")[0]["id"] == "research", what="键盘排序")
    row.focus()
    return "P04-02", "after-keyboard-reorder", page.locator("li[data-agent-id] [role='option']").last


def _st_clone_dialog(env, page):
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}})
    open_agents(page, env, agent="research")
    more_action(page, "clone")
    page.wait_for_selector("[data-clone-opt]")
    return "P04-03", "clone-dialog", page.get_by_role("dialog").get_by_role("button", name=any_lang("cloneDlg.confirm"), exact=True).last


def _st_draft_preview(env, page):
    reset_agents(env)
    page.goto(env.base + AGENT_URL, wait_until="load")
    page.wait_for_selector("li[data-agent-id]")
    # 路由替身：模拟生成器返回「含写权限的建议」（不调用建议工具、不创建）
    calls: list = []

    def handler(route):
        calls.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "ok": True, "created": False,
            "draft": {"name": "Release Helper", "description": "Runs the weekly release",
                      "system_prompt": "You prepare and ship releases.", "icon": "rocket", "color": "violet",
                      "tools_allow": ["read_file"], "suggested_tools": [
                          {"tool": "read_file", "write": False}, {"tool": "bash", "write": True},
                          {"tool": "git_push", "write": True}]}}))

    page.route("**/api/agents/draft", handler)
    page.click("[data-agent-new]")
    page.click("[data-new-agent-mode='describe']")
    page.fill("[data-agent-job]", "Prepare the weekly release and push tags")
    page.click("[data-agent-generate]")
    page.wait_for_selector("[data-draft-preview='ready']", timeout=10_000)
    assert len(calls) == 1 and len(env.api("GET", "/api/agents")) == 3  # 预览不创建（目录无占位）
    return "P04-04", "draft-preview", page.locator("[data-draft-tool='git_push']")


def _st_archive_default_dialog(env, page):
    reset_agents(env)
    open_agents(page, env, agent="dev")
    more_action(page, "archive")
    page.wait_for_selector("[data-archive-replacement]", timeout=10_000)
    return "P04-05", "archive-default-dialog", page.locator("[data-archive-replacement]")


def _st_archived_readonly(env, page):
    reset_agents(env)
    env.api_raw("POST", "/api/agents/research/archive")
    page.goto(env.base + AGENT_URL, wait_until="load")
    page.wait_for_selector("li[data-agent-id]")
    page.locator("label").filter(has_text=any_lang("showArchived")).click()
    page.click("li[data-agent-id='research'] [role='option']")
    page.wait_for_selector("[data-agent-archived='true']")
    return "P04-05", "archived-readonly", page.get_by_role("button", name=any_lang("restore"), exact=True)


def _st_conflict(env, page):
    reset_agents(env)
    ctx2, b = env.new_page(viewport=(1280, 800), lang="en", theme="dark")
    try:
        for p in (b, page):
            p.goto(env.base + AGENT_URL, wait_until="load")
            p.wait_for_selector("[role='option']")
            open_agents(p, env, agent="research")
            identity_tab(p)
        # 另一窗口先保存 → 本页仍停在旧版本，提交时版本冲突
        b.fill("[id$='-name']", "Research A")
        b.click("[data-agent-save]")
        wait_saved(b)
        page.fill("[id$='-name']", "Research B")
        page.click("[data-agent-save]")
        page.wait_for_selector("[data-conflict-diff]", timeout=5_000)
    finally:
        ctx2.close()
    return "P04-06", "conflict", page.locator("[data-conflict-diff]").locator("xpath=ancestor::*[@role='dialog'][1]").get_by_role("button").last


P04_DISPLAY_STATES = {
    "P04-01-initial": _st_identity_initial,
    "P04-01-edited": _st_identity_unsaved,
    "P04-02-reorder": _st_keyboard_reorder,
    "P04-03-clone": _st_clone_dialog,
    "P04-04-preview": _st_draft_preview,
    "P04-05-archive-dialog": _st_archive_default_dialog,
    "P04-05-archived": _st_archived_readonly,
    "P04-06-conflict": _st_conflict,
}


@pytest.mark.parametrize("state", list(P04_DISPLAY_STATES))
@pytest.mark.parametrize("cell,lang,theme", all_cells())
def test_p04_display_matrix(a13, cell, lang, theme, state):
    """P04 显示验收：初始 / 操作后 / 异常·恢复 三态 × 矩阵；结构问题当场失败，对比度汇总断言。"""
    env = a13
    viewport, scale = cell.values
    ctx, page = env.new_page(viewport=viewport, lang=lang, theme=theme, scale=scale)
    try:
        set_lang(env, lang)
        case_id, state_name, reach = P04_DISPLAY_STATES[state](env, page)
        rep = audit_display(env, page, case_id, f"{state_name}-{cell.id}", reach=reach)
        assert_language(page, lang)
        assert rep["theme"] == theme
    finally:
        ctx.close()


@case("P04-01", "P04-02", "P04-03", "P04-04", "P04-05", "P04-06")
def test_p04_display_contrast_summary(a13):
    assert_no_contrast_issues(a13, *["P04-01", "P04-02", "P04-03", "P04-04", "P04-05", "P04-06"])


@case("P04-01", "P04-02", "P04-03", "P04-04", "P04-05", "P04-06")
def test_p04_audit_method_selfcheck(a13):
    """审计方法自检（对照页：已知答案的合成 HTML）。矩阵结论可信的前提：

    1. 暗色主题页面底色取 --base，不再兜底成白色（#62626e 文字在暗底是 3.0:1，在白底是 5.6:1）；
    2. 半透明背景层逐层叠加（紫字压在 bg-violet/10 之上，底色是叠出来的淡紫而非纯卡片色）；
    3. 半透明前景合成后再算（rgba(0,0,0,.3) 在白底上 ≈2.1:1，必须被记为违规而不是跳过）；
    4. 祖先 opacity 连乘进前景（opacity .4 的黑字在白底上 ≈2.9:1）；
    5. display:none / sr-only 不计；
    6. 浅色主题底色取浅色 --base；容器内取最近的不透明层。"""
    env = a13
    ctx, page = env.new_page()
    try:
        page.set_content(
            """<!doctype html><html><head><style>
            :root{--base:10 10 15;--card:21 21 29}
            .sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
            </style></head><body>
            <p id="dark" style="color:rgb(98 98 110)">dark faint</p>
            <div style="background:rgb(139 92 246 / 0.1)"><p id="tint" style="color:#8b5cf6">tinted</p></div>
            <div style="background:#fff"><p id="afg" style="color:rgba(0,0,0,.3)">alpha fg</p>
            <div id="wrap" style="opacity:.4"><p id="aop" style="color:#000">ancestor opacity</p></div>
            <p id="hidden" style="display:none;color:#000">hidden</p>
            <p class="sr-only" style="color:#000">sr only</p></div>
            <p id="lbase" style="color:#fff;margin:0">light base</p>
            </body></html>"""
        )
        rep = page.evaluate(_AUDIT_JS)
        assert rep["theme"] == "dark" and rep["unparsed"] == 0 and rep["bgImage"] == 0
        low = {v["text"]: v for v in rep["low"]}
        assert len(low) == 4, low
        # #62626e 对暗底 (10,10,15) 是 3.27:1；若错把底色兜底成白色会算成 5.6:1 而漏报
        assert 3.2 <= low["dark faint"]["cr"] <= 3.4 and low["dark faint"]["bg"] == [10, 10, 15], low["dark faint"]
        # 底色 = 10% 紫叠到暗底：(10,10,15) + .1*((139,92,246)-(10,10,15)) ≈ (23,18,38)
        # 紫字压在淡紫底上 ≈4.1:1（旧方法忽略淡底、按纯卡片算成 4.3~6:1）
        assert low["tinted"]["bg"] == [23, 18, 38] and 3.9 <= low["tinted"]["cr"] <= 4.3, low["tinted"]
        assert low["alpha fg"]["fg"] == [179, 179, 179] and 2.0 <= low["alpha fg"]["cr"] <= 2.2, low["alpha fg"]
        assert low["ancestor opacity"]["fg"] == [153, 153, 153] and 2.8 <= low["ancestor opacity"]["cr"] <= 3.0, low["ancestor opacity"]
        page.evaluate("() => { document.documentElement.classList.add('light'); document.documentElement.style.setProperty('--base', '248 248 250'); }")
        rep = page.evaluate(_AUDIT_JS)
        assert rep["theme"] == "light"
        low = {v["text"]: v for v in rep["low"]}
        assert "dark faint" not in low  # #62626e 在白底容器内是 5.6:1：白底容器优先于 --base
        assert low["light base"]["bg"] == [248, 248, 250]  # 容器外：底色取浅色 --base token
    finally:
        ctx.close()
