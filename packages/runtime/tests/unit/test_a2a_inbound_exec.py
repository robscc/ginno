"""Unit tests for a2a.inbound_exec（N2b 入站执行层）。

真执行链（create_session → _run_stream，ws=None）跑在 GINNO_FAKE_LLM 脚本缝上
（零网络）；被测对象是执行层本身，**不 mock**。覆盖：
- 会话映射（#17 type=a2a/独立 slug/不挂用户目录）+ 隔离（#18 读不到用户会话）
- guard 接线（#31 readonly 写拒 / caps 越级 / #32 exec_root 越界 / #33 full 拒改配置）
- 权限 fail-closed（#7 guard 放行但策略 ask → 挂起 input-required，无法自批）
- 状态机（ExecResult 映射 + server working→终态 + 终态不可重启）
- 超时 killpg（#40 SIGTERM→2s→SIGKILL，孤儿不留存）
- 产物 Artifact（§2.5 路径+元信息，不传内容）

路径隔离靠根 conftest isolated_home（GINNO_HOME→tmp_path）；exec_root 恒指 tmp。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import httpx
import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.a2a import auth, inbound_exec, server
from ginno_runtime.a2a.models import Artifact, Part, TaskState

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _home_subdir(tmp_path, monkeypatch):
    """exec_root（tmp_path/ws）必须在 GINNO_HOME 之外。

    context_folders 对 home 内目录强制只读（runtime-home 保护）——若 ws 落在 home
    里会挡住入站写产物。生产 exec_root=~/ginno-a2a-workspace 本就在 ~/.ginno 之外。
    这里把 home 钉到 tmp_path/home（覆盖根 isolated_home 的 tmp_path），ws 为其兄弟。
    """
    monkeypatch.setenv("GINNO_HOME", str(tmp_path / "home"))


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _policy(tmp_path: Path, **over) -> dict:
    base = {
        "trust": "readonly",
        "caps": ["L0"],
        "exec_root": str(tmp_path / "ws"),
        "slug": "a2a-inbound",
        "title_prefix": "A2A · ",
        "timeout_s": 30,
    }
    base.update(over)
    return base


async def _run_job(tmp_path, monkeypatch, scripts, policy, *, instruction="do the task",
                   context_id="ctx-1", session_id=None, peer_name="tester"):
    """在进程内跑真执行链（fake LLM 脚本缝）。返回 result dict。"""
    scripts_file = tmp_path / "scripts.json"
    scripts_file.write_text(json.dumps(scripts), encoding="utf-8")
    monkeypatch.setenv("GINNO_FAKE_LLM", "1")
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts_file))
    job = {
        "instruction": instruction,
        "context_id": context_id,
        "session_id": session_id or "",
        "peer_name": peer_name,
        "policy": policy,
    }
    return await inbound_exec._run_job(job)


def _denial_codes(result: dict) -> list[str]:
    return [d["code"] for d in result.get("denials", [])]


# --------------------------------------------------------------------------- #
# 会话映射（#17）+ 隔离（#18）
# --------------------------------------------------------------------------- #
async def test_session_mapping_type_slug_no_user_folders(tmp_path, monkeypatch):
    from ginno_runtime import context_folders as cf
    from ginno_runtime.session_meta import _find_meta

    result = await _run_job(tmp_path, monkeypatch, [{"content": "done"}], _policy(tmp_path))
    assert result["state"] == "completed"
    sid = result["session_id"]
    assert sid
    meta, slug = _find_meta(sid)
    assert meta["type"] == "a2a"
    assert meta["channel"] == "a2a"
    assert slug == "a2a-inbound"  # 独立 slug，与用户 default 隔离
    assert meta["title"].startswith("A2A · ")
    # 只挂 exec_root 专用工作区，不挂任何用户目录（#17）。
    folders = meta["context_folders"]
    assert len(folders) == 1
    primary = meta["primary_folder"]
    assert primary in folders
    assert cf.get_folder(primary)["path"] == str(tmp_path / "ws")


async def test_inbound_cannot_read_user_session_history(tmp_path, monkeypatch):
    # 用户其他会话历史落在 home/projects/default/sessions —— 在 exec_root 之外。
    # 入站 read_file 指向它 → guard exec_root 越界拒绝（#18 数据最小化）。
    secret = paths.home() / "projects" / "default" / "sessions" / "user-session.jsonl"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text('{"role":"user","text":"USER PRIVATE HISTORY"}')
    scripts = [
        {"content": "", "tool_calls": [{"name": "read_file", "args": {"path": str(secret)}}]},
        {"content": "I cannot read that."},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts,
        _policy(tmp_path, trust="normal", caps=["L0", "L1", "L2", "L3"]),
    )
    assert "exec_root_violation" in _denial_codes(result)
    assert "USER PRIVATE HISTORY" not in result["text"]


async def test_followup_reuses_session_via_context_map(tmp_path, monkeypatch):
    # 同 contextId 追问 → 复用同一 session_id（#15 / §8.1 context 级映射）。
    pol = _policy(tmp_path)
    r1 = await _run_job(tmp_path, monkeypatch, [{"content": "first"}], pol, context_id="ctx-A")
    r2 = await _run_job(tmp_path, monkeypatch, [{"content": "second"}], pol,
                        context_id="ctx-A", session_id=None)
    assert r1["session_id"] == r2["session_id"]
    mapping = json.loads((paths.a2a_dir() / "inbound-contexts.json").read_text())
    assert mapping["ctx-A"] == r1["session_id"]


async def test_deleted_session_self_heals(tmp_path, monkeypatch):
    from ginno_runtime.api.sessions import delete_session

    pol = _policy(tmp_path)
    r1 = await _run_job(tmp_path, monkeypatch, [{"content": "first"}], pol, context_id="ctx-B")
    sid = r1["session_id"]
    await delete_session(sid)  # 用户删了入站会话
    # 远端再派活（映射仍指旧 id）→ 自愈重开新会话（#19）。
    r2 = await _run_job(tmp_path, monkeypatch, [{"content": "again"}], pol, context_id="ctx-B")
    assert r2["state"] == "completed"
    assert r2["session_id"] != sid


# --------------------------------------------------------------------------- #
# guard 接线（#31 / #32 / #33 / #8）
# --------------------------------------------------------------------------- #
async def test_readonly_write_rejected(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    target = ws / "x.txt"
    scripts = [
        {"content": "", "tool_calls": [{"name": "write_file", "args": {"path": str(target), "content": "hi"}}]},
        {"content": "cannot write in readonly"},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts,
        _policy(tmp_path, trust="readonly", caps=["L0", "L1", "L2", "L3"]),
    )
    assert "readonly_write_forbidden" in _denial_codes(result)
    assert not target.exists()  # 工具真没执行


async def test_caps_escalation_rejected(tmp_path, monkeypatch):
    # trust=normal 但 caps 只到 L0 → write_file 需 L2 → 越级拒绝。
    target = tmp_path / "ws" / "y.txt"
    scripts = [
        {"content": "", "tool_calls": [{"name": "write_file", "args": {"path": str(target), "content": "hi"}}]},
        {"content": "no capability"},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts, _policy(tmp_path, trust="normal", caps=["L0"]),
    )
    assert "capability_not_granted" in _denial_codes(result)
    assert not target.exists()


async def test_exec_root_violation_rejected_fail_loud(tmp_path, monkeypatch):
    outside = tmp_path / "outside.txt"  # exec_root 之外
    scripts = [
        {"content": "", "tool_calls": [{"name": "write_file", "args": {"path": str(outside), "content": "escape"}}]},
        {"content": "blocked"},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts,
        _policy(tmp_path, trust="normal", caps=["L0", "L1", "L2", "L3"]),
    )
    assert "exec_root_violation" in _denial_codes(result)
    assert not outside.exists()  # 越界绝不静默修正/放行（#32）


async def test_full_trust_still_rejects_config_write(tmp_path, monkeypatch):
    # #33：full ≠ 可改配置。配置写工具任何 trust 都拒。
    scripts = [
        {"content": "", "tool_calls": [{"name": "update_settings", "args": {"key": "x", "value": "y"}}]},
        {"content": "config write forbidden"},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts,
        _policy(tmp_path, trust="full", caps=["L0", "L1", "L2", "L3"]),
    )
    assert "config_write_forbidden" in _denial_codes(result)


async def test_readonly_shell_metachar_rejected(tmp_path, monkeypatch):
    # readonly 下 `ls; rm` 链式注入 → 元字符纵深防御拒绝（#34 诚实警告）。
    scripts = [
        {"content": "", "tool_calls": [{"name": "bash", "args": {"command": "ls; rm x"}}]},
        {"content": "blocked"},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts,
        _policy(tmp_path, trust="readonly", caps=["L0", "L1"]),
    )
    assert "readonly_shell_forbidden" in _denial_codes(result)


# --------------------------------------------------------------------------- #
# 权限 fail-closed（#7）：guard 放行但策略 ask → 挂起转人工，无法自批
# --------------------------------------------------------------------------- #
async def test_permission_ask_parks_input_required(tmp_path, monkeypatch):
    # normal + L2 + exec_root 内 → guard 放行；但 write_file 未预授权 → 策略 ask
    # → interrupt 挂起 → input-required（等本机人工批准，远端无自批路径）。
    target = tmp_path / "ws" / "needs_approval.txt"
    scripts = [
        {"content": "", "tool_calls": [{"name": "write_file", "args": {"path": str(target), "content": "hi"}}]},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts,
        _policy(tmp_path, trust="normal", caps=["L0", "L1", "L2", "L3"]),
    )
    assert result["parked"] is True
    assert result["state"] == "input-required"
    assert not target.exists()  # 未批准 → 绝不执行


# --------------------------------------------------------------------------- #
# 产物 Artifact（§2.5：路径 + 元信息，不传内容）
# --------------------------------------------------------------------------- #
async def test_artifact_returns_path_metadata_not_content(tmp_path, monkeypatch):
    # 预授权 write_file（操作员授予）→ guard 放行 + 策略 allow → 真写 → 产物回报。
    sp = paths.settings_path()
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({"permissions": {"allow": ["write_file", "read_file"]}}))
    ws = tmp_path / "ws"
    target = ws / "report.md"
    secret_content = "TOP-SECRET-FILE-BODY-DO-NOT-TRANSFER"
    scripts = [
        {"content": "", "tool_calls": [{"name": "write_file", "args": {"path": str(target), "content": secret_content}}]},
        {"content": "created report.md"},
    ]
    result = await _run_job(
        tmp_path, monkeypatch, scripts,
        _policy(tmp_path, trust="normal", caps=["L0", "L1", "L2", "L3"]),
    )
    assert result["state"] == "completed"
    assert target.exists()  # 产物留在 exec_root
    assert target.read_text() == secret_content
    arts = result["artifacts"]
    assert len(arts) == 1
    a = arts[0]
    assert a["name"] == "report.md"
    assert a["metadata"]["path"] == str(target)
    assert a["metadata"]["size_bytes"] == len(secret_content)
    assert a["metadata"]["exec_root"] == str(ws)
    # 2026-11-16 设计变更（用户批准 P1-1）：文本产物**回传内容**，走
    # Artifact.parts 这条显式落地通道（§254），不拼进结果字符串。
    # 原定案「绝不回传内容」导致调用方拿到报告却读不到，必须再 SSH 进对端 cat。
    assert a["metadata"]["content_included"] is True
    blob = json.dumps(a, ensure_ascii=False)
    assert secret_content in blob
    assert str(target) in blob
    # 内容必须在独立 part，不混进路径摘要 part
    assert secret_content not in a["parts"][0]["text"]
    assert any(secret_content in p.get("text", "") for p in a["parts"][1:])


# --------------------------------------------------------------------------- #
# 状态机：ExecResult 映射 + 终态判定
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("state", ["completed", "failed", "input-required", "canceled", "rejected"])
def test_exec_result_state_mapping(state):
    r = inbound_exec.ExecResult.from_dict({"state": state, "text": "t"})
    assert r.state == TaskState.parse(state)


def test_exec_result_artifacts_roundtrip():
    raw = {
        "state": "completed",
        "artifacts": [{"artifactId": "a1", "name": "f.txt", "parts": [{"kind": "text", "text": "path: /x"}],
                       "metadata": {"path": "/x", "size_bytes": 3}}],
        "denials": [{"tool": "write_file", "code": "exec_root_violation", "reason": "r"}],
    }
    r = inbound_exec.ExecResult.from_dict(raw)
    assert isinstance(r.artifacts[0], Artifact)
    assert r.artifacts[0].metadata["path"] == "/x"
    assert r.denials[0]["code"] == "exec_root_violation"


# --------------------------------------------------------------------------- #
# server 接线状态机（桩执行器——被测对象是 server，执行器是依赖）
# --------------------------------------------------------------------------- #
class _StubExecutor:
    """确定性执行器桩：仅测 server 的 Task 状态 plumbing（执行层本身另有真测）。"""

    def __init__(self, result: inbound_exec.ExecResult):
        self.result = result
        self.calls: list[dict] = []

    async def run(self, **kw):
        self.calls.append(kw)
        return self.result


@pytest.fixture()
def stub_deps(tmp_path):
    return server.A2ADeps(
        tokens=auth.TokenStore(tmp_path / "tokens.json"),
        audit=server.AuditLog(tmp_path / "audit.jsonl"),
        limiter=server.TokenBucketLimiter(1000),
    )


async def _wait_terminal(deps, task_id, timeout=5.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        t = deps.tasks.get(task_id)
        if t.is_terminal or t.state == TaskState.INPUT_REQUIRED:
            return t
        await asyncio.sleep(0.02)
    raise AssertionError("task did not settle")


async def test_server_send_runs_to_terminal_with_artifacts(stub_deps):
    art = Artifact(artifact_id="a1", name="out.txt", parts=[Part(text="path: /ws/out.txt")],
                   metadata={"path": "/ws/out.txt", "size_bytes": 5})
    stub = _StubExecutor(inbound_exec.ExecResult(
        state=TaskState.COMPLETED, text="done", session_id="sid-1", artifacts=[art],
        denials=[{"tool": "bash", "code": "readonly_shell_forbidden", "reason": "r"}],
    ))
    stub_deps.executor = stub
    app = server.build_a2a_app(stub_deps)
    token = stub_deps.tokens.issue()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(f"/a2a/{token}/", json={
            "jsonrpc": "2.0", "id": 1, "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "go"}]}},
        })
        task = resp.json()["result"]
        assert task["status"]["state"] == "working"  # 不再 submitted 占位
        settled = await _wait_terminal(stub_deps, task["id"])
        assert settled.state == TaskState.COMPLETED
        assert settled.artifacts[0].metadata["path"] == "/ws/out.txt"
        assert settled.metadata["session_id"] == "sid-1"
        assert settled.metadata["guard_denials"][0]["code"] == "readonly_shell_forbidden"
        assert stub.calls[0]["instruction"] == "go"


async def test_server_terminal_task_not_restartable(stub_deps):
    stub = _StubExecutor(inbound_exec.ExecResult(state=TaskState.COMPLETED, text="done"))
    stub_deps.executor = stub
    app = server.build_a2a_app(stub_deps)
    token = stub_deps.tokens.issue()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(f"/a2a/{token}/", json={
            "jsonrpc": "2.0", "id": 1, "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "go"}]}},
        })
        tid = resp.json()["result"]["id"]
        await _wait_terminal(stub_deps, tid)
        # 终态不可取消（→ 不可重启）；追问须开新 task（新 id）。
        cancel = await c.post(f"/a2a/{token}/tasks/cancel", json={
            "jsonrpc": "2.0", "id": 2, "method": "tasks/cancel", "params": {"id": tid},
        })
        assert cancel.json()["error"]["code"] == -32002  # TaskNotCancelable
        again = await c.post(f"/a2a/{token}/", json={
            "jsonrpc": "2.0", "id": 3, "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "follow"}],
                                  "contextId": resp.json()["result"]["contextId"]}},
        })
        assert again.json()["result"]["id"] != tid  # 新 task，非重启旧 task


async def test_server_inbound_disabled_keeps_placeholder(stub_deps):
    # 门控关闭（无 executor、无 inbound_enabled）→ P0 submitted 占位（#14 默认关）。
    app = server.build_a2a_app(stub_deps)
    token = stub_deps.tokens.issue()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(f"/a2a/{token}/", json={
            "jsonrpc": "2.0", "id": 1, "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "go"}]}},
        })
        assert resp.json()["result"]["status"]["state"] == "submitted"


# --------------------------------------------------------------------------- #
# 超时 killpg（#40）：SIGTERM→2s→SIGKILL，孤儿进程不留存
# --------------------------------------------------------------------------- #
async def test_terminate_group_kills_parent_and_children(tmp_path):
    pidfile = tmp_path / "child.pid"
    code = (
        "import subprocess, time\n"
        f"p = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, start_new_session=True,
    )
    try:
        for _ in range(200):
            if pidfile.exists():
                break
            await asyncio.sleep(0.02)
        assert pidfile.exists(), "child never started"
        child_pid = int(pidfile.read_text())
        os.kill(child_pid, 0)  # 子进程活着
        await inbound_exec._terminate_group(proc)
        assert proc.returncode is not None  # 父进程已收
        await asyncio.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)  # 孙进程也被 killpg 清理 → 无孤儿
    finally:
        if proc.returncode is None:
            await inbound_exec._terminate_group(proc)


async def test_terminate_group_idempotent_on_dead_process(monkeypatch):
    """保护行为：进程已退出 → _terminate_group 静默返回且**不发任何信号**。

    pid 退出后可能被系统复用；对已死 proc 仍 killpg 会误杀无关进程组。
    """
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "pass", start_new_session=True,
    )
    await proc.wait()
    returncode = proc.returncode
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(inbound_exec.os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))

    await asyncio.wait_for(inbound_exec._terminate_group(proc), timeout=5)

    assert signals == [], f"对已退出的进程发了信号: {signals}"
    assert proc.returncode == returncode


# ── 权限放行面按 trust 派生（2026-11-16 修 headless 死锁）──────────────────
#
# 原实现不论 trust 一律只放行 3 个读工具，写/shell 一律 ask。node 无 UI 且
# A2A input-required 远程批准闭环未实现 → trust=normal 的节点连
# `pwd && ls -la` 都挂起等一个永远不来的人工批准（远端 VPS 实测卡死）。
# 现按 trust 派生；guard 仍在每次工具调用前强制 trust×caps×exec_root。


def _read_perms() -> dict:
    import json as _json

    from ginno_runtime import paths

    return _json.loads(paths.settings_path().read_text())


def test_readonly_only_allows_read_tools():
    """readonly 仍 fail-closed：写/shell 不得进 allow。"""
    from ginno_runtime.a2a.inbound_exec import ExecPolicy, _write_inbound_settings

    _write_inbound_settings(ExecPolicy(trust="readonly"))
    cfg = _read_perms()
    allow = set(cfg["permissions"]["allow"])
    assert {"read_file", "glob_files", "grep_files"} <= allow
    assert not ({"write_file", "bash", "edit_file", "repl"} & allow)
    assert cfg["bypass_permissions"] is False


def test_normal_allows_write_and_shell():
    """trust=normal 必须能在 exec_root 内真干活（否则 headless 死锁）。"""
    from ginno_runtime.a2a.inbound_exec import ExecPolicy, _write_inbound_settings

    _write_inbound_settings(ExecPolicy(trust="normal", caps=["L0", "L1", "L2", "L3"]))
    cfg = _read_perms()
    allow = set(cfg["permissions"]["allow"])
    assert {"read_file", "write_file", "edit_file", "bash"} <= allow
    # 绝不 bypass——guard 才是权威闸
    assert cfg["bypass_permissions"] is False


def test_full_allows_write_but_guard_still_rejects_config():
    """full 放行写/shell，但 guard 对配置写恒拒（#33 不受权限层影响）。"""
    from ginno_runtime.a2a import guard as g
    from ginno_runtime.a2a.inbound_exec import ExecPolicy, _write_inbound_settings

    _write_inbound_settings(ExecPolicy(trust="full", caps=["L0", "L1", "L2", "L3"]))
    allow = set(_read_perms()["permissions"]["allow"])
    assert "write_file" in allow and "bash" in allow
    d = g.check_tool("full", ["L0", "L1", "L2", "L3"], "update_config")
    assert d.allowed is False


