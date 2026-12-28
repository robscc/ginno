# Draw.io Official 接入与试用

这套集成使用 [jgraph/drawio-mcp 的 mcp-app-server 1.16.3](https://github.com/jgraph/drawio-mcp/tree/d6e6e6d1f061aac503bfa3dcb37367d89264f025/mcp-app-server)。官方 Node.js 进程处理工具请求和格式转换，并提供 HTML 与官方 App SDK。`server.mjs` 是 stdio 适配器。它增加 `open_official` 无参只读入口，使用官方的 `create_diagram` 显示示例，并把单页未压缩的 mxfile 解包成预览器可读的 mxGraphModel。多页或压缩的 mxfile 请先用桌面版另存为单页未压缩 XML。

## 本机配置

1. 使用 Node.js 20 以上版本，在仓库根目录运行 `sh integrations/mcp/drawio-official/install.sh`。安装脚本固定上游提交，按 lockfile 安装生产依赖，禁用 npm 生命周期脚本。`.upstream/` 放在集成目录下并已忽略。已经安装好的环境直接使用第 2 步。
2. 在「设置 → MCP」将下面的服务添加到现有 `mcpServers`，请保留 `drawio` 及其他配置。把路径换成本机绝对路径，安装脚本也会打印本机配置。服务名请保持 `drawio-official`，预览与下载能力按服务区分。

```json
{
  "mcpServers": {
    "drawio-official": {
      "transport": "stdio",
      "command": "/absolute/path/to/node",
      "args": ["/absolute/path/to/ginno/integrations/mcp/drawio-official/server.mjs"]
    }
  }
}
```

3. 重载 MCP，确认该服务已连接。在有新版前端和 Runtime 的 Ginno 会话里点 `＋ → 打开应用`。多服务时可按服务下拉筛选，输入框支持搜索应用、工具和服务。停用或断开的服务不会出现在新拉取的列表和最近结果中。操作遵循本地工具权限。若显示拒绝，请检查对应的 `mcp_drawio-official_open_official` 和 `mcp_drawio-official_create_diagram` 权限。
4. 选 `Draw.io Official`，看到「发布审批」后，可在聊天输入「用 drawio-official 的 create_diagram 把下面的 Mermaid 画成图」，附上以下内容。保留原来的 `Draw.io` 可以对比两版。

```mermaid
flowchart TD
 A[接收订单] --> B{库存充足？}
 B -->|是| C[锁定库存]
 C --> D[安排发货]
 B -->|否| E[通知补货]
```

## 官方交互与会话文件

- 选 `Share → Export as .drawio`，在 Ginno 点「保存到当前会话」。只导出选区时，上游会把文件命名为 `selection.drawio`。导出结果通过 `ui/download-file` 传到宿主，复用现有 `/api/files` 文件登记流程。主工作区即使挂载了代码仓库，文件仍在 `~/.ginno/projects/<slug>/sessions/<session_id>/uploads/`，并有本会话的文件记录和产物记录。
- 宿主使用打开该标签的会话 ID 和随机文件名前缀，忽略 App 提供的路径，不获取 URL。每次保存单独确认，拒绝时不写文件。支持单个 `.drawio`、`.drawio.svg`、`.drawio.png`，单文件最大 8 MiB，图像菜单由上游按浏览器能力决定。当前端到端测试覆盖 `.drawio`。导出成功看产物面板；若回执不明，请先检查面板，避免重复保存。
- 官方 App 提供可交互预览、缩放、选择和导出。Ginno 不给 iframe 外部跳转、弹窗或自动下载权限，`Open in draw.io` 外部编辑器在此沙箱中不可用。需要完整编辑请导出后用 draw.io Desktop 打开。原来的本地版提供手动拖动节点和同步给 AI 的功能。两版不会共享画布实例。
- 服务端禁用外部图标补全。适配器保留官方页面和逻辑，使用 Ginno 已打包的 `/vendor/viewer-static.min.js`，不加载远端 CDN 的脚本，网页资源访问受 CSP 限制。依赖在线图标或额外浏览器端布局脚本的功能可能受限。已实测 XML 和 Mermaid 流程图。使用在线语言模型时聊天内容仍按所选模型配置传输。
- 旧桌面安装包没有本次新的下载和筛选能力。更新宿主前可先看当前会话中的独立试用页，它使用真实官方页面和三个预生成结果，仅供本地交互，不连模型或写文件。

## 验证

```sh
pnpm --dir apps/web build
cd packages/runtime
GINNO_E2E_RUNTIME=source GINNO_E2E_STRICT=1 uv run --locked --group test --extra docs pytest -q tests/e2e/test_packaged_ui_drawio_official.py
```

需要 Chromium、可用的 `node` 和上述 `.upstream` 依赖。测试使用隔离 HOME、脚本模型、真实官方服务和 Chromium，覆盖两版同时连接、停用过滤、审批取消、文件归属和窄屏。上游服务代码依 [AGPL-3.0-only](https://github.com/jgraph/drawio-mcp/blob/d6e6e6d1f061aac503bfa3dcb37367d89264f025/LICENSE) 提供。重新分发时核对上游和 [Ginno 的 viewer 许可说明](../../../docs/drawio-viewer.md)。
