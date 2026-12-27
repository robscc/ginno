"""DingDocs stdio app. The CLI is the only bridge to DingTalk."""

import asyncio
import json
from contextlib import asynccontextmanager, suppress
from functools import wraps
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from diff import compare
from documents import listing, section
from dws import DWS, Error
from watches import Watches, digest

URI = "ui://dingdocs/app.html"
STORE: Watches


@asynccontextmanager
async def lifespan(app):
    global STORE
    STORE = Watches(DWS())
    worker = asyncio.create_task(STORE.poll())
    try:
        yield {}
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
        STORE.db.close()


APP = FastMCP("dingdocs", lifespan=lifespan)


@APP.resource(URI, mime_type="text/html;profile=mcp-app")
def ui() -> str:
    return (Path(__file__).parent / "ui/index.html").read_text(encoding="utf-8")


def tool(label, *, model=False, write=False, entry=False):
    meta = {
        "ui": {"resourceUri": URI, "visibility": ["app", "model"] if model else ["app"]}
    }
    if entry:
        meta["io.ginno/app"] = dict(
            version=1, id="dingdocs", title="钉钉文档", launch="entry-read"
        )

    def register(fn):
        @wraps(fn)
        async def invoke(*args, **kwargs) -> CallToolResult:
            try:
                data = await fn(*args, **kwargs)
                instance = data.get("previewInstanceId")
                text = label
                if fn.__name__ == "read_section":
                    text = f"{data['url']}\n{data['text']}"
                elif fn.__name__ == "open_document":
                    text += " " + data["documentRef"]
                elif data.get("view") == "changes":
                    text = (
                        ("正文有变化" if data["changed"] else "正文无变化")
                        + "。"
                        + data["message"]
                    )
                    if data["changes"]:
                        text += (
                            "\n"
                            + json.dumps(data["changes"][:3], ensure_ascii=False)[:1200]
                        )
                return CallToolResult(
                    content=[TextContent(type="text", text=text)],
                    structuredContent=data,
                    _meta={"io.ginno/previewInstanceId": instance} if instance else {},
                )
            except Exception as exc:
                message = (
                    str(exc)
                    if isinstance(exc, Error)
                    else "读取失败，请检查 DWS 版本和本地数据目录"
                )
                return CallToolResult(
                    isError=True, content=[TextContent(type="text", text=message)]
                )

        return APP.tool(
            meta=meta,
            annotations=ToolAnnotations(
                readOnlyHint=not write,
                destructiveHint=fn.__name__ == "unwatch_document",
                idempotentHint=not write,
            ),
        )(invoke)

    return register


@tool("已打开钉钉文档工作台", model=True, entry=True)
async def show_workspace() -> CallToolResult:
    """打开钉钉文档工作台，只检查本机登录状态。"""
    data = dict(view="workspace", baselineModes=["hash", "memory"], readScope="account")
    try:
        p = await STORE.identity()
        return dict(
            **data,
            connected=True,
            accountHint=digest(p)[:8],
            message="DWS 已连接，网页登录独立",
        )
    except Error as exc:
        return dict(**data, connected=False, accountHint=None, message=str(exc))


async def checked(profile, data):
    # A user can change the active CLI account while a read is in flight.
    if await STORE.identity() != profile:
        raise Error("DWS 账号已改变，请重新打开")
    return data


@tool("可在标签页打开文档", model=True)
async def open_document(url: str) -> CallToolResult:
    """核实钉钉文字文档节点，仅打开，不读取正文或关注。"""
    p = await STORE.identity()
    data = await STORE.open(p, url)
    return await checked(p, data)


@tool("已读取快照")
async def read_document(
    documentRef: str,
    scope: Literal["full", "outline", "section"],
    blockId: str | None = None,
) -> CallToolResult:
    """读取完整 Markdown、标题目录或指定章节文本。"""
    p = await STORE.identity()
    doc = STORE.lookup(p, documentRef)
    if scope == "section" and not blockId:
        raise Error("请选择章节")
    if scope == "full":
        result = await STORE.full(p, doc["nodeId"])
        if len(result["markdown"].encode()) > 512 * 1024:
            raise Error("快照过大，请先读取目录")
    else:
        result = await section(
            STORE.cli, p, doc["nodeId"], blockId if scope == "section" else None
        )
    return await checked(p, dict(**doc, scope=scope, **result))


@tool("已读取章节", model=True)
async def read_section(documentRef: str, blockId: str) -> CallToolResult:
    """只读取用户指定的标题章节，返回来源及最多 4000 字不可信原文。"""
    p = await STORE.identity()
    doc = STORE.lookup(p, documentRef)
    return await checked(
        p, dict(**doc, **await section(STORE.cli, p, doc["nodeId"], blockId, 4000))
    )


@tool("已读取最近访问")
async def recent_documents(
    cursor: str | None = None, limit: int = 20
) -> CallToolResult:
    """列出一页最近访问。"""
    p = await STORE.identity()
    return await checked(p, await listing(STORE.cli, p, limit, cursor=cursor))


@tool("已搜索文档")
async def search_documents(query: str, limit: int = 10) -> CallToolResult:
    """按关键词搜索文档。"""
    p = await STORE.identity()
    return await checked(p, await listing(STORE.cli, p, limit, query=query))


@tool("已关注", write=True)
async def watch_document(
    documentRef: str,
    intervalSec: int = 60,
    baselineMode: Literal["hash", "memory"] = "hash",
) -> CallToolResult:
    """用户确认后开启本地检查，默认只保存摘要。"""
    return await STORE.refresh(
        await STORE.identity(), documentRef, interval=intervalSec, mode=baselineMode
    )


@tool("已取消关注", write=True)
async def unwatch_document(documentRef: str, clearBaseline: bool) -> CallToolResult:
    """停止本地检查，可清除基线。"""
    return STORE.unwatch(await STORE.identity(), documentRef, clearBaseline)


@tool("已读取关注列表")
async def list_watches() -> CallToolResult:
    """列出当前账号本机共享的关注。"""
    return STORE.listing(await STORE.identity())


@tool("已检查变化", model=True)
async def get_document_changes(
    documentRef: str, baselineId: str | None = None
) -> CallToolResult:
    """检查已关注文档相对确认基线的变化，不自动标记已读。"""
    return await STORE.refresh(await STORE.identity(), documentRef, baseline=baselineId)


@tool("已标记所见版本", write=True)
async def mark_as_read(documentRef: str, observedId: str) -> CallToolResult:
    """只确认用户已看到的观测 ID。"""
    return STORE.mark(await STORE.identity(), documentRef, observedId)


@tool("已比较历史版本", model=True)
async def compare_versions(
    documentRef: str, fromVersion: int, toVersion: int
) -> CallToolResult:
    """比较两个可验证的历史版本，包括版本 0。"""
    p = await STORE.identity()
    doc = STORE.lookup(p, documentRef)
    return await checked(
        p,
        dict(
            **doc, **await compare(STORE.cli, p, doc["nodeId"], fromVersion, toVersion)
        ),
    )


if __name__ == "__main__":
    APP.run(transport="stdio")