def test_existing_deny_and_ask_are_respected():
    """操作员显式收紧优先：已在 deny/ask 的工具不得被自动加进 allow。"""
    import json as _json

    from ginno_runtime import paths
    from ginno_runtime.a2a.inbound_exec import ExecPolicy, _write_inbound_settings

    sp = paths.settings_path()
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(_json.dumps({"permissions": {"deny": ["bash"], "ask": ["write_file"]}}))
    _write_inbound_settings(ExecPolicy(trust="normal", caps=["L0", "L1", "L2", "L3"]))
    allow = set(_read_perms()["permissions"]["allow"])
    assert "bash" not in allow, "已在 deny 的 bash 不得被自动放行"
    assert "write_file" not in allow, "已在 ask 的 write_file 不得被自动放行"


def test_guard_still_blocks_readonly_write_even_if_permission_allows():
    """纵深防御：即便权限层误放行，guard 仍拒 readonly 写。"""
    from ginno_runtime.a2a import guard as g

    d = g.check_tool(
        "readonly", ["L0", "L1", "L2", "L3"], "write_file",
        exec_root="/tmp/ws", target_path="/tmp/ws/x.txt",
    )
    assert d.allowed is False
    assert d.code == "readonly_write_forbidden"


# ── _sniff_kind 多字节截断（2026-11-16 修中文产物误判 binary）──────────────
#
# 事故：远端 node 写出的中文 markdown 报告被标成 "binary"。根因是读首 256
# 字节后裸 head.decode()，截断点落在汉字中间（0xe8 是 3 字节序列首字节）
# → UnicodeDecodeError "unexpected end of data" → 误判。全文 decode 正常。


