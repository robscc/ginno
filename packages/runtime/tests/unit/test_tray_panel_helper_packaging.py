"""托盘 Rune helper 的打包契约（2026-12-21）。

背景：`#631` 删掉进程内 objc2 面板后，左键面板唯一实现是独立进程
`crates/tray-panel-helper` 的 Rune helper。桌面壳按发现梯子取二进制：
`GINNO_TRAY_PANEL_HELPER` → `<resource_dir>/resources/ginno-tray-panel-helper`
→ dev checkout `target/{debug,release}`。发布包既没有 env override 也没有
dev checkout，所以 helper 必须真的被 `bundle.resources` 收进
`Ginno.app/Contents/Resources/resources/`；否则每次左键都静默降级成
「打开主窗口」，用户看到的就是「点 tray 没面板」。

本测试把「tauri.conf.json 收 helper + make app 先构建并 stage 它」钉在 CI 上。
"""

from __future__ import annotations

import json
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
_CONF = _REPO_ROOT / "apps" / "desktop" / "tauri.conf.json"
_PACK_CONF = _REPO_ROOT / "apps" / "desktop" / "tauri.package.conf.json"
_MAKEFILE = _REPO_ROOT / "Makefile"


def test_package_overlay_bundles_tray_panel_helper():
    """`make app` 的 --config 叠加必须包含 helper，且不能丢掉基础 resources。"""
    if not _CONF.exists() or not _PACK_CONF.exists():
        return
    base = json.loads(_CONF.read_text(encoding="utf-8"))["bundle"]["resources"]
    overlay = json.loads(_PACK_CONF.read_text(encoding="utf-8"))["bundle"]["resources"]
    assert "resources/ginno-tray-panel-helper" in overlay, (
        "tauri.package.conf.json 的 bundle.resources 缺少 resources/ginno-tray-panel-helper："
        f"当前 {overlay!r}。少了它，rune_panel::discover_binary 在发布包内找不到 helper，"
        "托盘左键会退化为打开主窗口。"
    )
    missing = [r for r in base if r not in overlay]
    assert not missing, (
        "--config 叠加会整组替换资源数组：tauri.package.conf.json 漏了基础配置里的 "
        f"{missing!r}（当前 {overlay!r}）"
    )
    # 基础配置不能引用 helper：tauri-build 在编译期校验资源路径存在，新 checkout
    # 还没构建 helper 时 `cargo check` / dev 会因为找不到文件直接失败。
    assert "resources/ginno-tray-panel-helper" not in base, (
        "tauri.conf.json 不应直接列 helper：它只在 `make app` 里由 "
        "tauri.package.conf.json 叠加进去，否则新 checkout 的 cargo check 会报 "
        "resource path `resources/ginno-tray-panel-helper` doesn't exist"
    )


def test_make_app_builds_and_stages_tray_panel_helper():
    """`make app` 的并行段必须先构建 release helper 并 stage 进 resources。"""
    if not _MAKEFILE.exists():
        return
    text = _MAKEFILE.read_text(encoding="utf-8")
    target_line = next(
        (line for line in text.splitlines() if line.startswith("app-impl:")),
        "",
    )
    assert "tray-panel-helper-bundle" in target_line, (
        f"Makefile 的 app-impl 依赖缺少 tray-panel-helper-bundle：{target_line!r}"
    )
    assert "resources/ginno-tray-panel-helper" in text, (
        "Makefile 里找不到 helper 的 staging 目标路径 "
        "apps/desktop/resources/ginno-tray-panel-helper"
    )
    assert "--config tauri.package.conf.json" in text, (
        "Makefile 的 tauri build 没有叠加 tauri.package.conf.json，发布包不会收进 tray panel helper"
    )
