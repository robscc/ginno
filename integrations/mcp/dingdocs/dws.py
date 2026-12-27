"""Local DWS transport. Never forward raw diagnostics to MCP."""

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

LIMIT = 8 * 1024 * 1024
PROFILE = r"[A-Za-z0-9_.@-]+:[A-Za-z0-9_.@-]+"
COMMANDS = {
    "status": ("auth", "status", "--readonly"),
    "info": ("doc", "info"),
    "read": ("doc", "read"),
    "versions": ("doc", "version", "list"),
    "recent": ("drive", "+recent", "--operate-type", "0"),
    "search": ("drive", "+search-docs"),
}


class Error(Exception):
    def __init__(self, message, code="temporary", retry=0):
        super().__init__(message)
        self.code, self.retry = code, retry


def decode(raw, failed=False):
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        raise Error("DWS 未返回有效 JSON，请检查 CLI 版本") from None
    # DWS v1.0.69 outputs JSONML scoped reads as bare fragment arrays.
    if not failed and isinstance(obj, list) and obj[:1] == ["fragment"]:
        return {"jsonml": obj}
    if not isinstance(obj, dict):
        raise Error("DWS 响应格式异常")
    if (
        failed
        or obj.get("error")
        or obj.get("success") is False
        or obj.get("code") not in (None, 0, "0", 200, "200", "OK")
    ):
        err = obj.get("error") or obj
        msg = str(err).lower()
        if re.search("429|rate.limit|throttl|限流", msg):
            delay = err.get("retryAfter", 0) if isinstance(err, dict) else 0
            raise Error(
                "DWS 限流",
                retry=min(int(delay), 86400)
                if str(delay).isdigit() and len(str(delay)) < 10
                else 0,
            )
        if re.search("401|unauth|login|token.expired|登录", msg):
            raise Error("请在终端重新登录 DWS", "auth")
        if re.search("403|404|forbidden|access.denied|not.found|无权限|已删除", msg):
            raise Error("无访问权限或节点不存在", "denied")
        if "unknown_subcommand" in msg:
            raise Error("当前 DWS 不支持该功能，请检查版本", "unsupported")
        raise Error("DWS 请求失败，请检查网络及授权")
    data = obj.get("data", obj)
    if isinstance(data, list):
        return {"items": data, "nextCursor": obj.get("nextCursor")}
    if not isinstance(data, dict):
        raise Error("DWS 响应缺少数据")
    if data is not obj and (data.get("success") is False or data.get("error")):
        return decode(json.dumps(data), failed=True)
    return data


async def collect(stream):
    buf = bytearray()
    while part := await stream.read(65536):
        buf.extend(part)
        if len(buf) > LIMIT:
            raise Error("文档过大，请改用目录和章节读取")
    return buf


class DWS:
    def __init__(self):
        path = shutil.which("dws")
        self.exe = str(Path(path).resolve()) if path else None
        self.bound = os.getenv("DINGDOCS_PROFILE") or None
        self.slots = asyncio.Semaphore(2)

    async def call(self, operation, profile, **options):
        if not self.exe:
            raise Error("未找到 dws，请安装并检查 PATH", "auth")
        if (operation != "status" or profile) and not re.fullmatch(
            PROFILE, profile or ""
        ):
            raise Error("需要明确的 DWS 组织和用户", "auth")
        argv = [self.exe, *COMMANDS[operation], "--format=json", "--timeout=10"]
        if profile:
            argv.append("--profile=" + profile)
        for key, value in options.items():
            if key not in {
                "node",
                "content_format",
                "scope",
                "start_block_id",
                "end_block_id",
                "version",
                "cursor",
                "limit",
                "query",
            }:
                raise Error("不支持的查询参数")
            if value is not None:
                argv.append(f"--{key.replace('_', '-')}={value}")
        async with self.slots:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError:
                raise Error("DWS 无法启动", "auth") from None
            readers = [
                asyncio.create_task(collect(s)) for s in (proc.stdout, proc.stderr)
            ]
            try:
                async with asyncio.timeout(15):
                    out, err = await asyncio.gather(*readers)
                    rc = await proc.wait()
            except TimeoutError:
                raise Error("DWS 超时") from None
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    for task in readers:
                        task.cancel()
                    await asyncio.gather(*readers, return_exceptions=True)
                    await proc.communicate()
            return decode((err if rc and not out.strip() else out), bool(rc))

    async def identity(self):
        data = await self.call("status", self.bound)
        if any(
            data.get(k) is False
            for k in ("loggedIn", "logged_in", "authenticated", "valid")
        ) or data.get("expired"):
            raise Error("请在终端登录 DWS", "auth")
        for item in (
            data,
            data.get("currentProfile"),
            data.get("current_profile"),
            data.get("profile"),
            data.get("user"),
        ):
            if not isinstance(item, dict):
                continue
            if any(
                item.get(k) is False
                for k in ("loggedIn", "logged_in", "authenticated", "valid")
            ) or item.get("expired"):
                raise Error("请在终端登录 DWS", "auth")
            corp = item.get("corpId") or item.get("corp_id")
            user = item.get("userId") or item.get("user_id")
            if corp and user:
                profile = f"{corp}:{user}"
                if re.fullmatch(PROFILE, profile) and (
                    not self.bound or self.bound == profile
                ):
                    return profile
                break
        raise Error("无法核实 DWS 身份，请检查登录和 profile", "auth")
