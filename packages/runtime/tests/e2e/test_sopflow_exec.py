"""The real CLI subprocess, a headless sidecar and a local SOPFlow grant."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from websockets.sync.client import connect

from ginno_runtime.exec_access import read_token

pytestmark = pytest.mark.e2e

SRC = Path(__file__).resolve().parents[2] / "src"
DEVICE = "aaaaaaaa-bbbb-4444-9999-eeeeeeeeeeee"
PA = "pa_fixture"
PROMPT = "请读取相对路径 probe.txt。"
ANSWER = "以下是完整输出。" + "不要截断中文和 emoji 🧪。" * 35


class Harness:
    def __init__(self, tmp_path: Path):
        self.home = tmp_path / "desktop"
        self.home.mkdir()
        self.state = self.home / ".ginno"
        self.state.mkdir()
        self.work = tmp_path / "授权的工作目录 红"
        self.work.mkdir()
        self.other = tmp_path / "其他目录"
        self.other.mkdir()
        (self.work / "probe.txt").write_text("sop-relative-fixture", encoding="utf-8")
        (self.other / "secret.txt").write_text("outside-test-fixture", encoding="utf-8")
        self.runner = self.home / "Library/Application Support/SOPFlow/Runner"
        self.runner.mkdir(parents=True, mode=0o700)
        self.grant()
        self.bin = [sys.executable, "-m", "ginno_runtime"]
        self.scripts = tmp_path / "scripts.json"
        self.set_script("read_file", {"path": "probe.txt"})
        self.log = tmp_path / "sidecar.log"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.env = dict(os.environ, HOME=str(self.home), GINNO_HOME=str(self.state), GINNO_RUNTIME_PORT=str(self.port),
                        PYTHONPATH=str(SRC), GINNO_FAKE_LLM="1", GINNO_FAKE_LLM_SCRIPTS=str(self.scripts),
                        PYTHONDONTWRITEBYTECODE="1", NO_PROXY="127.0.0.1,localhost")
        for key in ("GINNO_SHELL_PID", "GINNO_EXEC_HOME", "GINNO_EXEC_NO_ATTACH", "GINNO_FAKE_LLM_DELAY"):
            self.env.pop(key, None)
        (self.state / "settings.json").write_text(json.dumps({"language": "en", "bypass_permissions": True}), encoding="utf-8")

    def grant(self, tier: str | None = None, path: Path | None = None) -> None:
        data = {"directories": {PA: (path or self.work).resolve().as_uri()}}
        if tier:
            data["directoryAccess"] = {PA: tier}
        (self.runner / f"{DEVICE}.json").write_text(json.dumps(data), encoding="utf-8")

    def set_script(self, tool: str, args: dict, answer: str = ANSWER) -> None:
        self.scripts.write_text(json.dumps([{"tool_calls": [{"name": tool, "args": args}]}, {"content": answer}]), encoding="utf-8")

    def api(self, endpoint: str, data: dict | None = None, *, headers: dict | None = None):
        req = Request(self.base + endpoint, data=json.dumps(data).encode() if data is not None else None,
                      headers={"Content-Type": "application/json", **(headers or {})})
        with urlopen(req, timeout=6) as response:
            return json.load(response)

    @contextmanager
    def runtime(self, launcher: list[str] | None = None):
        with self.log.open("ab") as stream:
            proc = subprocess.Popen(launcher or self.bin, cwd=self.home, env=self.env, stdout=stream, stderr=stream)
            try:
                self.wait_ready(proc)
                yield proc
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    def token(self) -> str:
        """The dispatch token exactly as the CLI transport reads it (exec_client → read_token)."""
        return read_token(self.state)

    def wait_ready(self, proc: subprocess.Popen, *, timeout: float = 25) -> None:
        """Wait until *this* runtime process can accept a dispatch.

        ``/api/health`` answering ``ok`` is not a readiness signal on its own:
        any runtime listening on the port answers it. The port is picked with
        ``bind(0)`` and released before the child starts, so a sibling runtime
        (another xdist worker / a runtime still draining from a previous test)
        can own it; the child then exits with code 3 via the sole-runtime guard
        while the probe happily talks to the stranger (CI run 47243938614,
        attempt 1: ``exec-dispatch/token`` FileNotFoundError). Readiness is
        therefore the conjunction of what the harness consumes afterwards:

        * the child is still alive,
        * ``/api/health`` answers ``ok``,
        * the dispatch token exists and is valid (written by the lifespan
          ``ensure_layout`` task before uvicorn starts listening; checked
          explicitly so the contract does not ride on uvicorn internals).
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(
                    f"runtime exited with code {proc.returncode} before becoming ready:\n"
                    + self.log.read_text()[-6000:]
                )
            try:
                if self.api("/api/health")["ok"] and self.token():
                    return
            except (URLError, OSError, ValueError):
                pass
            time.sleep(0.05)
        pytest.fail(f"runtime not ready within {timeout}s:\n" + self.log.read_text()[-6000:])

    def wait_for_log(self, needle: str, timeout: float = 20.0) -> None:
        """Block until the child has written ``needle`` to its log (the event),
        failing with the log tail if it exits or stays silent."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if needle in self.log.read_text(errors="replace"):
                return
            time.sleep(0.02)
        pytest.fail(f"child never logged {needle!r}; log tail:\n" + self.log.read_text()[-4000:])

    def cli(self, *args: str, cwd: Path | None = None, prompt: str | None = None):
        command = [*self.bin, "exec", "--cwd", str(cwd or self.work), "--sopflow-runner", DEVICE,
                   "--sopflow-agent", PA, "--settle-timeout", "16", *args]
        if prompt is not None:
            command.append("--prompt-stdin")
        result = subprocess.run(command, input=prompt or "", capture_output=True, text=True,
                                cwd=self.home, env=self.env, timeout=25)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert rows and rows[-1]["type"] == "result", (result.returncode, result.stderr)
        assert sum(row["type"] == "result" for row in rows) == 1
        return result.returncode, rows

    def history(self, session_id: str):
        return self.api(f"/api/sessions/{session_id}/history")["messages"]

    def drop_start_reply(self, dispatch_id: str) -> None:
        token = self.token()
        payload = {"op": "start", "runner_id": DEVICE, "pa_id": PA, "cwd": str(self.work),
                   "dispatch_id": dispatch_id, "prompt": PROMPT}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("POST", "/api/exec/dispatch", body=json.dumps(payload),
                               headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        finally:
            # Do not consume the response. The runtime owns the accepted job.
            connection.close()
        deadline = time.monotonic() + 10
        while not list((self.state / "exec-dispatch").glob("*.json")) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert list((self.state / "exec-dispatch").glob("*.json"))


def test_exec_dispatch_headless_relative_read_lost_ack_and_resume(tmp_path):
    harness = Harness(tmp_path)
    external_id = f"sop-{uuid4().hex}"
    with harness.runtime():
        folders = harness.api("/api/folders")["folders"]
        assert all(f["path"] != str(harness.work.resolve()) for f in folders)
        harness.drop_start_reply(external_id)
        code, rows = harness.cli("--dispatch-id", external_id, prompt=PROMPT)
        assert code == 0, rows
        init, result = rows
        sid = result["session_id"]
        assert init["attached"] is True and init["session_id"] == sid and init["turn_id"] == result["turn_id"]
        assert result["text"] == ANSWER and len(result["preview"]) == 200
        history = harness.history(sid)
        assert [m["id"] for m in history if m["role"] == "user"] == [result["turn_id"]]
        assert sum("sop-relative-fixture" in json.dumps(b) for m in history for b in m["blocks"] if b["kind"] == "tool") == 1
        ctx = harness.api(f"/api/sessions/{sid}/context")
        assert ctx["primary_path"] == str(harness.work.resolve()) and ctx["context_dirs"][0]["access"] == "ro"
        assert harness.api("/api/folders")["folders"] == folders
        changed = harness.cli("--dispatch-id", external_id, prompt="Different request.")
        assert changed[1][-1]["error_code"] == "dispatch_conflict"

    # A new process restores the session and replays the exact receipt without a model call.
    harness.set_script("read_file", {"path": "probe.txt"}, "续接，同一目录。")
    with harness.runtime():
        replay = harness.cli("--dispatch-id", external_id, "--resume", sid, prompt=PROMPT)
        assert (replay[0], replay[1][-1]["turn_id"], replay[1][-1]["text"]) == (0, result["turn_id"], ANSWER)
        resumed = harness.cli("--dispatch-id", "sop-next", "--resume", sid, prompt="继续核对目录。")
        assert resumed[0] == 0, resumed
        assert resumed[1][-1]["session_id"] == sid and resumed[1][-1]["text"] == "续接，同一目录。"
        assert resumed[1][-1]["turn_id"] != result["turn_id"]
        assert [b["content"] for m in harness.history(sid) for b in m["blocks"]
                if b["kind"] == "tool" and "sop-relative-fixture" in b.get("content", "")] == ["sop-relative-fixture"] * 2
        harness.grant(path=harness.other)
        mismatch = harness.cli("--preflight", "--resume", sid, cwd=harness.other)
        assert mismatch[1][-1]["error_code"] == "session_mismatch"
        assert len([m for m in harness.history(sid) if m["role"] == "user"]) == 2


def test_runtime_readiness_rejects_a_stranger_answering_health(tmp_path):
    """A health answer from another process must not be mistaken for our runtime.

    CI run 47243938614 attempt 1 failed with ``exec-dispatch/token``
    FileNotFoundError: the harness port had been taken by a sibling runtime, so
    ``/api/health`` said ``ok`` while our child had already exited (code 3, the
    sole-runtime guard) and never wrote a token. The readiness wait must notice
    the dead child and fail with its exit code and log, instead of yielding and
    letting a later direct read raise FileNotFoundError.
    """
    harness = Harness(tmp_path)
    other_home = tmp_path / "stranger"
    (other_home / ".ginno").mkdir(parents=True)
    env = dict(harness.env, HOME=str(other_home), GINNO_HOME=str(other_home / ".ginno"))
    with (tmp_path / "stranger.log").open("ab") as stream:
        stranger = subprocess.Popen(harness.bin, cwd=harness.home, env=env, stdout=stream, stderr=stream)
    try:
        deadline = time.monotonic() + 25
        while True:
            try:
                assert harness.api("/api/health")["ok"]
                break
            except OSError:
                assert time.monotonic() < deadline, (tmp_path / "stranger.log").read_text()[-3000:]
                time.sleep(0.05)
        assert not (harness.state / "exec-dispatch/token").exists()
        with pytest.raises(pytest.fail.Exception) as failed:
            with harness.runtime():
                pass
        # The readiness wait names the dead child; it never yielded to the
        # body (a yield would let the test continue with a stranger's health).
        message = str(failed.value)
        assert "runtime exited with code 3 before becoming ready" in message
        assert "已被另一个 Ginno runtime 占用" in message
        assert not (harness.state / "exec-dispatch/token").exists()
    finally:
        stranger.terminate()
        stranger.wait(timeout=10)


def test_runtime_readiness_waits_for_dispatch_token(tmp_path):
    """Readiness does not return before the dispatch token is consumable.

    The token is created by the lifespan ``ensure_layout`` task; the launcher
    below holds that task back until a release file appears. With the pinned
    uvicorn the listening socket opens only after the lifespan, so health is
    unreachable while held and the wait times out; the token check itself is
    the contract (not a ride on uvicorn internals). Once released the same
    wait returns and every direct-read path (drop_start_reply / token()) works.
    """
    harness = Harness(tmp_path)
    release = tmp_path / "release-token"
    launcher = [
        sys.executable, "-c",
        "import dataclasses, sys, time\n"
        "from pathlib import Path\n"
        "from ginno_runtime import startup_tasks\n"
        "release = Path(sys.argv[1])\n"
        "original = startup_tasks._task_ensure_layout\n"
        "def delayed(handles):\n"
        "    print('LAYOUT_HELD', flush=True)\n"
        "    deadline = time.monotonic() + 20\n"
        "    while not release.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.01)\n"
        "    original(handles)\n"
        "startup_tasks.STARTUP_TASKS = tuple(\n"
        "    dataclasses.replace(task, run=delayed) if task.name == 'ensure_layout' else task\n"
        "    for task in startup_tasks.STARTUP_TASKS)\n"
        "from ginno_runtime.server import main\n"
        "main()\n",
        str(release),
    ]
    harness.env["PYTHONPATH"] = str(SRC)  # launcher imports the same source tree
    with harness.log.open("ab") as stream:
        proc = subprocess.Popen(launcher, cwd=harness.home, env=harness.env, stdout=stream, stderr=stream)
    try:
        # While the layout task is held back nothing serves the port: a wait
        # started now must not return. Wait for the child to actually reach
        # that state (the held task announces itself) instead of sleeping.
        harness.wait_for_log("LAYOUT_HELD")
        with pytest.raises(pytest.fail.Exception, match="runtime not ready"):
            harness.wait_ready(proc, timeout=0.3)
        assert proc.poll() is None  # the wait gave up, the runtime itself did not
        assert not (harness.state / "exec-dispatch/token").exists()
        release.touch()
        harness.wait_ready(proc)
        assert len(harness.token()) == 64
        harness.drop_start_reply(f"sop-{uuid4().hex}")
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_exec_dispatch_preflight_and_read_only_reject_mutation(tmp_path):
    harness = Harness(tmp_path)
    offline = harness.cli("--preflight")
    assert offline[1][-1]["error_code"] == "runtime_unavailable"
    oversize = harness.cli("--dispatch-id", "oversize", prompt="Valid prefix" + " " * 1_048_577 + "suffix")
    assert oversize[0] == 2 and oversize[1][-1]["error_code"] == "invalid_request"
    harness.set_script("write_file", {"path": "blocked.txt", "content": "do not write this"})
    with harness.runtime():
        before = harness.api("/api/sessions")
        snapshot = sorted((harness.state / "exec-dispatch").iterdir())
        assert harness.cli("--preflight")[1][-1]["status"] == "ready"
        assert harness.cli("--preflight", cwd=tmp_path / "missing")[1][-1]["error_code"] == "directory_unavailable"
        assert harness.cli("--preflight", cwd=harness.other)[1][-1]["error_code"] == "permission_denied"
        assert harness.cli("--preflight", "--access", "rw")[1][-1]["error_code"] == "permission_denied"
        assert harness.api("/api/sessions") == before
        assert sorted((harness.state / "exec-dispatch").iterdir()) == snapshot
        request = {"op": "preflight", "cwd": str(harness.work), "runner_id": DEVICE, "pa_id": PA}
        assert harness.api("/api/exec/dispatch", request)["error_code"] == "permission_denied"
        headers = {"Authorization": f"Bearer {harness.token()}", "Origin": harness.base}
        assert harness.api("/api/exec/dispatch", request, headers=headers)["error_code"] == "permission_denied"
        failure = harness.cli("--dispatch-id", "cannot-write", prompt="Create a file.")
        assert failure[0] == 1 and failure[1][-1]["error_code"] == "permission_denied", failure
        assert not (harness.work / "blocked.txt").exists()
        (harness.work / "linked.txt").symlink_to(harness.other / "secret.txt")
        harness.set_script("read_file", {"path": "linked.txt"})
        escape = harness.cli("--dispatch-id", "cannot-read-outside", prompt="Read linked.txt.")
        assert escape[1][-1]["error_code"] == "permission_denied"
        assert "outside-test-fixture" not in json.dumps(harness.history(escape[1][-1]["session_id"]))


def test_exec_dispatch_preserves_approval_and_replays_after_user_responds(tmp_path):
    harness = Harness(tmp_path)
    harness.grant("rw")
    settings = harness.state / "settings.json"
    settings.write_text(json.dumps({"language": "en", "bypass_permissions": False,
                                    "permissions": {"allow": [], "deny": [], "ask": ["write_file"]}}))
    harness.set_script("write_file", {"path": "approved.txt", "content": "written once"}, "已完成审批后的写入。")
    args = ("--dispatch-id", "sop-approval", "--access", "rw")
    with harness.runtime():
        code, rows = harness.cli(*args, prompt="Write the approved file.")
        assert code == 3 and rows[-1]["error_code"] == "approval_required", rows
        sid = rows[-1]["session_id"]
        assert not (harness.work / "approved.txt").exists()
        with connect(f"ws://127.0.0.1:{harness.port}/api/ws/sessions/{sid}", open_timeout=8) as ws:
            ws.send(json.dumps({"type": "turn_state"}))
            while json.loads(ws.recv(timeout=8)).get("event") != "permission.request":
                pass
            ws.send(json.dumps({"type": "permission_response", "decision": "allow"}))
            while json.loads(ws.recv(timeout=8)).get("event") != "message.end":
                pass
        code, rows = harness.cli(*args, prompt="Write the approved file.")
        assert code == 0 and rows[-1]["text"] == "已完成审批后的写入。", rows
        assert rows[-1]["session_id"] == sid
        assert (harness.work / "approved.txt").read_text() == "written once"


def test_exec_dispatch_abrupt_restart_never_resubmits_old_delivery(tmp_path):
    harness = Harness(tmp_path)
    harness.grant("rw")
    harness.set_script("write_file", {"path": "effect.txt", "content": "written"})
    entered = tmp_path / "model-entered"
    held_runtime = """