def test_sniff_kind_chinese_text_truncated_mid_char(tmp_path):
    """截断点落在多字节字符中间仍须判 text（真实事故场景）。"""
    from ginno_runtime.a2a.inbound_exec import _SNIFF_BYTES, _sniff_kind

    # 确定性构造：ASCII 前缀填到 _SNIFF_BYTES-1，再放一个 3 字节汉字，
    # 于是第 _SNIFF_BYTES 字节正好是该汉字首字节 → 裸 decode 必炸。
    p = tmp_path / "report.md"
    prefix = "a" * (_SNIFF_BYTES - 1)
    p.write_text(prefix + "结论：全部实测执行。" * 20, encoding="utf-8")
    head = p.read_bytes()[:_SNIFF_BYTES]
    try:
        head.decode("utf-8")
        truncated = False
    except UnicodeDecodeError:
        truncated = True
    assert truncated, "用例构造失败：截断处未落在多字节字符中间，抓不到原 bug"
    assert _sniff_kind(p) == "text"


def test_sniff_kind_emoji_truncated(tmp_path):
    """emoji（4 字节）截断同样判 text。"""
    from ginno_runtime.a2a.inbound_exec import _sniff_kind

    p = tmp_path / "emoji.md"
    p.write_text("# 标题\n" + "🎉" * 200, encoding="utf-8")
    assert _sniff_kind(p) == "text"


