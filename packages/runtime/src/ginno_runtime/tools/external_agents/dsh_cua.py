"""Opt-in macOS DSH CUA. Only the host may choose the private home and approved app.

No prompts, custom profiles, session adoption, raw programs or approval answers.
See docs/dsh-cua.md for the audited distribution and trust boundary.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from .base import DelegationResult
from .dsh import DshBackend

_RESOURCES = Path("/Applications/DeepSeek Harness.app/Contents/Resources")
_CLI = _RESOURCES / "runtime/cli/bin/dsh"
_VERSION = "0.3.0-rc.2"
_HINTS = {
    "unprobed": "仅通过静态检查，须显式委托才能核对活动工具。",
    "unsupported": "请核对 macOS DSH 安装版本和启动器，升级后须重新审计。",
    "profile": "请使用可信、独立、未修改的 cua-mcp 配置目录。",
    "target": "仅接受已审批的 /System/Applications 下单个系统应用。",
    "grant": "请在同一 cua-mcp profile 通过支持交互授权的可信客户端确认应用长期许可。",
    "protocol": "未能核验 DSH CUA 服务、工具或响应，请检查版本和 profile。",
    "operation": "请检查桌面解锁状态、系统权限和应用授权。先核对当前状态，勿自动重试。",
    "exit": "DSH 进程异常退出，请检查运行环境并核对当前状态。",
    "timeout": "委托超时，已停止等待。请检查应用状态，勿自动重试。",
}


@dataclass
class Capabilities:
    cli_available: bool = False
    profile_supported: bool = False
    cua_loaded: bool | None = None
    target_authorized: bool | None = None
    code: str = "unsupported"

    @property
    def hint(self) -> str:
        return _HINTS.get(self.code, "")


def _environment(root: Path, home: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(root),
        "CFFIXED_USER_HOME": str(root),
        "CHROME_USER_DATA_DIR": str(root / "chrome"),
        "GINNO_HOME": str(root / "ginno"),
        "DSH_HOME": str(home),
        "DSH_DATA_DIR": str(home),
        "DSH_CUA_WORKSPACE": str(root),
        "DSH_CUA_CONSENT": "elicit",
        **DshBackend().build_env("read-only", str(root)),
    }


class _Help(DshBackend):
    """The shared executor closes stdin. Use it only for the one-shot CLI probe."""

    supports_resume = False

    def build_env(self, mode, cwd):
        return _environment(Path(cwd), Path(cwd) / "dsh")

    def build_argv(self, prompt, mode, cwd, out_file, session_id=None):
        env = self.build_env(mode, cwd)
        return [
            "/usr/bin/env",
            "-i",
            *(f"{k}={v}" for k, v in env.items()),
            str(_CLI),
            "--profile",
            "cua-mcp",
            "--help",
        ]

    def parse_result(self, stdout, stderr, rc, out_file):
        ok = rc == 0 and "Usage: dsh --profile cua-mcp" in stdout
        return DelegationResult(stop_reason="success" if ok else "error")


def _supported() -> bool:
    from ..external_agent import run_delegation

    if sys.platform != "darwin":
        return False
    try:
        subprocess.run(
            [
                "/usr/bin/codesign",
                "--verify",
                "--strict",
                "-R",
                '=anchor apple generic and identifier "com.deepseek.dsh" and certificate leaf[subject.OU] = "NAN929V4UM"',
                str(_RESOURCES.parents[1]),
            ],
            check=True,
            timeout=10,
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
        )
    except subprocess.SubprocessError:
        return False
    for path, digest in [
        (_CLI, "40b68f325593278f02a6e8192a2426636fe71123e4baf531daa6cedcfc5979cb"),
        (
            _RESOURCES / "app.asar",
            "680295f6d60ac5a85f253ade83ba17d1b6620a803eca2a96dd7f69c495c81c54",
        ),
    ]:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return False
    with tempfile.TemporaryDirectory() as folder:
        return (
            run_delegation(_Help(), "", "read-only", str(Path(folder).resolve()), 10).stop_reason
            == "success"
        )


def _profile(home: Path) -> Path:
    profile = home / "profiles/cua-mcp"
    if (
        profile.resolve(strict=True) != profile
        or home.stat().st_uid != os.getuid()
        or home.stat().st_mode & 0o077
        or (home / ".env").exists()
        or (home / "node_modules").exists()
        or (profile.parent / "node_modules").exists()
    ):
        raise ValueError
    for name, digest in {
        "pnpm-workspace.yaml": "ae7c5b68e2f157528e62885804e69e88583897b775e03c86fcbe52feaf498aba",
        "cordis.patch.yml": "ef189a8c27db6d63930aa3046a3040482e952eafcb7487c644d508e8d461f027",
        "cordis.yml": "c300dcf2ebc5f02062d6591268d29d3db6fe45e0cb138f5467276fe2ba06076e",
        "package.json": "a74d48c3da417fd5fa9958c706a3670aef9259dccbbee39b3efd4ef2eed8914f",
    }.items():
        path = profile / name
        if (
            not path.is_file()
            or path.is_symlink()
            or hashlib.sha256(path.read_bytes()).hexdigest() != digest
        ):
            raise ValueError
    if any(
        item.is_symlink()
        or item.name
        not in {
            "cordis.patch.yml",
            "cordis.yml",
            "package.json",
            "pnpm-workspace.yaml",
            "cua-permissions.lock",
        }
        for item in profile.iterdir()
    ):
        raise ValueError
    return profile


def _identity(app: Path) -> str:
    if (
        app.parent != Path("/System/Applications")
        or app.suffix != ".app"
        or app.resolve(strict=True) != app
    ):
        raise ValueError
    with (app / "Contents/Info.plist").open("rb") as f:
        bundle = plistlib.load(f)["CFBundleIdentifier"]
    if not re.fullmatch(r"com\.apple\.[A-Za-z0-9.-]+", bundle):
        raise ValueError
    return hashlib.sha256(f"macos:bundle-id:{bundle}".encode()).hexdigest()


def _grant(home: Path, app: Path) -> int:
    profile = _profile(home)
    key = _identity(app)
    name = "cua_permissions_" + hashlib.sha256(os.fsencode(profile)).hexdigest()
    path = home / "storages" / f"{name}.json"
    if path.resolve(strict=True) != path or path.stat().st_size > 4_194_304:
        raise ValueError
    data = json.loads(path.read_bytes())
    state = data["global"]
    row = state["applications"][key]
    if (
        data["unit"] != {"name": name, "version": 1}
        or state["migrated"] is not True
        or any("always" in other for k, other in state["applications"].items() if k != key)
        or "alwaysDeny" in row
        or row["always"]["id"] != key
        or not isinstance(row["always"]["name"], str)
        or not isinstance(row["sessions"], dict)
        or any(
            not isinstance(v, dict) or v.get("decision") != "allow"
            for v in row["sessions"].values()
        )
        or type(row["revoked"]) is not int
        or row["revoked"] < 0
    ):
        raise ValueError
    return row["revoked"]


_INVALID = (OSError, ValueError, KeyError, TypeError, RecursionError, plistlib.InvalidFileException)


def _check(home: Path, app: Path) -> tuple[Capabilities, int | None]:
    state = Capabilities(cli_available=bool(shutil.which("dsh") or shutil.which(str(_CLI))))
    try:
        if not state.cli_available or not _supported():
            return state, None
        state.profile_supported = True
        state.code = "target"
        _identity(app)
        state.code = "profile"
        _profile(home)
        state.code = "grant"
        state.target_authorized = False
        generation = _grant(home, app)
        state.target_authorized = True
        state.code = "unprobed"
        return state, generation
    except _INVALID:
        return state, None


def detect(*, home: Path, app: Path) -> Capabilities:
    """Passive. Never open an MCP connection or infer live registration from help."""
    return _check(home, app)[0]


async def _connect(proc, state, evidence):
    seq = 0

    async def send(message):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await proc.stdin.drain()

    async def request(method, params):
        nonlocal seq
        seq += 1
        await send({"method": method, "params": params, "id": seq})
        if method == "tools/call" and params["name"] == "cua_run_code":
            evidence["dispatched"] = True
        reply = json.loads(await proc.stdout.readline())
        if (
            not isinstance(reply, dict)
            or reply.get("jsonrpc") != "2.0"
            or type(reply.get("id")) is not int
            or reply["id"] != seq
            or "method" in reply
            or "error" in reply
            or not isinstance(reply.get("result"), dict)
        ):
            raise ValueError
        return reply["result"]

    async def call(name, args):
        result = await request("tools/call", {"name": name, "arguments": args})
        if result.get("isError", False) is not False:
            raise ValueError
        (block,) = result["content"]
        if block["type"] != "text" or not isinstance(block["text"], str):
            raise ValueError
        return block["text"]

    protocol = "2025-11-25"
    hello = await request(
        "initialize",
        {
            "protocolVersion": protocol,
            "capabilities": {},
            "clientInfo": {"name": "ginno", "version": "1"},
        },
    )
    info = hello["serverInfo"]
    if (
        not isinstance(info, dict)
        or hello["protocolVersion"] != protocol
        or info["name"] != "dsh_cua"
        or info["version"] != _VERSION
    ):
        raise ValueError
    await send({"method": "notifications/initialized"})
    listing = await request("tools/list", {})
    tools = {item["name"]: item for item in listing["tools"]}
    state.cua_loaded = False
    if (
        set(tools) != {"cua_run_code", "cua_get_api_reference", "cua_reset"}
        or len(listing["tools"]) != 3
        or "nextCursor" in listing
    ):
        raise ValueError
    schema = tools["cua_run_code"]["inputSchema"]
    if (
        not isinstance(schema, dict)
        or schema["type"] != "object"
        or set(schema["properties"]) - {"description", "code", "timeoutMs"}
        or set(schema["required"]) != {"code", "description"}
        or any(schema["properties"][k]["type"] != "string" for k in ("code", "description"))
    ):
        raise ValueError
    reference = await call("cua_get_api_reference", {})
    if not all(token in reference for token in ("cua.getApp", "getWindows", "getCapabilities")):
        raise ValueError
    state.cua_loaded = True
    return call, reference


async def _exchange(proc, state, home, app, generation, evidence):
    call, _ = await _connect(proc, state, evidence)
    code = f"""const caps = await cua.getCapabilities();
