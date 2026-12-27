# DingDocs 本地 stdio MCP

用 Python 3.11+ 和 DWS v1.0.69。可复用 Ginno 的 `packages/runtime/.venv/bin/python`，或在本目录执行 `python3 -m venv .venv` 和 `.venv/bin/python -m pip install 'mcp>=1.28,<2'`。在 MCP 客户端选择 stdio，command 填解释器绝对路径，args 仅一项，填本目录 `server.py` 的绝对路径。也可直接执行 `.venv/bin/python server.py`，标准输入输出只用于 MCP。界面由同目录 `ui/index.html` 提供，未部署时仅资源读取不可用。测试用 `python -m unittest discover -s tests -v`。

在终端自行完成 DWS 官方登录。可设置进程环境 `DINGDOCS_PROFILE=corpId:userId` 固定身份，默认通过 `auth status --readonly` 确认当前组织与用户，业务请求强制绑定两者。PATH 需包含 dws。可设置 `DINGDOCS_HOME` 为独立私有目录（默认 `~/.local/share/dingdocs`），不同服务需隔离时使用不同目录。退出客户端并移除服务后可删除该目录。无 HTTP 端口，无自动消息或模型调用。

## UI 契约 v1

资源 `ui://dingdocs/app.html`。使用原始工具名，读取 `structuredContent`，`isError=true` 时取 `content[0].text`。所有时间为 Unix 秒，未知值为 null。所有正文、标题、URL 均不可信，按纯文本或安全 Markdown 渲染，禁 HTML、自动加载图片和脚本。不得把快照写入视图状态或自动发送给模型。

| 工具与参数 | 成功字段 |
|---|---|
| show_workspace({}) | view=workspace, connected, accountHint, message, baselineModes=["hash","memory"], readScope=account |
| open_document({url}) | view=document, kind=adoc, nodeId, host, url, title, documentRef, previewInstanceId, watching, accountHint, views。另有 `_meta["io.ginno/previewInstanceId"]` |
| read_document({documentRef,scope:"full"}) | markdown, version, observedAt, truncated=false。超限改读 outline |
| read_document({documentRef,scope:"outline"}) | outline=[{blockId,level,title}], observedAt |
| read_document({documentRef,scope:"section",blockId}) | text, observedAt, truncated。按标题取整节 |
| read_section({documentRef,blockId}) | 同上，模型按需读取，最多 4000 字 |
| recent_documents({cursor?,limit?}) / search_documents({query,limit?}) | items=[{nodeId,host,url,title,kind}], nextCursor。limit 1–20，搜索不翻页 |
| watch_document({documentRef,intervalSec:60,baselineMode:"hash"}) | 一条关注记录，间隔 60–86400 秒。memory 仅进程内保留正文用于差异，重启或另一进程读取时可能只剩摘要。需用户明确确认 |
| list_watches({}) | watches=[{documentRef,nodeId,host,url,title,intervalSec,baselineMode,baselineId,observedId,baselineAt,observedAt,nextCheck,error,unread,metadataChanged,version}], readScope=account |
| unwatch_document({documentRef,clearBaseline:true}) | watching=false, cleared。false 保留基线供再次关注 |
| get_document_changes({documentRef,baselineId?}) | view=changes, 当前关注记录字段, changed, changes=[{type:"add"或"delete"或"replace",before,after}], truncated, exact, message。hash 模式仅判变 |
| mark_as_read({documentRef,observedId}) | 更新后的关注记录，必须传查看变化时拿到的 ID |
| compare_versions({documentRef,fromVersion,toVersion}) | view=changes, fromVersion,toVersion, changed, changes, truncated, exact, message |

仅首页、打开、指定章节、变化与历史比较对模型可见。变化片段也可能进入历史。账号共享已读，关注按账号与节点去重。只在 stdio 服务在线时执行检查，授权失效后暂停，恢复登录后重新关注。默认只在 SQLite 存映射、标题、摘要和调度信息。无加密持久正文模式。版本列表最多查 5 页，未命中时拒绝比较。真实企业回包和配额需用获授权测试账号另验。

Ginno 页面桥若收到宿主投影，兼容读取 `result.structured` 和 `result.content[0]`（字符串）。直接使用 MCP 时按上表读取。完整快照上限 512 KiB，章节最多 32000 字，差异最多 12 个片段、每侧 400 字。首版采用 Markdown 行对齐。相同账号与节点共用关注和已读状态，两个域名的打开引用分别保留原域名。连续 8 次不同观测之外的未确认 ID 可能过期。请根据 `unread` 与 `metadataChanged` 分别展示正文与标题变化。

## 本地验证记录

2026-12-27 在本目录使用 `../../../packages/runtime/.venv/bin/python -B -m unittest discover -s tests -v`，15 项通过。`../../../packages/runtime/.venv/bin/ruff check --no-cache *.py tests/test_dingdocs.py` 通过。使用 MCP SDK 1.28.1 启动独立 stdio 子进程，临时目录中放置假 dws 和 UI fixture，覆盖全部 12 个工具和资源读取。核对本机 DWS v1.0.69 命令帮助。未连接企业账号，未验证真实 CLI 响应字段、正式 UI、宿主日志或网页协同。

## Ginno 接入与验收

服务名必须使用 `dingdocs`，这样 macOS 宿主才能识别 `open_document` 的可信工具来源。在已有的 `mcpServers` 中添加该项。将两个示例路径替换为实际绝对路径。先在本机完成 DWS 登录并确保桌面运行环境能找到 `dws`。

```json
{
  "mcpServers": {
    "dingdocs": {
      "transport": "stdio",
      "command": "/path/to/ginno/packages/runtime/.venv/bin/python",
      "args": ["/path/to/ginno/integrations/mcp/dingdocs/server.py"]
    }
  }
}
```

从会话标签栏的「＋」进入钉钉文档，粘贴节点链接。首次打开和读取快照分别经过工具授权。快照默认收起工具，可展开查看目录、刷新、关注、对比和提问预览。提问内容由用户确认后复制到会话。只有调用 `open_document` 并得到有效结果后，支持该功能的 macOS 客户端才会提供「打开原文」。原生视图采用临时网页数据，可能需要重新扫码。若无法识别正文导航会保留完整页面。快照不保证实时，原网页同步由钉钉控制。

2026-12-28 补充验证：正式 HTML 及服务端 22 项测试通过。已用真实 DWS v1.0.69 验证一个顺丰企业文字节点的解析、完整 Markdown、裸 JSONML fragment 目录与章节读取。版本回显和租户限流未实测。`packages/runtime/tests/e2e/test_packaged_ui_dingdocs.py` 以模拟 CLI 验证真实 stdio 服务、应用授权、打开快照、保留原文入口、返回工作台和聊天历史隔离。真实扫码和双端协同需要单独实机验收。