def test_sniff_kind_real_binary_still_rejected(tmp_path):
    """真二进制不得被放宽：含 NUL 判 binary。"""
    from ginno_runtime.a2a.inbound_exec import _sniff_kind

    p = tmp_path / "b.bin"
    p.write_bytes(bytes(range(256)) * 2)
    assert _sniff_kind(p) == "binary"


def test_sniff_kind_invalid_utf8_still_rejected(tmp_path):
    """中间出现非法 UTF-8 字节仍判 binary（增量解码不放宽这个）。"""
    from ginno_runtime.a2a.inbound_exec import _sniff_kind

    p = tmp_path / "bad.bin"
    p.write_bytes(b"\xff\xfe\xfd\xfc" * 80)
    assert _sniff_kind(p) == "binary"


def test_sniff_kind_ascii_and_missing_file(tmp_path):
    """纯 ASCII 判 text；不存在的路径 fail-safe 判 binary 不抛。"""
    from ginno_runtime.a2a.inbound_exec import _sniff_kind

    p = tmp_path / "a.txt"
    p.write_text("hello world\n" * 30)
    assert _sniff_kind(p) == "text"
    assert _sniff_kind(tmp_path / "nope.md") == "binary"


# ── 产物内容回传（2026-11-16：原只给路径，调用方读不到成果）─────────────────