if (caps.sessionLocked !== false || !caps.permissions.accessibility || !caps.permissions.screenRecording) throw Error('unavailable');
const app = await cua.getApp({json.dumps(str(app))});
inspect('GINNO_WINDOWS=' + (await app.getWindows()).length);"""
    state.code = "grant"
    state.target_authorized = False
    if _grant(home, app) != generation:
        raise ValueError
    state.target_authorized = True
    state.code = "operation"
    text = await call(
        "cua_run_code", {"description": "Count windows of the approved application", "code": code}
    )
    match = re.fullmatch(r"GINNO_WINDOWS=([0-9]{1,7})", text.strip())
    if not match:
        raise ValueError
    return int(match[1])


async def delegate_window_count(*, home: Path, app: Path, timeout: int = 60) -> DelegationResult:
    """Explicit one-shot operation. Cancel the asyncio task to terminate the process group."""
    if type(timeout) is not int or not 1 <= timeout <= 180:
        raise ValueError("timeout must be 1..180 seconds")
    state = Capabilities()
    evidence = {"dispatched": False, "verified": False, "operation": "window_count"}
    try:
        async with asyncio.timeout(timeout):
            state, generation = await asyncio.to_thread(_check, home, app)
            if generation is not None:
                state.code = "exit"
                with tempfile.TemporaryDirectory() as folder:
                    root = Path(folder).resolve()
                    proc = await asyncio.create_subprocess_exec(
                        str(_CLI),
                        "--profile",
                        "cua-mcp",
                        cwd=root,
                        env=_environment(root, home),
                        start_new_session=True,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        limit=262144,
                    )
                    try:
                        state.code = "protocol"
                        count = await _exchange(proc, state, home, app, generation, evidence)
                        proc.stdin.close()
                        state.code = "exit"
                        if await proc.wait() == 0:
                            state.code = "ok"
                            evidence.update(verified=True, window_count=count)
                    finally:
                        if proc.returncode is None:
                            proc.stdin.close()
                            with suppress(ProcessLookupError):
                                os.killpg(proc.pid, signal.SIGKILL)
                            # Drain unread bytes too: a paused StreamReader can block wait().
                            while await proc.stdout.read(65536):
                                pass
                            await proc.wait()
    except TimeoutError:
        state.code = "timeout"
    except _INVALID:
        if state.code == "ok":
            state.code = "exit"
            evidence.update(verified=False)
            evidence.pop("window_count", None)
    return DelegationResult(
        stop_reason={"ok": "success", "timeout": "timeout"}.get(state.code, "error"),
        diagnostic=state.hint,
        meta={**asdict(state), **evidence},
    )


# The sole product target. The provider binds its opaque appHandle to a live
# process for the lifetime of this connection. Never reacquire it after failure.
TEXTEDIT = Path("/System/Applications/TextEdit.app")
_CAPS = """const c = await cua.getCapabilities();
if(c.platform!=='macos'||!['getState','listWindows','scroll'].every(m=>c.methods.includes(m))) {inspect('UNSUPPORTED');return;}
if(c.sessionLocked!==false){inspect('LOCKED');return;}
if(c.permissions.accessibility!==true||c.permissions.screenRecording!==true){inspect('TCC');return;}
"""
_SELECT = (
    _CAPS
    + """const app=await cua.getApp('/System/Applications/TextEdit.app');
