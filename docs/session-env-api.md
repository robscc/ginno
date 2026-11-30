# 会话级 Multica 环境变量

`ginno-pi` 可以在创建 Ginno 会话时，把当前 Multica 任务上下文交给该会话的 bash 工具。`multica chat upload` 等从 bash 启动的命令由此拿到当前任务身份。

## 创建会话

先读 `GET /openapi.json`。`paths["/api/sessions"].post["x-ginno-session-env-passthrough"]` 必须等于 `1`。标记缺失或值不匹配时，shim 停止派发并报告 Runtime 版本不支持。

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

## 续接校验

有任务环境的 shim 在打开会话 WebSocket 前，向 `POST /api/sessions/{id}/env/verify` 发送 `{"env_passthrough": {"MULTICA_TASK_ID": "task-42", "MULTICA_WORKSPACE_ID": "workspace-7"}}`。它将完整字典与会话创建时保存的配置比较，键的顺序无关。相同时返回 `{"ok":true}`。旧会话与 `{}` 匹配。校验请求不修改会话。

| HTTP 状态 | `code` | 说明 |
| --- | --- | --- |
| 422 | `env_key_not_allowed` | `issues[].field` 是未获准的键，例如 `MULTICA_EXTRA` 或 `PATH` |
| 422 | `invalid_configuration` | 字典格式、项数或值不合规。变量相关诊断的 `issues[].field` 为 `env_passthrough` |
| 422 | `env_passthrough_mismatch` | 续接提供的键或值与会话记录不同 |
| 404 | `session_not_found` | 续接引用的会话已不存在 |

## 生效范围

会话记录保存这份字典；Runtime 重启或重建会话工具时从记录恢复。bash 启动时按 `os.environ` → `settings.env` → `env_passthrough` 的顺序合并，同名项取会话值。全局 `PATH` 仍按原规则追加。经由 bash 启动的 skill 命令继承同一环境。

会话透传只作用于该会话的 bash 子进程，Runtime 的进程环境和全局设置原样保留。会话 REST 响应、项目导出、WebSocket 事件、日志、系统提示词和工具 schema 不携带变量值。bash 命令直接打印出这些值时，Ginno 在展示和保存命令输出前将它们替换为 `[redacted]`。