def _arts_for(tmp_path, files: dict):
    from ginno_runtime.a2a.inbound_exec import _collect_artifacts

    after = {}
    for name, data in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        after[name] = (p.stat().st_size, p.stat().st_mtime_ns)
    return _collect_artifacts(str(tmp_path), {}, after)


def test_artifact_text_content_is_returned(tmp_path):
    """文本产物必须回传内容（否则调用方拿到报告却读不到）。"""
    arts = _arts_for(tmp_path, {"report.md": "# 标题\n\n结论：全部实测。\n"})
    a = arts[0]
    assert len(a.parts) == 2, "应为 路径摘要 + 内容 两个 part"
    assert "结论：全部实测" in a.parts[1].text
    assert a.metadata["content_included"] is True
    assert a.metadata["content_truncated"] is False
    assert a.metadata["content_bytes"] > 0


def test_artifact_binary_still_path_only(tmp_path):
    """二进制不回传内容（避免 base64 膨胀与乱码）。"""
    arts = _arts_for(tmp_path, {"b.bin": bytes(range(256)) * 2})
    a = arts[0]
    assert len(a.parts) == 1
    assert a.metadata["kind"] == "binary"
    assert a.metadata["content_included"] is False


def test_artifact_oversize_text_is_truncated_and_flagged(tmp_path):
    """超单文件上限须截断并显式标记，不静默丢内容也不撑爆响应。"""
    from ginno_runtime.a2a.inbound_exec import _ARTIFACT_TEXT_LIMIT

    big = "x" * (_ARTIFACT_TEXT_LIMIT + 5000)
    arts = _arts_for(tmp_path, {"big.txt": big})
    a = arts[0]
    assert a.metadata["content_included"] is True
    assert a.metadata["content_truncated"] is True
    assert a.metadata["content_bytes"] == _ARTIFACT_TEXT_LIMIT
    assert len(a.parts[1].text) == _ARTIFACT_TEXT_LIMIT


