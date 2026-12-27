"""Local MCP App example with an in-memory release board."""

import json
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

Status = Literal["todo", "doing", "done"]
URI = "ui://launchboard/board.html"
UI = {"ui": {"resourceUri": URI}}
APP = FastMCP("launchboard")
TASKS = {
    "LB-28": {"name": "发布任务", "team": "发布", "owner": "林", "status": "todo"},
    "LB-31": {"name": "核对上线公告", "team": "内容", "owner": "禾", "status": "todo"},
    "LB-35": {"name": "更新帮助文档", "team": "文档", "owner": "程", "status": "todo"},
    "LB-26": {"name": "打包验收", "team": "质量", "owner": "唐", "status": "doing"},
    "LB-29": {"name": "灰度发布检查", "team": "发布", "owner": "林", "status": "doing"},
    "LB-21": {"name": "冻结发布范围", "team": "计划", "owner": "程", "status": "done"},
    "LB-24": {"name": "关键流程回归", "team": "质量", "owner": "唐", "status": "done"},
}
REVISION = 0


def board_result(updated_id: str | None = None) -> CallToolResult:
    board = {
        "tasks": [{"id": task_id, **task} for task_id, task in TASKS.items()],
        "revision": REVISION,
        "updatedId": updated_id,
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(board, ensure_ascii=False))],
        structuredContent=board,
        _meta={"io.ginno/previewInstanceId": "release-demo"},
    )


@APP.tool(meta={**UI, "io.ginno/app": {
    "version": 1, "id": "release-board", "title": "发布看板", "launch": "entry-read",
}}, annotations=ToolAnnotations(readOnlyHint=True))
def show_board() -> CallToolResult:
    """Open the release board MCP App and read the latest task statuses."""
    return board_result()


@APP.tool(meta=UI, annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
def move_task(task_id: str, status: Status) -> CallToolResult:
    """Move one release-board task by ID. Status: todo, doing, or done."""
    global REVISION
    if task_id not in TASKS:
        raise ValueError(f"Unknown task {task_id}")
    if TASKS[task_id]["status"] != status:
        TASKS[task_id]["status"] = status
        REVISION += 1
    return board_result(task_id)


@APP.resource(URI, mime_type="text/html;profile=mcp-app")
def board_view() -> str:
    return Path(__file__).with_name("board.html").read_text(encoding="utf-8")


if __name__ == "__main__":
    APP.run()
