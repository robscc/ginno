# Launchboard 发布看板

这个本地 MCP App 用七项示例任务演示 Ginno 的应用预览。聊天和预览调用同一个 MCP 服务，任务状态保存在该进程内存里，服务重启后恢复初始数据。

## 接入 Ginno

从已包含应用预览的 Ginno 版本打开「设置 → MCP」。在现有 `mcpServers` 里加入下列条目，保留已配置的其他服务。将 `uv` 和两个仓库路径换成本机绝对路径，然后保存并重载 MCP。

```json
{
  "mcpServers": {
    "launchboard": {
      "transport": "stdio",
      "command": "/opt/homebrew/bin/uv",
      "args": [
        "--directory", "/path/to/ginno/packages/runtime", "run", "--locked",
        "python", "/path/to/ginno/integrations/mcp/launchboard/server.py"
      ]
    }
  }
}
```

如启用了工具权限审批，为 `mcp_launchboard_show_board(*)` 和 `mcp_launchboard_move_task(*)` 配置允许规则。预览里的动作也使用这些规则。

## 体验提示词

在本地聊天会话中发送下面这段话。

```text
请调用 launchboard 的 show_board，打开发布看板，先只读，不改任务。
我会点「在右侧打开」。等我说「开始发布」，用 move_task 把 LB-28（发布任务）移到 doing（进行中）。
等我说「看进度」，再调用 show_board，告诉我看板上的实际状态。
```

打开右栏后发送「开始发布」，右侧的 `LB-28` 会移动到「进行中」。然后点右栏的 `LB-31`（核对上线公告），改为「已完成」，再从聊天发「看进度」。你也可以直接拖动卡片修改状态。