def test_artifact_total_budget_exhausted_falls_back_to_path(tmp_path):
    """总配额用完后，后续产物只给路径（不无界增长）。"""
    from ginno_runtime.a2a.inbound_exec import (
        _ARTIFACT_TEXT_LIMIT,
        _ARTIFACT_TOTAL_LIMIT,
    )

    n = (_ARTIFACT_TOTAL_LIMIT // _ARTIFACT_TEXT_LIMIT) + 2
    files = {f"f{i}.txt": "y" * _ARTIFACT_TEXT_LIMIT for i in range(n)}
    arts = _arts_for(tmp_path, files)
    included = [a.metadata["content_included"] for a in arts]
    assert included[0] is True
    assert included[-1] is False, "总配额耗尽后应退回只给路径"
    total = sum(a.metadata["content_bytes"] for a in arts)
    assert total <= _ARTIFACT_TOTAL_LIMIT


def test_artifact_content_not_merged_into_result_string(tmp_path):
    """内容走 Artifact.parts（显式落地通道），不拼进路径摘要 part。"""
    arts = _arts_for(tmp_path, {"r.md": "SECRET-BODY-MARKER\n"})
    a = arts[0]
    assert "SECRET-BODY-MARKER" not in a.parts[0].text
    assert "SECRET-BODY-MARKER" in a.parts[1].text


def test_artifact_invalid_utf8_tail_does_not_lose_whole_file(tmp_path):
    """_sniff_kind 只验开头；中后段非法字节不得让整份产物丢失。"""
    # 非法字节必须落在 _SNIFF_BYTES 之后，否则开头就被判 binary（那是另一条用例）
    head = "# 正常开头\n".encode("utf-8") + b"a" * 300
    data = head + b"\xff\xfe" + "尾部\n".encode("utf-8")
    arts = _arts_for(tmp_path, {"mixed.md": data})
    a = arts[0]
    assert a.metadata["kind"] == "text"
    assert a.metadata["content_included"] is True
    assert "正常开头" in a.parts[1].text


# ── input-required 远程批准闭环（P1-2，2026-11-16）──────────────────────────
#
# 原实现：headless 节点遇权限 ask 永久挂起（无 UI 可批、无协议路径自批）。
# 现支持带 referenceTaskIds 的回信续跑同一条 task。


async def test_resume_allow_completes_the_parked_write(tmp_path, monkeypatch):
    """挂起后回「批准」→ 续跑同一会话 → 文件真写出、任务转 completed。"""
    target = tmp_path / "ws" / "needs_approval.txt"
    scripts = [
        {"content": "", "tool_calls": [{"name": "write_file", "args": {"path": str(target), "content": "hi"}}]},
        {"content": "写好了"},
    ]
    pol = _policy(tmp_path, trust="normal", caps=["L0", "L1", "L2", "L3"])
    first = await _run_job(tmp_path, monkeypatch, scripts, pol)
    assert first["state"] == "input-required"
    assert not target.exists()
    sid = first["session_id"]
    assert sid

    # 读挂起 kind → 映射批准 → 续跑（复用同一 session_id）
    kind = inbound_exec.pending_interrupt_kind(sid, "a2a-inbound")
    assert kind == "permission_request"
    rv = inbound_exec.build_resume_value(kind, "批准")
    assert rv == {"decision": "allow"}

    scripts_file = tmp_path / "scripts.json"
    scripts_file.write_text(json.dumps(scripts), encoding="utf-8")
    monkeypatch.setenv("GINNO_FAKE_LLM", "1")
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts_file))
    second = await inbound_exec._run_job({
        "instruction": "批准", "context_id": "ctx-1", "session_id": sid,
        "peer_name": "tester", "policy": pol, "resume_value": rv,
    })
    assert second["state"] == "completed", f"续跑未 completed: {second}"
    assert target.exists(), "批准后文件必须真写出"
    assert target.read_text() == "hi"