import asyncio
from pathlib import Path
import sys
from ginno_runtime.testing.fake_model import ScriptedChatModel
from ginno_runtime.server import main

original = ScriptedChatModel._astream

async def held(self, *args, **kwargs):
    Path(sys.argv[1]).touch()
    await asyncio.Event().wait()
    async for chunk in original(self, *args, **kwargs):
        yield chunk

ScriptedChatModel._astream = held
main()
"""
    request = {"op": "start", "cwd": str(harness.work), "runner_id": DEVICE, "pa_id": PA,
               "access": "rw", "dispatch_id": "crashed-job", "prompt": "Write an effect."}
    with harness.runtime([sys.executable, "-c", held_runtime, str(entered)]) as runtime:
        accepted = harness.api("/api/exec/dispatch", request,
                               headers={"Authorization": f"Bearer {harness.token()}"})
        assert accepted["status"] == "running"
        sid = accepted["session_id"]
        deadline = time.monotonic() + 8
        while not entered.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert entered.exists(), harness.log.read_text()[-3000:]
        runtime.kill()
        runtime.wait(timeout=5)
    with harness.runtime():
        code, rows = harness.cli("--dispatch-id", "crashed-job", "--access", "rw", prompt="Write an effect.")
        assert code == 1, rows
        assert rows[-1]["error_code"] == "execution_unknown" and rows[-1]["session_id"] == sid
        assert not (harness.work / "effect.txt").exists()
        assert all(not path.name.startswith(sid) for path in harness.state.rglob("*.json") if "lastwords" in path.parts)
