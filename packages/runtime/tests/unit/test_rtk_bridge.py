"""rtk 零分发集成单测（tools/rtk_bridge.py）。

覆盖：有 rtk 时白名单重写 / 无 rtk 原样 / 复合命令不重写 / 开关关闭不重写 /
检测缓存与弱校验 / bash 工具端到端接线。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ginno_runtime.tools import rtk_bridge
from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.tools.rtk_bridge import detect_rtk, reset_rtk_cache, rewrite

pytestmark = pytest.mark.unit

# rewrite 用绝对路径调用 rtk（裸名在最小 PATH 环境会 exit 127）——
# 单测断言的前缀即 _install_rtk mock 的 which 返回值。
_RTK = "/opt/homebrew/bin/rtk"


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch, tmp_path):
    """每测试重置检测缓存，并把 settings 指到临时目录。"""
    reset_rtk_cache()
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: tmp_path / "settings.json")
    yield
    reset_rtk_cache()


def _install_rtk(monkeypatch, version_output="rtk 0.42.1\n"):
    """模拟已装 rtk：shutil.which 命中 + --version 输出符合弱校验。"""
    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: "/opt/homebrew/bin/rtk" if name == "rtk" else None)
    monkeypatch.setattr(
        rtk_bridge.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0] if a else [], 0, stdout=version_output, stderr=""),
    )


@pytest.fixture
def rtk_installed(monkeypatch):
    _install_rtk(monkeypatch)


# ---- rewrite：白名单命中 ----


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git status --porcelain",
        "git diff",
        "git log --oneline -5",
        "pytest -q",
        "npm test",
        "pnpm test",
        "docker ps",
        "ls",
        "ls -la",
        "tree",
        "cargo build",
        "cargo test -q",
        "go test ./...",
        "kubectl get pods",
        "kubectl pods",
        "gh pr list",
        "gh pr status",
        # 2026-11-07 rtk 1.1.0 实测加白（见 _RTK_WHITELIST 注释的逐条结论）
        "find . -name '*.py'",
        "diff a.txt b.txt",
        "diff -u a.txt b.txt",
    ],
)
def test_rewrite_whitelisted_commands(rtk_installed, cmd):
    assert rewrite(cmd) == f"{_RTK} {cmd}"


@pytest.mark.parametrize(
    "cmd",
    [
        "git push",  # 白名单外 git 子命令
        "git commit -m x",
        "terraform plan",  # rtk 无 terraform 子命令（0.42.1/1.1.0 实测）
        "kubectl logs x",  # 白名单外 kubectl 子命令
        "gh issue list",  # 白名单外 gh 子命令（保守）
        # rtk 1.1.0 实测不加白（见模块注释）：err/summary 是吞 stdout 的
        # runner 形态，test/read 与 shell 内建同名会被改写破坏语义，
        # log 是 macOS 系统 log 代理非文件日志过滤器。
        "err cat a.txt",
        "summary make build",
        "test -f a.txt",
        "test -d /tmp && echo y",
        "read -r line",
        "log show --last 1h",
        # 2026-12-04 移出默认白名单：rtk grep / rg 会分组并截断长行，定位后要
        # edit_file 的任务需要「行号 + 整行原文」。见下方 include 的反向用例。
        "grep -rn TODO src",
        "grep -c foo a.txt",
        "rg -n TODO src",
        r"rg --pcre2 '(a)\\1' .",
    ],
)
def test_rewrite_non_whitelisted(rtk_installed, cmd):
    assert rewrite(cmd) is None


# ---- B2：git -C <path> <sub> 形态 ----


@pytest.mark.parametrize(
    "cmd",
    [
        "git -C /repo status",
        "git -C /repo diff",
        "git -C /repo log --oneline -3",
        "git -C ../rel/path status --porcelain",
        "git -C /repo diff HEAD~1",
    ],
)
def test_rewrite_git_c_forms(rtk_installed, cmd):
    assert rewrite(cmd) == f"{_RTK} {cmd}"


@pytest.mark.parametrize(
    "cmd",
    [
        "git -C /repo add -A",  # -C 后子命令仅 status/diff/log
        "git -C /repo push",
        "git -c user.email=t@t status",  # -c（小写，配置注入）不是 -C
        "git worktree list",
    ],
)
def test_rewrite_git_c_non_whitelisted(rtk_installed, cmd):
    assert rewrite(cmd) is None


# ---- B3：复合段感知 —— 按顶层 && / ; 拆段，命中段前插 rtk ----


@pytest.mark.parametrize(
    "cmd,expected",
    [
        # 实际会话的主形态：cd 复合命令的第二段现在能命中
        ("cd /repo && git log --oneline", f"cd /repo && {_RTK} git log --oneline"),
        # 多段：命中的都换，不命中的原样
        ("echo hi && git status && echo bye", f"echo hi && {_RTK} git status && echo bye"),
        ("ls; echo done", f"{_RTK} ls; echo done"),
        ("git status && git diff", f"{_RTK} git status && {_RTK} git diff"),
        ("tree . ; docker ps", f"{_RTK} tree . ; {_RTK} docker ps"),
        # 引号内的 && / ; 不拆段（引号内是参数文本）
        ('echo "a && b" ; ls', f'echo "a && b" ; {_RTK} ls'),
        ("echo 'x|y' && gh pr list", f"echo 'x|y' && {_RTK} gh pr list"),
        # 重组保留原空白（仅多出 "rtk "）
        (" pytest -q ", f" {_RTK} pytest -q "),
        ("cd  x   &&   git status", f"cd  x   &&   {_RTK} git status"),
        # git -C 复合段
        ("echo pre && git -C /repo log -2", f"echo pre && {_RTK} git -C /repo log -2"),
    ],
)
def test_rewrite_compound_segments(rtk_installed, cmd, expected):
    assert rewrite(cmd) == expected


def test_rewrite_compound_all_miss_returns_none(rtk_installed):
    # 没有任何段命中 → None（一切照旧），不返回原样字符串
    assert rewrite("cd /repo && make build") is None
    assert rewrite("echo a; echo b") is None


def test_rewrite_pipe_and_redirect_segments_never_rewritten(rtk_installed):
    """管道/重定向破坏 rtk 输出语义：所在段整段原样（goal B3 保守要求）。"""
    for cmd in [
        "git status | head -5",
        "git diff > /tmp/x.patch",
        "rg TODO . | wc -l",
        "cat log.txt | grep err",
        "ls > out.txt",
        "find . | xargs grep x",
        # 段级：第二段含管道 → 只有该段不动，第一段仍可命中
        "git status && git diff | cat",
        # 后台 & / 输入 < 同样整段不重写
        "git status &",
        "grep x < in.txt",
    ]:
        if cmd == "git status && git diff | cat":
            assert rewrite(cmd) == f"{_RTK} git status && git diff | cat", cmd
        else:
            assert rewrite(cmd) is None, cmd


def test_rewrite_empty_and_bad_quoting(rtk_installed):
    assert rewrite("") is None
    assert rewrite("   ") is None
    assert rewrite("git status 'unclosed") is None  # 引号不闭合 → 整条不动
    assert rewrite('echo "unclosed && ls') is None
    assert rewrite("echo `date` && ls") is None  # 命令替换 → 整条不动
    assert rewrite("echo a\necho b") is None  # 换行 → 整条不动


# ---- rewrite：无 rtk / 版本不符 ----


def test_no_rtk_returns_none(monkeypatch):
    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: None)
    # Homebrew 前缀兜底也要挡掉：本机 /opt/homebrew/bin/rtk 真实存在，
    # 不 patch os.access 的话此用例只在「没装 rtk 的机器」上成立。
    monkeypatch.setattr(rtk_bridge.os, "access", lambda p, m: False)
    assert rewrite("git status") is None


def test_homebrew_fallback_found_when_which_fails(monkeypatch):
    # GUI 最小 PATH 场景（2026-11-04 实案）：which 失败但 Homebrew 路径存在
    def fake_run(args, **kw):
        assert args[0].endswith("/rtk")
        return subprocess.CompletedProcess(args, 0, stdout="rtk 0.42.1\n", stderr="")

    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: None)
    monkeypatch.setattr(rtk_bridge.os, "access", lambda p, m: p == "/opt/homebrew/bin/rtk")
    monkeypatch.setattr(rtk_bridge.subprocess, "run", fake_run)
    assert rtk_bridge.detect_rtk() == "/opt/homebrew/bin/rtk"


def test_same_dir_fallback_found_when_which_fails(monkeypatch, tmp_path):
    # 嵌入式/评测分发场景（2026-11-08 WorkBuddy Bench 集成实案）：
    # ginno ELF 与 rtk 同卷（/opt/ginno/bin/{ginno,rtk}）且不进 PATH——
    # which 失败时从 sys.argv[0] 所在目录探测 rtk。
    bindir = tmp_path / "bundle" / "bin"
    bindir.mkdir(parents=True)
    rtk_path = bindir / "rtk"

    def fake_run(args, **kw):
        assert args[0] == str(rtk_path)
        return subprocess.CompletedProcess(args, 0, stdout="rtk 1.1.0\n", stderr="")

    monkeypatch.setattr(rtk_bridge.sys, "argv", [str(bindir / "ginno")])
    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: None)
    monkeypatch.setattr(rtk_bridge.os, "access", lambda p, m: str(p) == str(rtk_path))
    monkeypatch.setattr(rtk_bridge.subprocess, "run", fake_run)
    assert rtk_bridge.detect_rtk() == str(rtk_path)


def test_wrong_rtk_binary_version_not_trusted(monkeypatch):
    # crates.io 同名无关 crate：--version 输出不像 rtk → 视为未安装
    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: "/usr/local/bin/rtk")
    monkeypatch.setattr(
        rtk_bridge.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout="cargo-rtk 1.0\n", stderr=""),
    )
    assert detect_rtk() is None
    assert rewrite("git status") is None


def test_rtk_version_call_raises_falls_back(monkeypatch):
    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: "/usr/bin/rtk")

    def boom(*a, **kw):
        raise OSError("noexec")

    monkeypatch.setattr(rtk_bridge.subprocess, "run", boom)
    assert detect_rtk() is None
    assert rewrite("git status") is None


# ---- 检测缓存 ----


def test_detect_cached_once(monkeypatch):
    calls = {"n": 0}

    def fake_run(*a, **kw):
        calls["n"] += 1
        return subprocess.CompletedProcess([], 0, stdout="rtk 0.42.1\n", stderr="")

    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: "/usr/bin/rtk")
    monkeypatch.setattr(rtk_bridge.subprocess, "run", fake_run)
    assert detect_rtk() == "/usr/bin/rtk"
    assert detect_rtk() == "/usr/bin/rtk"
    assert calls["n"] == 1  # 第二次走缓存


# ---- 开关 ----


def _write_settings(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def test_disabled_via_settings(rtk_installed, monkeypatch, tmp_path):
    sp = tmp_path / "settings.json"
    _write_settings(sp, {"rtk": {"enabled": False}})
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite("git status") is None


def test_enabled_explicit_true(rtk_installed, monkeypatch, tmp_path):
    sp = tmp_path / "settings.json"
    _write_settings(sp, {"rtk": {"enabled": True}})
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite("git status") == f"{_RTK} git status"


def test_broken_settings_file_defaults_enabled(rtk_installed, monkeypatch, tmp_path):
    sp = tmp_path / "settings.json"
    sp.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite("git status") == f"{_RTK} git status"


# ---- bash 工具端到端 ----


@pytest.fixture
def ws(tmp_path):
    d = tmp_path / "ws"
    d.mkdir()
    return str(d)


@pytest.fixture
def bash_launches(monkeypatch, ws):
    launches = []
    popen = subprocess.Popen

    def capture_launch(argv, **kwargs):
        launches.append((argv[2], kwargs["cwd"], kwargs["start_new_session"]))
        # Only check the prepared argv. Use a harmless shell with real pipes so
        # foreground supervision exercises its usual subprocess interface.
        return popen(["/bin/sh", "-c", ":"], **kwargs)

    monkeypatch.setattr("ginno_runtime.tools.shell_tool.subprocess.Popen", capture_launch)
    bash = build_builtin_tools(Path(ws))[-1]
    return bash, launches


def test_bash_tool_executes_rewritten_command(monkeypatch, ws, bash_launches):
    """白名单命令在 bash 工具里被改写为 rtk 执行。"""
    _install_rtk(monkeypatch)
    bash, launches = bash_launches
    assert bash.invoke({"command": "git status", "timeout": 5}).startswith("[exit 0]")
    assert launches == [(f"{_RTK} git status", ws, True)]


def test_bash_tool_unaffected_without_rtk(monkeypatch, ws, bash_launches):
    """无 rtk：bash 原样传递命令。"""
    monkeypatch.setattr(rtk_bridge.shutil, "which", lambda name: None)
    # 也挡住本机 Homebrew 路径，使测试独立于开发机是否安装了 rtk。
    monkeypatch.setattr(rtk_bridge.os, "access", lambda p, m: False)
    bash, launches = bash_launches
    assert bash.invoke({"command": "git status", "timeout": 5}).startswith("[exit 0]")
    assert launches == [("git status", ws, True)]


# ---- grep / rg 默认不改写；include / exclude 可配置 ----

_SEARCH = ["grep -rn TODO src", "rg -n TODO src"]


@pytest.mark.parametrize("cmd", _SEARCH)
def test_search_commands_are_left_alone_but_sibling_segments_still_rewrite(rtk_installed, cmd):
    """反例：grep / rg 段原样；正例对照：同一条命令里的 git 段照常改写。"""
    assert rewrite(cmd) is None
    assert rewrite(f"{cmd} && git status") == f"{cmd} && {_RTK} git status"


@pytest.mark.parametrize("cmd", _SEARCH)
def test_explicit_rtk_prefix_is_never_touched(rtk_installed, cmd):
    """用户显式写 `rtk grep` / `rtk rg` 时保持原样（不会被二次改写，也不会被剥掉）。"""
    assert rewrite(f"rtk {cmd}") is None
    assert rewrite(f"{_RTK} {cmd}") is None


@pytest.mark.parametrize("name,cmd", [("grep", _SEARCH[0]), ("rg", _SEARCH[1])])
def test_include_restores_a_search_command_rewrite(rtk_installed, monkeypatch, tmp_path, name, cmd):
    """正例：settings.json 的 rtk.include 加回 grep / rg 后恢复自动改写，
    且只恢复点名的那一个。"""
    sp = tmp_path / "settings.json"
    _write_settings(sp, {"rtk": {"include": [name]}})
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite(cmd) == f"{_RTK} {cmd}"
    assert rewrite("git status") == f"{_RTK} git status"  # 默认条目不受影响
    other = _SEARCH[1] if name == "grep" else _SEARCH[0]
    assert rewrite(other) is None


def test_include_accepts_multi_word_prefixes_and_no_duplicates(rtk_installed, monkeypatch, tmp_path):
    sp = tmp_path / "settings.json"
    _write_settings(sp, {"rtk": {"include": ["gh issue", "git status", "grep", "grep", "   "]}})
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite("gh issue list") == f"{_RTK} gh issue list"
    assert rewrite("gh pr list") == f"{_RTK} gh pr list"
    whitelist = rtk_bridge.effective_whitelist()
    assert whitelist.count(("git", "status")) == 1
    assert whitelist.count(("grep",)) == 1


def test_exclude_removes_a_default_entry(rtk_installed, monkeypatch, tmp_path):
    """反例：exclude 掉 ls 后不再改写；正例对照：其余默认条目照常。"""
    sp = tmp_path / "settings.json"
    _write_settings(sp, {"rtk": {"exclude": ["ls"]}})
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite("ls -la") is None
    assert rewrite("git status") == f"{_RTK} git status"


def test_exclude_git_drops_the_directory_form_too(rtk_installed, monkeypatch, tmp_path):
    sp = tmp_path / "settings.json"
    _write_settings(sp, {"rtk": {"exclude": ["git"]}})
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite("git status") is None
    assert rewrite("git -C /repo status") is None
    assert rewrite("ls") == f"{_RTK} ls"


def test_malformed_config_values_fall_back_to_defaults(rtk_installed, monkeypatch, tmp_path):
    """配置类型不对时忽略该项：include 不是列表 → grep / rg 仍不改写；
    exclude 里混入非字符串 → 只采纳合法的 "ls"。"""
    sp = tmp_path / "settings.json"
    _write_settings(sp, {"rtk": {"include": "grep", "exclude": [1, {"a": 1}, None, "ls"]}})
    monkeypatch.setattr(rtk_bridge, "settings_path", lambda: sp)
    assert rewrite("grep -rn TODO src") is None
    assert rewrite("rg -n TODO src") is None
    assert rewrite("ls -la") is None
    assert rewrite("git status") == f"{_RTK} git status"


@pytest.mark.parametrize("cmd", _SEARCH)
def test_bash_tool_runs_plain_search_unmodified(monkeypatch, ws, bash_launches, cmd):
    """端到端反例：有 rtk 时 bash 工具照原样执行 grep / rg（行号与整行内容不经压缩）。"""
    _install_rtk(monkeypatch)
    bash, launches = bash_launches
    assert bash.invoke({"command": cmd, "timeout": 5}).startswith("[exit 0]")
    assert launches == [(cmd, ws, True)]