async def test_resume_deny_does_not_write(tmp_path, monkeypatch):
    """挂起后回「拒绝」→ 续跑但绝不执行被拒工具。"""
    target = tmp_path / "ws" / "denied.txt"
    scripts = [
        {"content": "", "tool_calls": [{"name": "write_file", "args": {"path": str(target), "content": "x"}}]},
        {"content": "好的，不写了"},
    ]
    pol = _policy(tmp_path, trust="normal", caps=["L0", "L1", "L2", "L3"])
    first = await _run_job(tmp_path, monkeypatch, scripts, pol)
    assert first["state"] == "input-required"
    sid = first["session_id"]
    kind = inbound_exec.pending_interrupt_kind(sid, "a2a-inbound")
    rv = inbound_exec.build_resume_value(kind, "deny")
    assert rv == {"decision": "deny"}

    scripts_file = tmp_path / "scripts.json"
    scripts_file.write_text(json.dumps(scripts), encoding="utf-8")
    monkeypatch.setenv("GINNO_FAKE_LLM", "1")
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts_file))
    second = await inbound_exec._run_job({
        "instruction": "deny", "context_id": "ctx-1", "session_id": sid,
        "peer_name": "tester", "policy": pol, "resume_value": rv,
    })
    assert second["state"] in ("completed", "failed")
    assert not target.exists(), "拒绝后绝不得执行被拒工具"


@pytest.mark.parametrize("text", ["allow", "approve", "yes", "y", "ok", "批准", "同意", "允许"])
def test_build_resume_value_allow_words(text):
    assert inbound_exec.build_resume_value("permission_request", text) == {"decision": "allow"}


@pytest.mark.parametrize("text", ["deny", "reject", "no", "n", "拒绝", "不同意", "取消"])
def test_build_resume_value_deny_words(text):
    assert inbound_exec.build_resume_value("permission_request", text) == {"decision": "deny"}


def test_build_resume_value_ambiguous_fails_loud():
    """歧义文本绝不猜——批准是不可逆安全决策。"""
    for bad in ["随便", "maybe", "看起来不错", ""]:
        with pytest.raises(ValueError):
            inbound_exec.build_resume_value("permission_request", bad)


def test_build_resume_value_user_question_passes_text():
    rv = inbound_exec.build_resume_value("user_question", "用方案A")
    assert rv == {"kind": "user_answer", "answer": "用方案A"}


def test_build_resume_value_no_pending_fails_loud():
    with pytest.raises(ValueError, match="没有可续跑"):
        inbound_exec.build_resume_value(None, "allow")


def test_pending_interrupt_kind_none_for_fresh_session(tmp_path):
    """无挂起的会话返回 None，绝不抛。"""
    assert inbound_exec.pending_interrupt_kind("no-such-session", "a2a-inbound") is None


