import json
import re
import time
from urllib.parse import urlsplit

from dws import Error

DEFAULT = "alidocs.dingtalk.com"
HOSTS = (DEFAULT, "sf-" + DEFAULT)
NODE = r"[A-Za-z0-9]{32}"


def parse(url):
    if isinstance(url, str) and re.fullmatch(NODE, url):
        return DEFAULT, url
    if (
        isinstance(url, str)
        and len(url) <= 4096
        and not re.search(r"[\s\\\x00-\x1f\x7f]", url)
    ):
        try:
            u = urlsplit(url)
            match = re.fullmatch("/i/nodes/(" + NODE + ")/?", u.path)
            if u.scheme == "https" and u.netloc.lower() in HOSTS and match:
                return u.netloc.lower(), match[1]
        except ValueError:
            pass
    raise Error("请复制钉钉文档 HTTPS 节点链接")


def summary(data, host, node):
    title = (
        data.get("title") or data.get("name") or data.get("nodeName") or "未命名文档"
    )
    return dict(
        host=host,
        nodeId=node,
        url=f"https://{host}/i/nodes/{node}",
        title=str(title)[:200],
        kind=str(data.get("extension", "")).lower(),
    )


async def resolve(cli, profile, url):
    host, node = parse(url)
    seen = set()
    for _ in range(6):
        if node in seen:
            raise Error("快捷方式循环")
        seen.add(node)
        info = await cli.call("info", profile, node=node)
        if info.get("nodeId", node) != node:
            raise Error("节点回显不匹配")
        link = info.get("linkSourceInfo")
        if link is None:
            doc = summary(info, host, node)
            if (
                doc["kind"] != "adoc"
                or str(info.get("contentType", "alidoc")).lower() != "alidoc"
            ):
                raise Error("仅支持在线文字文档，请在浏览器打开其他类型")
            return doc
        node = link.get("nodeId") if isinstance(link, dict) else None
        if not isinstance(node, str) or not re.fullmatch(NODE, node):
            raise Error("快捷方式目标无效")
    raise Error("快捷方式超过五跳")


def page(data):
    for key in (
        "items",
        "list",
        "nodes",
        "documents",
        "records",
        "versions",
        "results",
        "recentList",
        "files",
    ):
        if isinstance(data.get(key), list):
            return data[key]
    raise Error("无法识别 DWS 列表")


async def listing(cli, profile, limit, query=None, cursor=None):
    if (
        not 1 <= limit <= 20
        or (query is not None and not 0 < len(query.strip()) <= 256)
        or len(cursor or "") > 2048
    ):
        raise Error("查询参数超出范围")
    data = await cli.call(
        "search" if query is not None else "recent",
        profile,
        limit=limit,
        query=query,
        cursor=cursor,
    )
    items = []
    for row in page(data)[:limit]:
        info = row.get("nodeInfo", row)
        url = (
            info.get("url")
            or info.get("nodeUrl")
            or info.get("link")
            or info.get("nodeId")
        )
        try:
            host, node = parse(url)
        except Error:
            continue
        if node == info.get("nodeId", node):
            items.append(summary(info, host, node))
    return dict(items=items, nextCursor=None if query else data.get("nextCursor"))


def version_of(data):
    value = data.get("historyVersion", data.get("revision"))
    return int(value) if re.fullmatch(r"[0-9]{1,18}", str(value)) else None


async def snapshot(cli, profile, node, version=None):
    data = await cli.call(
        "read", profile, node=node, content_format="markdown", version=version
    )
    actual = version_of(data)
    if version is not None and (
        actual != version
        or ("revision" in data and str(data["revision"]) != str(version))
    ):
        raise Error("无法验证所选版本")
    body = data.get("markdown", data.get("content"))
    if (
        not isinstance(body, str)
        or not body.strip()
        or data.get("hasMore")
        or data.get("truncated")
        or data.get("nextCursor")
        or data.get("nodeId", node) != node
    ):
        raise Error("正文为空、不完整或节点不匹配，未更新基线")
    return dict(
        markdown=body.replace("\r\n", "\n").replace("\r", "\n"),
        version=actual,
        observedAt=int(time.time()),
        truncated=False,
    )


def text(node):
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(text(child) for child in node[1:])
    return ""


def blocks(data):
    root = data.get("jsonml")
    if isinstance(root, str):
        root = json.loads(root)
    if (
        not isinstance(root, list)
        or root[:1] != ["fragment"]
        or data.get("hasMore")
        or data.get("truncated")
    ):
        raise Error("无法识别完整 JSONML 片段")
    return [
        b
        for b in root[1:]
        if isinstance(b, list) and len(b) > 1 and isinstance(b[1], dict)
    ]


def block_id(b):
    return b[1].get("uuid") or b[1].get("blockId") or b[1].get("id")


async def section(cli, profile, node, block=None, limit=32000):
    opts = dict(node=node, content_format="jsonml")
    source = await cli.call("read", profile, **opts, scope="outline")
    if source.get("nodeId", node) != node:
        raise Error("目录节点不匹配")
    outline = [
        dict(blockId=block_id(b), level=int(b[0][1]), title=text(b)[:200])
        for b in blocks(source)
        if re.fullmatch("h[1-6]", b[0]) and block_id(b)
    ]
    if block is None:
        return dict(outline=outline, observedAt=int(time.time()))
    for i, heading in enumerate(outline):
        if heading["blockId"] == block:
            break
    else:
        raise Error("目录已变化，请重新选择章节")
    end = next(
        (h["blockId"] for h in outline[i + 1 :] if h["level"] <= heading["level"]), "-1"
    )
    data = await cli.call(
        "read", profile, **opts, scope="range", start_block_id=block, end_block_id=end
    )
    rows = blocks(data)
    if (
        data.get("nodeId", node) != node
        or not rows
        or block_id(rows[0]) != block
        or version_of(source) != version_of(data)
    ):
        raise Error("章节已变化，请刷新")
    lines = []
    for b in rows:
        if block_id(b) == end or (
            lines and re.fullmatch("h[1-6]", b[0]) and int(b[0][1]) <= heading["level"]
        ):
            break
        lines.append(text(b))
    result = "\n".join(lines)
    return dict(
        text=result[:limit], truncated=len(result) > limit, observedAt=int(time.time())
    )
