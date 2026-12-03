# 会话级 Multica 环境变量

`ginno-pi` 可以在创建 Ginno 会话时，把当前 Multica 任务上下文交给该会话的 bash 工具。`multica chat upload` 等从 bash 启动的命令由此拿到当前任务身份。

## 创建会话

先读 `GET /openapi.json`。`paths["/api/sessions"].post["x-ginno-session-env-passthrough"]` 的值为 `2` 时支持续接更新。值为 `1` 的 Runtime 使用旧版整字典相等校验。需要续接更新时，shim 应在标记缺失或值不为 `2` 的情况下停止派发。

`POST /api/sessions` 接受可选的 `env_passthrough` 字符串字典。每个值最多 1,024 字节，只允许可打印 ASCII `0x20–0x7E`。空字符串合法。单次最多接收 16 项，键名区分大小写，只允许下列七项。

| 变量 | 用途 |
| --- | --- |
| `MULTICA_TASK_ID` | 当前任务 ID |
| `MULTICA_SERVER_URL` | Multica 服务地址 |
| `MULTICA_DAEMON_PORT` | 本机 daemon 端口 |
| `MULTICA_WORKSPACE_ID` | 工作区 ID |
| `MULTICA_AGENT_NAME` | Agent 名称 |
| `MULTICA_AGENT_ID` | Agent ID |
| `MULTICA_TASK_SLOT` | 任务槽位 |

```json
{
  "project_slug": "default",
  "workspace": "",
  "title": "Multica 任务",
  "env_passthrough": {
    "MULTICA_TASK_ID": "task-42",
    "MULTICA_WORKSPACE_ID": "workspace-7"
  }
}
```

创建响应和 `GET /api/sessions/{id}` 可以返回 `env_passthrough_keys`，按名称排序。省略字段或传 `{}` 时沿用原有子进程环境。`env_passthrough` 可以与 `skill_paths`、`mcp_servers` 和 `mcp_trust_dir` 一同使用。

## 续接更新

同一 Multica chat 的下一条消息可以复用 Ginno 会话 ID。ginno-pi 负责确认会话绑定，然后在打开 WebSocket 前将当前任务的完整环境传给 `POST /api/sessions/{id}/env/verify`。

```json
{
  "env_passthrough": {
    "MULTICA_TASK_ID": "task-43",
    "MULTICA_WORKSPACE_ID": "workspace-7"
  }
}
```

Runtime 对字典使用与创建时相同的键名、格式和长度校验。通过校验后，七个白名单变量都可更新，本次字典完整替换保存的会话环境，省略的键会从会话配置中移除。没有环境记录的旧会话可以用同一接口首次绑定。`{}` 清空已绑定的环境，旧会话提交 `{}` 时维持原来的继承行为。

例如上例仅更新了任务 ID，响应为 `{"ok":true,"updated":["MULTICA_TASK_ID"]}`。`updated` 只返回新增、值发生变化或被移除的键名，按名称排序。字典相同时返回 `{"ok":true,"updated":[]}`。

| HTTP 状态 | `code` | 说明 |
| --- | --- | --- |
| 422 | `env_key_not_allowed` | 创建请求包含白名单外键。`issues[].field` 为具体键名 |
| 422 | `invalid_configuration` | 字典格式、项数或值不合规。续接包含白名单外键也返回此码，此时 `issues[].code` 为 `env_key_not_allowed`，`issues[].field` 为具体键名。非法请求不会改写会话记录 |
| 404 | `session_not_found` | 续接引用的会话已不存在 |

## 生效范围

每次 bash 启动时读取本机会话记录，并按 `os.environ` → `settings.env` → `env_passthrough` 的顺序合并，同名项取会话值。续接请求成功后，下一次 bash 调用会读到新配置，已启动的子进程仍使用启动时收到的环境。全局 `PATH` 仍按原规则追加。经由 bash 启动的 skill 命令继承同一环境。

当会话环境变化而工具授权范围一致时，新的 Code Mode 调用会从空解释器开始。上一个任务的变量和待处理审批会失效，后续内层 bash 读取当前任务的环境。

会话透传只作用于该会话的 bash 子进程，Runtime 的进程环境和全局设置原样保留。会话 REST 响应、项目导出、WebSocket 事件、日志、系统提示词和工具 schema 不携带变量值。bash 命令直接打印出这些值时，Ginno 在展示和保存命令输出前将它们替换为 `[redacted]`。