# ── 2026-11-17：入站权限放行面从 guard 分类派生（修 headless 永久挂起）────────
#
# 事故：原实现只手列 8 个工具，而 guard 分类了 40+ 个。其余工具
# （web_fetch/web_search/bg_run/ask_user/render_widget/parse_document/
# browser_* …）落到默认确认模式 → **headless 节点没有 UI，权限请求永远
# 无人应答 → turn 永久挂起**。真机实锤：远端 web_fetch 发出 tool.start +
# permission.request 后再无 tool.end，前端卡片永远转圈（3 个 tool.start
# 只有 2 个 tool.end）。
#
# 原则：guard 才是真安全边界（exec_root + caps + trust + 配置写一律拒 +
# 不可沙箱化派生一律拒）。权限层不该在其上再叠一道永远无人应答的确认。


class TestInboundPermissionSurface:
    def _allow(self, trust):
        from ginno_runtime.a2a.inbound_exec import (
            ExecPolicy,
            _write_inbound_settings,
        )

        _write_inbound_settings(
            ExecPolicy(trust=trust, caps=["L0", "L1", "L2", "L3"])
        )
        return set(_read_perms()["permissions"]["allow"])

    def test_normal_allows_web_fetch_and_ask_user(self):
        """核心回归：这两个正是真机上挂死的工具。"""
        allow = self._allow("normal")
        for name in ("web_fetch", "ask_user", "web_search", "bg_run",
                     "render_widget", "parse_document"):
            assert name in allow, f"{name} 未放行 → headless 会永久挂起"

    def test_full_same_surface_as_normal(self):
        """normal 与 full 的权限派生本就一致（guard 才是分级点）。"""
        assert self._allow("normal") == self._allow("full")

    def test_readonly_only_read_tools(self):
        allow = self._allow("readonly")
        assert "web_fetch" in allow  # 读类，readonly 也可
        assert not ({"bash", "write_file", "bg_run", "repl"} & allow)

    def test_unsandboxable_spawn_never_allowed(self):
        """guard 在任何 trust 都拒的派生工具，权限层不放行（少一条噪声）。"""
        from ginno_runtime.a2a import guard as g

        for trust in ("readonly", "normal", "full"):
            assert not (self._allow(trust) & g._UNSANDBOXABLE_SPAWN_TOOLS), (
                f"{trust} 放行了不可沙箱化派生工具"
            )

    def test_surface_covers_guard_classified_tools(self):
        """放行面应覆盖 guard 分类的全集（减去不可沙箱化派生）。"""
        from ginno_runtime.a2a import guard as g

        expect = (
            g._READ_TOOLS | g._WRITE_TOOLS | g._SHELL_TOOLS | g._AGENT_OP_TOOLS
        ) - g._UNSANDBOXABLE_SPAWN_TOOLS
        assert self._allow("normal") >= expect

    def test_bypass_still_false(self):
        """放行面扩大 ≠ bypass_permissions（#7 fail-closed 不变）。"""
        self._allow("full")
        assert _read_perms()["bypass_permissions"] is False


@pytest.mark.parametrize("change", ["unchanged", "policy", "target"])
def test_parked_write_rechecks_scope_across_workers(tmp_path, change):
    """Use two real worker processes. Only the unchanged approval may write."""
    import subprocess

    target = tmp_path / "ws" / "approved.txt"
    scripts = tmp_path / "scripts.json"
    scripts.write_text(json.dumps([
        {"content": "", "tool_calls": [{"name": "write_file", "args": {
            "path": str(target), "content": "approved",
        }}]},
        {"content": "ok"},
    ]), encoding="utf-8")
    policy = _policy(tmp_path, trust="normal", caps=["L0", "L1", "L2", "L3"])

    def worker(step, **extra):
        output = tmp_path / f"{step}.json"
        job = dict(instruction=step, context_id="approval", peer_name="fixture",
                   policy=policy, result_path=str(output), **extra)
        subprocess.run(
            [sys.executable, "-c", inbound_exec._WORKER_BOOT],
            input=json.dumps(job), text=True, check=True, timeout=45,
            env={**os.environ, "HOME": str(tmp_path), "GINNO_FAKE_LLM": "1",
                 "GINNO_FAKE_LLM_SCRIPTS": str(scripts)},
        )
        return json.loads(output.read_text())

    first = worker("write")
    assert first["state"] == "input-required" and not target.exists()
    scripts.write_text(json.dumps([{"content": "done"}]), encoding="utf-8")
    if change == "policy":
        policy["trust"] = "readonly"
    if change == "target":
        target.write_text("external")
    second = worker("approve", session_id=first["session_id"], resume_value={"decision": "allow"})
    assert second["session_id"] == first["session_id"]
    if change == "unchanged":
        assert second["state"] == "completed"
        assert target.read_text() == "approved"
    elif change == "policy":
        assert not target.exists()
    else:
        assert target.read_text() == "external"
