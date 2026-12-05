"""守卫 ``_sidecar.guard_test_home`` 的契约。

保护的行为：测试自建环境启动 sidecar 时，只要 ``HOME`` 没被显式隔离，
就同步到 ``GINNO_HOME``——否则 runtime 的启动任务会把浏览器 Native Messaging
清单写进用户真实的 ``~/Library``（2026-12-05 一天内改写四次）。

本文件用一个「假 sidecar」脚本（文件名就叫 ``ginno-runtime``，让识别规则命中）
做子进程级验证：它启动时比较 ``$HOME`` 与 ``$EXPECTED``，不一致即退出码 91。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))
import _sidecar  # noqa: E402

_FAKE_SCRIPT = """#!/bin/sh
# 假 sidecar：守卫应把 HOME 同步成 EXPECTED（= GINNO_HOME）。不一致 → 91。
if [ "$HOME" = "$EXPECTED" ]; then
  printf '%s' "$HOME" > "$MARKER"
  exit 0
fi
echo "fake sidecar saw HOME=$HOME EXPECTED=$EXPECTED" >&2
exit 91
"""


def _fake_sidecar(tmp_path: Path) -> Path:
    bin_path = tmp_path / "bin" / "ginno-runtime"
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text(_FAKE_SCRIPT)
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR)
    return bin_path


def _env(home: Path, marker: Path, **overrides) -> dict:
    """模拟漏网测试的写法：只换 GINNO_HOME，HOME 原样继承真实值。"""
    env = dict(os.environ, GINNO_HOME=str(home), EXPECTED=str(home), MARKER=str(marker))
    env.update(overrides)
    return env


@pytest.fixture
def sidecar(tmp_path: Path):
    bin_path = _fake_sidecar(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    marker = tmp_path / "seen-home"
    return bin_path, home, marker


# ---- 纯函数 ------------------------------------------------------------


def test_guard_syncs_home_to_ginno_home_when_home_is_the_real_one(tmp_path: Path):
    env = {"GINNO_HOME": str(tmp_path), "HOME": _sidecar._REAL_HOME, "PATH": "/usr/bin"}
    out = _sidecar.guard_test_home(env)
    assert out["HOME"] == str(tmp_path), "HOME 仍是真实家目录时必须同步到 GINNO_HOME"
    assert out["PATH"] == "/usr/bin" and out["GINNO_HOME"] == str(tmp_path), "其余键原样保留"
    assert env["HOME"] == _sidecar._REAL_HOME, "入参不得被修改"


def test_guard_fills_in_a_missing_home(tmp_path: Path):
    out = _sidecar.guard_test_home({"GINNO_HOME": str(tmp_path)})
    assert out["HOME"] == str(tmp_path)


def test_guard_respects_an_explicitly_isolated_home(tmp_path: Path):
    other = tmp_path / "elsewhere"
    out = _sidecar.guard_test_home({"GINNO_HOME": str(tmp_path), "HOME": str(other)})
    assert out["HOME"] == str(other), "调用方已隔离到别处时不改写"


def test_guard_compares_homes_by_realpath_not_by_string(tmp_path: Path):
    """HOME 以等价路径写出（带 ``/.`` 尾巴）时仍要识别成真实家目录并同步。"""
    sneaky = {"GINNO_HOME": str(tmp_path), "HOME": _sidecar._REAL_HOME + "/."}
    assert sneaky["HOME"] != _sidecar._REAL_HOME, "前置：字符串确实不相等，考的是 realpath"
    assert _sidecar.guard_test_home(sneaky)["HOME"] == str(tmp_path)


def test_guard_rejects_a_missing_ginno_home():
    with pytest.raises(RuntimeError, match="GINNO_HOME"):
        _sidecar.guard_test_home({"HOME": _sidecar._REAL_HOME})


def test_guard_rejects_the_real_user_data_dir():
    with pytest.raises(RuntimeError, match="真实数据目录"):
        _sidecar.guard_test_home({"GINNO_HOME": os.path.join(_sidecar._REAL_HOME, ".ginno")})


@pytest.mark.parametrize(
    "args, expected",
    [
        (["/x/dist/ginno-runtime", "--native-host"], True),
        ("/x/dist/ginno-runtime", True),
        ([sys.executable, "-m", "ginno_runtime.server"], True),
        ([sys.executable, "-c", "from ginno_runtime.server import app"], True),
        (["uv", "run", "ginno-runtime"], True),
        (["/bin/bash", "-lc", "echo hi"], False),
        ([sys.executable, "-c", "import json"], False),
        ([sys.executable, "-m", "json.tool"], False),
        (["rg", "ginno-runtime", "tests/"], False),  # 搜索命令不是 sidecar
        (["rtk", "proxy", "grep", "ginno-runtime"], False),
        (["grep", "-c", "ginno_runtime", "server.py"], False),
        ("/tmp/x/launcher.sh", False),  # 已自行隔离 HOME 的启动器（sopflow harness）
        ("exec /x/dist/ginno-runtime --native-host", True),  # shell=True 的命令串从严
        ([], False),
    ],
)
def test_looks_like_sidecar_only_matches_the_runtime(args, expected):
    assert _sidecar.looks_like_sidecar(args) is expected


# ---- 子进程级：守卫必须真的到达子进程 ------------------------------------


def test_popen_with_hand_built_env_reaches_the_sidecar_with_an_isolated_home(sidecar):
    bin_path, home, marker = sidecar
    proc = subprocess.Popen([str(bin_path)], env=_env(home, marker))
    assert proc.wait(timeout=10) == 0, "假 sidecar 看到的 HOME 必须等于 GINNO_HOME"
    assert marker.read_text() == str(home)


def test_spawn_sidecar_with_hand_built_env_is_isolated_too(sidecar):
    bin_path, home, marker = sidecar
    proc = _sidecar.spawn_sidecar(str(bin_path), _env(home, marker))
    try:
        assert proc.wait(timeout=10) == 0
    finally:
        _sidecar.stop_sidecar(proc)
    assert marker.read_text() == str(home)


def test_subprocess_run_path_is_guarded_as_well(sidecar):
    bin_path, home, marker = sidecar
    r = subprocess.run([str(bin_path)], env=_env(home, marker), capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr


def test_popen_without_an_env_inherits_the_isolated_ginno_home(sidecar, tmp_path: Path):
    """不传 env（继承 os.environ）时，GINNO_HOME 由 isolated_home 提供，HOME 跟着它走。"""
    bin_path, _home, marker = sidecar
    gh = os.environ["GINNO_HOME"]  # isolated_home 已指向本测试的 tmp_path
    assert Path(gh) == tmp_path
    marker_path = tmp_path / "seen-home-inherited"
    proc = subprocess.Popen([str(bin_path)], env=dict(os.environ, EXPECTED=gh, MARKER=str(marker_path)))
    assert proc.wait(timeout=10) == 0
    assert marker_path.read_text() == gh


def test_popen_without_ginno_home_is_rejected_instead_of_touching_real_data(sidecar):
    bin_path, _home, _marker = sidecar
    with pytest.raises(RuntimeError, match="GINNO_HOME"):
        subprocess.Popen([str(bin_path)], env={"PATH": os.environ["PATH"]})


def test_without_the_guard_the_same_popen_leaks_the_real_home(sidecar, monkeypatch):
    """对照（受控故障常驻化）：守卫失效时，同一条 Popen 会让 sidecar 看到真实家目录。

    这正是 26 个自建 env 的 e2e 文件改写用户浏览器清单的路径。
    """
    bin_path, home, marker = sidecar
    monkeypatch.setattr(_sidecar, "guard_test_home", lambda env: dict(os.environ if env is None else env))
    proc = subprocess.Popen([str(bin_path)], env=_env(home, marker), stderr=subprocess.PIPE, text=True)
    _, err = proc.communicate(timeout=10)
    assert proc.returncode == 91, err
    assert f"HOME={_sidecar._REAL_HOME}" in err
    assert not marker.exists()


# ---- 默认 Playwright MCP 的退出（2026-12-05）--------------------------------
#
# 背景：首启布局只在 mcp/mcp.json 缺失或为空时种入默认 MCP（含 playwright =
# `npx -y @playwright/mcp@latest --headless --browser chrome`）。根夹具给
# <tmp_path>/mcp/mcp.json 写了空服务列表，但把数据目录设在子目录（home/）的三十多个
# e2e 拿不到它——实测一个 10 秒的打包 UI 用例里 npx 进程全程在跑。


def _explicit_playwright_config() -> bytes:
    return json.dumps({"mcpServers": {"playwright": {"command": "npx", "args": ["@playwright/mcp"]}}}, indent=2).encode("utf-8")


def test_opt_out_writes_an_empty_server_list_when_the_config_is_missing(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    written = _sidecar.opt_out_of_default_mcp(home)
    assert written == home / "mcp" / "mcp.json"
    assert json.loads(written.read_text(encoding="utf-8")) == {"mcpServers": {}}


def test_opt_out_replaces_an_empty_config(tmp_path: Path):
    cfg = tmp_path / "home" / "mcp" / "mcp.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("", encoding="utf-8")  # 首启布局对空文件同样会种入默认
    assert _sidecar.opt_out_of_default_mcp(tmp_path / "home") == cfg
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"mcpServers": {}}


def test_opt_out_never_touches_a_config_the_test_wrote(tmp_path: Path):
    cfg = tmp_path / "home" / "mcp" / "mcp.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(_explicit_playwright_config())
    assert _sidecar.opt_out_of_default_mcp(tmp_path / "home") is None
    assert cfg.read_bytes() == _explicit_playwright_config()


def test_guard_opts_a_hand_built_data_dir_out_of_the_default_mcp(sidecar):
    _bin, home, _marker = sidecar
    _sidecar.guard_test_home({"GINNO_HOME": str(home)})
    cfg = home / "mcp" / "mcp.json"
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"mcpServers": {}}, "数据目录应被写入空服务列表，否则首启会种入 Playwright"


def test_guard_keeps_an_explicit_config_for_tests_that_need_playwright(sidecar):
    _bin, home, _marker = sidecar
    cfg = home / "mcp" / "mcp.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(_explicit_playwright_config())
    _sidecar.guard_test_home({"GINNO_HOME": str(home)})
    assert cfg.read_bytes() == _explicit_playwright_config()


def test_popen_path_opts_out_as_well(sidecar):
    """根夹具的 Popen 拦截也走 guard：漏网写法的子进程启动前，配置已就位。"""
    bin_path, home, marker = sidecar
    proc = subprocess.Popen([str(bin_path)], env=_env(home, marker))
    assert proc.wait(timeout=10) == 0
    assert json.loads((home / "mcp" / "mcp.json").read_text(encoding="utf-8")) == {"mcpServers": {}}


def test_without_the_opt_out_the_same_guard_leaves_the_data_dir_to_be_seeded(sidecar, monkeypatch):
    """对照（受控故障常驻化）：退出步骤失效时数据目录没有 MCP 配置，首启布局会种入默认的 Playwright。"""
    _bin, home, _marker = sidecar
    monkeypatch.setattr(_sidecar, "opt_out_of_default_mcp", lambda home: None)
    _sidecar.guard_test_home({"GINNO_HOME": str(home)})
    assert not (home / "mcp" / "mcp.json").exists()