const rows=await app.getWindows();
if(rows.length>64) throw Error('limit');
const visible=w=>w.isOnScreen===true && w.onCurrentSpace!==false;
const choices=rows.filter(visible);
globalThis.ginnoWindow=async id=>{
 const current=(await app.getWindows()).filter(w=>w.windowId===id);
 const saved=choices.filter(w=>w.windowId===id);
 if(current.length!==1||saved.length!==1||!visible(current[0])||
    current[0].title!==saved[0].title||JSON.stringify(current[0].bounds)!==JSON.stringify(saved[0].bounds))throw Error('stale');
 const win=await app.getWindow(id);
 if(win.windowId!==id)throw Error('stale');
 return win;
};
inspect('WINDOWS='+JSON.stringify(choices.map(w=>[w.windowId,w.bounds.x,w.bounds.y,w.bounds.width,w.bounds.height])));"""
)
_READ = """const win=await globalThis.ginnoWindow(id);
const read=async()=>{
 const tree=await win.getAccessibilityTree({includeMenus:false,details:true,maxElements:256,maxDepth:12});
 if(!tree||/secure|password|passcode|credential|验证码|密码|口令/i.test(tree)) throw Error('blocked');
 await globalThis.ginnoWindow(id);
 return tree;
};
const before=await read();
"""
_SCROLL = """const action=await win.scroll({x:500,y:500,relative:true,deltaLinesX:0,deltaLinesY:-1});
if(action.dispatched!==true)throw Error('dispatch');
const after=await read();
inspect(before===after?'UNCHANGED':'CHANGED');"""


class DshDenied(Exception):
    pass


class Desktop:
    def __init__(self, home, generation, call):
        self.home, self.generation, self._call = home, generation, call
        self.choices = {}
        self.used = False

    def check(self):
        try:
            if _grant(self.home, TEXTEDIT) == self.generation:
                return
        except _INVALID:
            pass
        raise DshDenied("grant")

    async def _run(self, program):
        self.check()
        result = (
            await self._call(
                "cua_run_code",
                {
                    "description": "Check approved TextEdit window and perform bounded operation",
                    "code": "await (async()=>{\n" + program + "\n})();",
                    "timeoutMs": 8000,
                },
            )
        ).strip()
        self.check()
        if result in ("TCC", "LOCKED", "UNSUPPORTED"):
            raise DshDenied(result)
        return result

    async def select(self):
        if self.used:
            raise DshDenied("STALE")
        self.used = True
        raw = await self._run(_SELECT)
        if not raw.startswith("WINDOWS="):
            raise DshDenied("protocol")
        rows = json.loads(raw[8:])
        if not isinstance(rows, list) or len(rows) > 64:
            raise DshDenied("protocol")
        choices = {}
        for row in rows:
            if not isinstance(row, list) or len(row) != 5:
                raise DshDenied("protocol")
            key, *bounds = row
            if (
                not isinstance(key, str)
                or not re.fullmatch("[1-9][0-9]{0,9}", key)
                or int(key) > 4294967295
                or key in choices
                or not all(type(n) in (int, float) and -100000 <= n <= 100000 for n in bounds)
                or min(bounds[2:]) <= 0
            ):
                raise DshDenied("protocol")
            choices[key] = bounds
        self.choices = choices
        return choices.copy()

    async def read(self, key, *, scroll=False):
        if key not in self.choices:
            raise DshDenied("STALE")
        if scroll:
            self.choices.clear()
        result = await self._run(
            _CAPS
            + "const id="
            + json.dumps(key)
            + ";\n"
            + _READ
            + (_SCROLL if scroll else "inspect('OBSERVED');")
        )
        if result not in (("CHANGED", "UNCHANGED") if scroll else ("OBSERVED",)):
            raise DshDenied("protocol")
        return result


@asynccontextmanager
async def desktop(home: Path):
    state, generation = await asyncio.to_thread(_check, home, TEXTEDIT)
    if generation is None:
        raise DshDenied(state.code)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        proc = await asyncio.create_subprocess_exec(
            str(_CLI),
            "--profile",
            "cua-mcp",
            cwd=root,
            env=_environment(root, home),
            start_new_session=True,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=262144,
        )
        try:
            call, reference = await _connect(proc, state, {})
            if not all(
                token in reference
                for token in (
                    "macOS:",
                    "getWindow(",
                    "getAccessibilityTree(",
                    "scroll(",
                    "deltaLinesY",
                    "relative: true",
                )
            ):
                raise DshDenied("protocol")
            client = Desktop(home, generation, call)
            if await client._run(_CAPS + "inspect('CAPABLE');") != "CAPABLE":
                raise DshDenied("protocol")
            yield client
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                while await proc.stdout.read(65536):
                    pass
            await proc.wait()
