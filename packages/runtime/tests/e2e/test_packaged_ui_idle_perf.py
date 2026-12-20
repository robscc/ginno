"""Packaged-UI e2e: 空闲态性能治理（2026-11-15 性能审计 P0）。

真机 sample 实锤：空闲态主 WebContent 仍以 ~46 次/秒逐帧渲染，根因是
终态/停车态子代理的鸭子无限动画（收起节头也常驻）与右栏隐藏 pill 的
pulse 徽标。本用例在真实浏览器里验证治理后的渲染契约：

1. 子代理跑完（fake LLM 脚本）→ 运行页签委派板的 done 节头鸭**静态**：
   .gd-sway/.gd-badge/.gd-float/.gd-roll/.gd-hue 零挂载（旧版 done 鸭
   挂 sway+badge 无限动画，收起也渲染）；
2. 右栏折叠态隐藏 pill（opacity-0 常驻 DOM）内**无** pulse 徽标；
   hover 边缘条 toolbar 正常滑出（条件渲染不破坏交互）；
3. CSS 契约：.animate-pulse-finite 迭代 3 次后静态；.gd-sway 类已无
   无限动画定义（探针节点 computed style）。

范式同 test_packaged_ui_context_panel：独立端口 + 独立 GINNO_HOME +
GINNO_FAKE_LLM 脚本，不碰真运行时数据。
"""

import pytest
import test_packaged_ui_tasks_overview as smoke

from ginno_runtime import jsonx as json

pytestmark = pytest.mark.e2e


# 注意：fake 脚本按会话重放（每个子代理从 turn1 重新消费）→ spawn 会
# 嵌套繁殖，被 subagent 深度帽截断后全部终态。主会话直接子代理数不保证
# ≥2，但 SubagentBoard 单桶也渲染节头鸭，足够验证静态契约。
_SCRIPTS = [
    {
        "content": "",
        "tool_calls": [
            {"name": "spawn_subagent", "args": {"goal": "Say alpha and stop.", "agent_type": "implementer", "acceptance": "alpha reported"}},
            {"name": "spawn_subagent", "args": {"goal": "Say beta and stop.", "agent_type": "implementer", "acceptance": "beta reported"}},
        ],
    },
    {"content": "alpha done."},
    {"content": "beta done."},
    {"content": "Main turn done."},
]


def test_packaged_ui_idle_static_duck_and_dock(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    scripts_file = tmp_path / "scripts.json"
    scripts_file.write_text(json.dumps(_SCRIPTS))
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts_file))
    sidecar = smoke._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            page.goto(f"http://127.0.0.1:{sidecar.port}/", wait_until="load")

            ta = page.locator("textarea").first
            ta.click()
            ta.fill("spawn two workers for idle-perf e2e")
            ta.press("Enter")

            # 终态委派在既有「运行」页签回看。按板内状态等待，不依赖动画时序。
            expect(page.get_by_role("button", name="Toggle details panel")).to_be_visible()
            smoke._open_running_tab(page)
            board = page.locator("[data-session-subagents]")
            board_btn = board.get_by_role("button").filter(has_text="🧭")
            expect(board).to_contain_text("Completed", timeout=30_000)
            expect(board).not_to_contain_text("Running", timeout=30_000)
            if board_btn.get_attribute("aria-expanded") == "false":
                board_btn.click()

            # 1) 终态鸭静态：无限动画类零挂载（旧版 done 挂 gd-sway+gd-badge）。
            expect(board.locator(".ginno-duck").first).to_be_visible()
            expect(board.locator(".gd-sway, .gd-badge, .gd-float, .gd-roll, .gd-hue")).to_have_count(0)

            # 2) 折叠态隐藏 pill 无 pulse 徽标；hover 滑出交互不破坏。
            page.get_by_role("button", name="Collapse panel", exact=True).click()
            toolbar = page.locator('[role="toolbar"][aria-label="Right panel"]')
            expect(toolbar).to_have_attribute("aria-hidden", "true")
            expect(toolbar.locator(".animate-pulse, .animate-pulse-finite")).to_have_count(0)
            page.get_by_role("button", name="Expand right panel", exact=True).hover()
            expect(toolbar).to_have_attribute("aria-hidden", "false")
            page.mouse.move(640, 400)
            expect(toolbar).to_have_attribute("aria-hidden", "true")

            # 3) CSS 契约探针：finite pulse 迭代 3 次；gd-sway 不再定义动画
            css = page.evaluate(
                """() => {
                    const mk = (cls) => {
                        const el = document.createElement('span');
                        el.className = cls;
                        document.body.appendChild(el);
                        const cs = getComputedStyle(el);
                        const out = { name: cs.animationName, iter: cs.animationIterationCount };
                        el.remove();
                        return out;
                    };
                    return { finite: mk('animate-pulse-finite'), sway: mk('gd-sway') };
                }"""
            )
            assert css["finite"]["iter"] == "3", f"finite pulse must iterate 3 times: {css}"
            assert css["finite"]["name"] != "none", "finite pulse keyframes must exist"
            assert css["sway"]["name"] == "none", (
                f"gd-sway infinite animation must be gone from CSS: {css}"
            )
            browser.close()
    finally:
        sidecar.stop()