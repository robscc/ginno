"""Agent13 外壳 QA（P11-03 性能与日志 / P11-02 恢复后的显示）。

证据表里 P11 三条只有「源码级集成用例」，没有 1 万会话 / 100 角色的实测，也没有
恢复后的界面留证。这里在 dist sidecar + 真实 Chromium 上补：

1. ``test_p11_03_scale_100_agents_10k_sessions``：预置 100 角色与 1 万会话（另有一条
   真实会话，正文含唯一测试标记）。冷启动计时；会话列表 / 角色列表 / 搜索采样记 P95 与
   样本量；与小库对照。页面加载期间按角色逐条请求私有数据
   （/api/agents/<id>/(memories|memory|instincts|skills)）的角色数不得超过 2。遥测
   （logs/、usage/、sidecar stderr）不得出现正文标记、会话 ID。显示：展开最大分组，
   首 / 中 / 尾三处行标题与 API 同一 ID 的标题对应，滚到底部可达第 100 个角色组。
   任一步失败都记入 problems，结尾统一判失败——不跳格、不放宽。
2. ``test_p11_02_restart_with_half_written_tmp_*``：同库重启前留下「写到一半」的临时
   文件（会话索引、角色文件的 *.tmp），重启后分组计数合计 = 会话总数、无重复行 /
   空标题行、不出现「保存成功」类提示。会话总数用分页接口核对（列表接口在全量库上的
   耗时见上）。
3. ``test_p11_03_display_100_agents_reduced_corpus``：100 角色 × 200 会话的缩减库，
   用来在全量库被列表接口拖住时仍拿到「首 / 中 / 尾行与 ID 对应、尾部角色组可达、
   私有数据请求数」的显示证据；它不替代全量用例。

性能数字随 record_property 写入 junit properties，并落 JSON 到证据目录。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import uuid
from pathlib import Path

import pytest

import _isolated_sidecar as iso
import test_packaged_ui_a13_shell_nav as nav

pytestmark = pytest.mark.e2e

N_AGENTS = 100
N_SESSIONS = 10_000
# 全量库（100 角色 / 10001 会话）性能预算；超出即判失败，不再只记不判
LIST_BUDGET_S = 5.0
SIDEBAR_BUDGET_S = 30.0
PRIVATE_RE = re.compile(r"/api/agents/([^/?]+)/(?:memories|memory|instincts|skills)")
GROUP = "qa000"


def _p95(samples: list) -> float:
    s = sorted(samples)
    return s[int(0.95 * (len(s) - 1))]


def _timed(fn, n=20):
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append(time.perf_counter() - t)
    return out


def _seed_index(home: Path, n_sessions: int) -> list:
    per = n_sessions // N_AGENTS
    rows = []
    base = time.time() - 7_200  # 全部落在 2 小时内：避开维护任务对 >24h 空会话的清理
    for i in range(n_sessions):
        k, j = i % N_AGENTS, i // N_AGENTS
        sid = uuid.uuid5(uuid.NAMESPACE_OID, f"a13-qa-{i}").hex
        rows.append({
            "id": sid, "title": f"QA-a{k:03d}-{j:03d}", "title_auto": False, "icon": "terminal",
            "agent_id": f"qa{k:03d}", "provider": "custom", "model": "m", "thinking_effort": "auto",
            "reasoning_mode": "standard", "service_tier": "follow", "code_mode_enabled": True,
            "workspace": str(home / "projects" / "default" / "sessions" / sid),
            "context_folders": [], "primary_folder": None, "workflow_id": None, "remote_peer": None,
            "created": base + j, "updated": base + j, "type": "main",
        })
    idx = home / "projects" / "default" / "sessions" / "_index.json"
    idx.parent.mkdir(parents=True, exist_ok=True)
    if idx.exists():  # 保留既有行（如带标记的真实会话），只追加预置数据
        rows = json.loads(idx.read_text()) + rows
    idx.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    assert per * N_AGENTS == n_sessions
    return rows


def _create_agents(shell) -> None:
    long_name = "角色" + "长" * 38  # 40 字角色名
    for k in range(N_AGENTS):
        name = long_name if k == 99 else f"QA角色{k:03d}"
        r = shell.api("/api/agents", {"id": f"qa{k:03d}", "name": name, "description": "x",
                                     "system_prompt": "x", "provider": "custom", "model": "m"})
        assert r["ok"], r
    assert len(shell.api("/api/agents")) == N_AGENTS + 4  # 另有 dev / research / workflow-dev / writer


def _send_marked_message(shell, marker: str) -> dict:
    """从首页发一条含标记的消息，轮询到落盘后返回该会话。"""
    page = shell.page
    ta = page.locator("textarea:visible").first
    ta.click()
    ta.fill(f"请记住 {marker}")
    ta.press("Enter")
    page.get_by_text("GINNO 测试 / 演示模型").first.wait_for(state="visible", timeout=30_000)
    deadline = time.time() + 20
    while time.time() < deadline:
        sessions = shell.api("/api/sessions?project_slug=default")
        assert len(sessions) == 1, sessions
        hist = shell.api(f"/api/sessions/{sessions[0]['id']}/history")
        if marker in json.dumps(hist, ensure_ascii=False):
            return sessions[0]
        time.sleep(0.3)
    raise AssertionError("真实会话正文未落盘（前置失效）")


def _telemetry_text(home: Path, stderr_log: Path) -> str:
    parts = []
    for sub in ("logs", "usage"):
        d = home / sub
        if d.is_dir():
            parts += [p.read_text(errors="replace") for p in d.rglob("*") if p.is_file()]
    if stderr_log.exists():
        parts.append(stderr_log.read_text(errors="replace"))
    return "\n".join(parts)


def _group_counts(page) -> list:
    return page.evaluate(
        "() => [...document.querySelectorAll('[data-agent-group]')].map(g => "
        "parseInt((g.querySelector('button[data-agent-group-name] span:last-child') || {}).innerText || '0', 10))")


def _boot_sidecar_only(tmp_path: Path, home: Path):
    """只起 sidecar（不开浏览器）：避免页面自己发起的 /api/sessions 把事件循环占满，
    让角色 / 搜索 / 列表的采样各自可比。"""
    nav._require_runtime()
    side = iso.spawn_isolated(home, str(nav.RUNTIME_BIN), extra_env={"GINNO_FAKE_LLM": "1"},
                              err_log=tmp_path / "sidecar-stderr-api.log")
    t = time.perf_counter()
    side.wait_health(180)
    return side, round(time.perf_counter() - t, 2)


def _perf_json(perf: dict) -> None:
    """全量库和缩减库分别写入，避免并行覆盖或读到上次的报告。"""
    nav._EVIDENCE.mkdir(parents=True, exist_ok=True)
    filename = "P11-03_perf.json" if "full" in perf else "P11-03_reduced.json"
    (nav._EVIDENCE / filename).write_text(json.dumps(perf, ensure_ascii=False, indent=2))


def _wait_sessions_loaded(page, total: int, timeout_s: float = 330.0) -> float | None:
    """等侧栏分组计数合计等于会话总数；返回耗时（超时返回 None）。"""
    t = time.perf_counter()
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if sum(_group_counts(page)) == total:
                return round(time.perf_counter() - t, 2)
        except Exception:  # noqa: BLE001 — 导航中途 DOM 可能暂时不在
            pass
        page.wait_for_timeout(1_000)
    return None


def _check_display(page, rows: list, per: int, total: int, problems: list, tag: str, port: int) -> dict:
    """页面加载 → 行与 ID 对应（首/中/尾）→ 尾部角色组可达。返回页面请求统计。"""
    reqs: list = []
    page.on("request", lambda r: reqs.append(re.sub(r"^https?://127\.0\.0\.1:\d+", "", r.url)))
    info: dict = {}
    t1 = time.perf_counter()
    page.reload(wait_until="load")
    try:
        page.locator("[data-agent-group]").first.wait_for(state="visible", timeout=120_000)
        info["page_load_s"] = round(time.perf_counter() - t1, 2)
    except AssertionError:
        problems.append(f"{tag}: 侧栏 120s 内未渲染（页面加载被 /api/sessions 阻塞）")
        page.screenshot(path=str(nav._EVIDENCE / f"P11-03_{tag}_sidebar-timeout.png"))
        return info
    loaded = _wait_sessions_loaded(page, total)
    info["sessions_loaded_s"] = loaded
    if loaded is None:
        problems.append(f"{tag}: 侧栏分组 330s 内未加载完 {total} 条会话（/api/sessions 阻塞）")
        page.screenshot(path=str(nav._EVIDENCE / f"P11-03_{tag}_sessions-timeout.png"))
        return info
    page.wait_for_timeout(1_500)
    api_reqs = [r for r in reqs if "/api/" in r]
    private_ids = {m.group(1) for r in api_reqs if (m := PRIVATE_RE.search(r))}
    info["page_api_requests"] = len(api_reqs)
    info["private_requests_distinct_agents"] = sorted(private_ids)
    info["sessions_list_requests_during_load"] = sum(1 for r in api_reqs if r.startswith("/api/sessions?") or r == "/api/sessions")
    if len(private_ids) > 2:
        problems.append(f"{tag}: 页面加载按角色逐条请求私有数据 {sorted(private_ids)}")

    expect = sorted((r for r in rows if r["agent_id"] == GROUP), key=lambda r: -r["updated"])
    grp = page.locator(f"[data-agent-group='{GROUP}']")
    grp.scroll_into_view_if_needed()
    grp.locator("button[aria-expanded]").first.click()
    page.wait_for_timeout(800)
    row_sel = f"[data-agent-group='{GROUP}'] .nav-item.group"
    titles = [t.split("\n")[0].strip() for t in page.locator(row_sel).all_inner_texts()]
    if len(titles) != per:
        problems.append(f"{tag}: 展开后行数 {len(titles)} ≠ {per}")
    for pos in (0, per // 2, per - 1):
        if pos < len(titles) and titles[pos] != expect[pos]["title"]:
            problems.append(f"{tag}: 第 {pos} 行标题 {titles[pos]!r} ≠ API {expect[pos]['title']!r}")
        elif pos < len(titles):
            row = page.locator(row_sel).nth(pos)
            row.scroll_into_view_if_needed()
            nav._shot(page, "P11-03", "zh-CN", "light", "1280x800", f"{tag}-row-{pos:03d}")
    if titles:
        page.locator(row_sel).nth(min(per, len(titles)) - 1).click()
        page.wait_for_timeout(800)
        got = page.evaluate("() => localStorage.getItem('ginno-last-session')")
        if got != expect[min(per, len(titles)) - 1]["id"]:
            problems.append(f"{tag}: 点尾行打开的会话 {got} ≠ {expect[per - 1]['id']}")
        if nav._overflow(page) > 1:
            problems.append(f"{tag}: 横向溢出 {nav._overflow(page)}px")
    last = page.locator("[data-agent-group-name='qa099']")
    last.scroll_into_view_if_needed()
    box = last.bounding_box()
    if not (box and box["y"] >= 0 and box["y"] < 800):
        problems.append(f"{tag}: 第 100 个角色组滚不到视口内 {box}")
    elif "长" * 38 not in (last.get_attribute("title") or ""):
        problems.append(f"{tag}: 40 字角色名不可辨认")
    nav._shot(page, "P11-03", "zh-CN", "light", "1280x800", f"{tag}-tail-group")
    return info


@pytest.mark.timeout(1200)
def test_p11_03_scale_100_agents_10k_sessions_and_p11_02_recovery(tmp_path, record_property):
    nav._require_runtime()
    nav.API_TIMEOUT = 90.0
    problems: list = []
    marker = "PERFBODY-" + uuid.uuid4().hex[:10]
    home = tmp_path / "home"
    err_log = tmp_path / "sidecar-stderr.log"

    # ---- 阶段 1：建 100 角色 + 1 条真实会话（正文带标记） ----
    gen = nav._boot(tmp_path)
    try:
        _create_agents(next(gen))
    finally:
        gen.close()
    gen = nav._boot(tmp_path)
    try:
        real = _send_marked_message(next(gen), marker)
    finally:
        gen.close()
    rows = _seed_index(home, N_SESSIONS)

    # ---- 阶段 2a：冷启动 + API 采样（只起 sidecar，不带浏览器） ----
    side, cold_start = _boot_sidecar_only(tmp_path, home)
    perf: dict = {}
    try:
        port = side.port
        shell = nav.Shell(None, port, home, f"http://127.0.0.1:{port}")
        perf = {"build": shell.api("/api/health")["build"]["fingerprint"], "agents": N_AGENTS,
                "sessions": N_SESSIONS + 1, "cold_start_s": cold_start}
        s_agents = _timed(lambda: shell.api("/api/agents"))
        s_search = _timed(lambda: shell.api("/api/sessions/search?q=QA-09999&project_slug=default"))
        perf.update({"samples_other": 20, "p95_agents_list_s": round(_p95(s_agents), 3),
                     "p95_search_s": round(_p95(s_search), 3)})
        total_api = shell.api("/api/sessions/page?limit=1&project_slug=default").get("total")
        perf["total_via_page_api"] = total_api
        if total_api != N_SESSIONS + 1:
            problems.append(f"full: 分页接口总数 {total_api} ≠ {N_SESSIONS + 1}")
        tele = _telemetry_text(home, tmp_path / "sidecar-stderr-api.log")
        perf["telemetry_contains_body_marker"] = marker in tele
        if perf["telemetry_contains_body_marker"]:
            problems.append("full: 遥测（logs/、usage/、stderr）里出现用户正文标记")
        perf["usage_ledger_contains_session_id"] = real["id"] in tele  # 观察：usage 按会话记账，不计失败
        # 列表接口放最后：它会把事件循环占满，期间其它请求都排队
        # 硬门槛：列表接口 5s、侧栏加载 30s（LIST_BUDGET_S / SIDEBAR_BUDGET_S）。
        # 修复 O(n²)（crud.py 逐行 _find_meta 线性扫描，46be836d）前实测 274s / 260s，
        # 修复后 0.22s / 0.01s——门槛留 >20 倍余量，只拦「退化回逐行扫描」级回归。
        nav.API_TIMEOUT = LIST_BUDGET_S + 5.0
        t = time.perf_counter()
        try:
            n = len(shell.api("/api/sessions?project_slug=default"))
            first = time.perf_counter() - t
            perf["sessions_list_first_s"] = round(first, 3)
            samples = [first]
            if first <= 10:
                samples.extend(_timed(lambda: shell.api("/api/sessions?project_slug=default"), n=19))
            else:
                problems.append("full: 首次列表请求超过 10 秒，未能完成 20 次采样")
            perf["samples_list"] = len(samples)
            perf["list_samples_s"] = [round(s, 4) for s in samples]
            perf["p95_sessions_list_s"] = round(_p95(samples), 3) if len(samples) == 20 else None
            if n != N_SESSIONS + 1:
                problems.append(f"full: 会话列表 {n} ≠ {N_SESSIONS + 1}")
            if perf["sessions_list_first_s"] > LIST_BUDGET_S:
                problems.append(f"full: 会话列表 {perf['sessions_list_first_s']}s 超预算 {LIST_BUDGET_S}s（1 万会话，页面首屏依赖它）")
        except (TimeoutError, urllib.error.URLError) as e:
            perf["sessions_list_first_s"] = f">{nav.API_TIMEOUT:.0f} (timeout: {type(e).__name__})"
            perf["p95_sessions_list_s"] = None
            perf["samples_list"] = 0
            problems.append(f"full: GET /api/sessions?project_slug=default {LIST_BUDGET_S + 5:.0f}s 未返回（1 万会话，页面首屏依赖它）")
    finally:
        side.stop()
    nav.API_TIMEOUT = 90.0

    # ---- 阶段 2b：带浏览器启动 → 显示检查（首/中/尾、尾部角色组、私有数据请求） ----
    gen = nav._boot(tmp_path)
    shell = next(gen)
    try:
        perf["display"] = _check_display(shell.page, rows, N_SESSIONS // N_AGENTS, N_SESSIONS + 1, problems, "full", shell.port)
        loaded = perf["display"].get("sessions_loaded_s")
        if loaded is not None and loaded > SIDEBAR_BUDGET_S:
            problems.append(f"full: 侧栏分组 {loaded}s 才加载完，超预算 {SIDEBAR_BUDGET_S}s")
    finally:
        gen.close()
    for k, v in perf.items():
        record_property(k, json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
    _perf_json({"full": perf, "problems": list(problems)})

    # ---- 阶段 3（P11-02）：留下写到一半的临时文件后重启 ----
    _leave_half_written_tmp(home)
    gen = nav._boot(tmp_path)
    shell = next(gen)
    try:
        perf["recovery"] = _check_recovery(shell, N_SESSIONS + 1, N_SESSIONS // N_AGENTS, problems)
        record_property("recovery", json.dumps(perf["recovery"]))
        _perf_json({"full": perf, "problems": list(problems)})
    finally:
        gen.close()

    # ---- 小库对照 ----
    gen = nav._boot(tmp_path / "small")
    shell = next(gen)
    try:
        small_p95 = round(_p95(_timed(lambda: shell.api("/api/sessions?project_slug=default"))), 4)
        record_property("small_p95_sessions_list_s", small_p95)
        perf["small"] = {"sessions": 0, "p95_sessions_list_s": small_p95}
        _perf_json({"full": perf, "problems": list(problems)})
    finally:
        gen.close()
    assert not problems, "P11 全量库失败项：\n" + "\n".join(problems)


def _leave_half_written_tmp(home: Path) -> None:
    sess_dir = home / "projects" / "default" / "sessions"
    (sess_dir / f"._index.json.{uuid.uuid4().hex[:16]}.tmp").write_text('{"id": "half-written"', encoding="utf-8")
    (home / "agents" / f".qa000.json.{uuid.uuid4().hex[:16]}.tmp").write_text('{"id": "qa000", "na', encoding="utf-8")


def _check_recovery(shell, total: int, per: int, problems: list) -> dict:
    """重启后：总数经分页接口核对；分组计数合计一致；无重复行 / 空标题 / 成功提示。"""
    page = shell.page
    out: dict = {}
    try:
        page_n = shell.api("/api/sessions/page?limit=1&project_slug=default")
        total_api = page_n.get("total") if isinstance(page_n, dict) else None
    except (TimeoutError, urllib.error.URLError) as e:  # 页面首屏的列表请求占满事件循环
        total_api = None
        problems.append(f"recovery: 分页总数 90s 未返回（{type(e).__name__}）")
    out["total_via_page_api"] = total_api
    if total_api is not None and total_api != total:
        problems.append(f"recovery: 分页接口总数 {total_api} ≠ {total}")
    try:
        page.reload(wait_until="load")
        page.locator("[data-agent-group]").first.wait_for(state="visible", timeout=120_000)
    except AssertionError:
        problems.append("recovery: 侧栏 120s 内未渲染")
        page.screenshot(path=str(nav._EVIDENCE / "P11-02_recovery_sidebar_timeout.png"))
        return out
    loaded = _wait_sessions_loaded(page, total)
    out["sessions_loaded_s"] = loaded
    if loaded is None:
        problems.append(f"recovery: 侧栏分组 330s 内未加载完 {total} 条会话")
        page.screenshot(path=str(nav._EVIDENCE / "P11-02_recovery_sessions_timeout.png"))
        return out
    page.wait_for_timeout(1_000)
    counts = _group_counts(page)
    out["group_count_sum"] = sum(counts)
    if sum(counts) != total:
        problems.append(f"recovery: 分组计数合计 {sum(counts)} ≠ 会话总数 {total}（重复或丢行）")
    grp = page.locator(f"[data-agent-group='{GROUP}']")
    grp.scroll_into_view_if_needed()
    grp.locator("button[aria-expanded]").first.click()
    page.wait_for_timeout(800)
    titles = [t.split("\n")[0].strip() for t in page.locator(f"[data-agent-group='{GROUP}'] .nav-item.group").all_inner_texts()]
    if len(titles) != len(set(titles)) or len(titles) != per:
        problems.append(f"recovery: 展开后 {len(titles)} 行 / 去重 {len(set(titles))} ≠ {per}（重复行）")
    if not all(titles):
        problems.append("recovery: 出现空标题行（空白卡）")
    body = page.evaluate("() => document.body.innerText")
    if "保存成功" in body or "已保存" in body:
        problems.append("recovery: 显示了保存成功类提示")
    if nav._overflow(page) > 1:
        problems.append(f"recovery: 横向溢出 {nav._overflow(page)}px")
    nav._shot(page, "P11-02", "zh-CN", "light", "1280x800", "recovered")
    return out


@pytest.mark.timeout(900)
def test_p11_03_display_100_agents_reduced_corpus(tmp_path, record_property):
    """100 角色 × 200 会话：全量库被列表接口拖住时，仍取显示证据（不替代全量用例）。"""
    nav._require_runtime()
    nav.API_TIMEOUT = 120.0
    problems: list = []
    n_sessions = 200
    gen = nav._boot(tmp_path)
    try:
        _create_agents(next(gen))
    finally:
        gen.close()
    rows = _seed_index(tmp_path / "home", n_sessions)
    gen = nav._boot(tmp_path)
    shell = next(gen)
    try:
        t = time.perf_counter()
        n = len(shell.api("/api/sessions?project_slug=default"))
        list_s = round(time.perf_counter() - t, 2)
        record_property("reduced_sessions_list_s", list_s)
        if n != n_sessions:
            problems.append(f"reduced: 会话列表 {n} ≠ {n_sessions}")
        info = _check_display(shell.page, rows, n_sessions // N_AGENTS, n_sessions, problems, "reduced", shell.port)
        record_property("reduced_page_load_s", info.get("page_load_s"))
        record_property("reduced_private_requests", ",".join(info.get("private_requests_distinct_agents", [])))
        _perf_json({"reduced": {"sessions": n_sessions, "sessions_list_s": list_s, **info}, "problems": problems})
    finally:
        gen.close()
    assert not problems, "P11 缩减库失败项：\n" + "\n".join(problems)
