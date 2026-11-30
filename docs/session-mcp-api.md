# Ginno 会话级 MCP 接口

本接口供本机 `ginno-pi` 把 Multica（智水 2.0）任务附带的 MCP 服务器交给指定的 Ginno 会话。创建成功表示资料已通过本机信任检查，且所有指定服务器已经完成 MCP `initialize` 和 `tools/list`。

## 能力探测与 shim 契约

在创建会话前请求 runtime 的 `GET /openapi.json`。`paths["/api/sessions"].post["x-ginno-session-mcp"]` 必须为 `1`。同一操作的请求模型声明了 `mcp_servers`，成功响应声明了 `mcp`。没有能力标记的 runtime 可能会忽略未知字段，因此 shim 应在创建会话前报出版本不支持。

```bash
curl -fsS http://127.0.0.1:8787/openapi.json | jq -e '.paths["/api/sessions"].post["x-ginno-session-mcp"] == 1'
```

`ginno-pi` 只需静态解析 Multica 生成的已知扩展格式，从 `const servers = JSON.parse(...)` 提取数据并转换成下方的数组。遇到无法识别的格式、不可表示的配置或不支持的传输类型，直接报错。扩展不需要执行，也不需要移动或删除 daemon 管理的原始文件。业务任务正文继续使用 WebSocket `invoke.message`，技能目录继续用 `skill_paths`，MCP 配置只用 `mcp_servers`。

发送非空 `mcp_servers` 后，shim 应验证 HTTP 200、`ok: true`、非空 `id`、`mcp.version: 1`，以及 `mcp.servers` 中每个请求名称都对应 `state: "connected"`。一个服务器可以连接成功并返回零个工具。任何条件不满足时，停止派发该任务并报告错误。`.mcp` 缺失不能当作接受。之后可按会话读取 `GET /api/sessions/{id}/mcp`。

## 本机信任与认证

由本机操作者预先创建 `$GINNO_HOME/mcp/session-trust.json`（默认位于 `~/.ginno/mcp/`）。每项授权同时约束**服务器名称和完整 URL**，包括路径、端口和尾部斜杠。文件不存在或条目不匹配时拒绝连接。任务载荷无法写入信任配置。

```json
{
  "servers": {
    "knowledge": {
      "url": "https://knowledge.example.com/mcp",
      "header_refs": {
        "Knowledge-Token": "multica-knowledge"
      }
    }
  }
}
```

`header_refs` 可省略，最多 16 项。值是 `$GINNO_HOME/mcp/session-credentials/` 中的文件名，匹配 `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`。每个文件包含一个完整请求头值。有需要时，文件里写完整的 `Bearer …` 值。默认使用目录权限 `0700`、文件权限 `0600`，由运行 Ginno 的用户持有。runtime 拒绝符号链接、非普通文件及可被组或其他用户访问的文件。认证值须为单行可打印 ASCII，最多 4,096 字节，允许末尾换行。此凭据方式需要 POSIX 文件权限。无认证的服务器可以省略 `header_refs`。

凭据只在连接时读取到内存。会话记录保存已批准的名称和 URL 摘要。REST 响应和 WebSocket 错误给出诊断码，避免回显请求内容、认证头或上游异常正文。工具结果中的原样凭据值会脱敏，回显凭据的工具目录会在注册前拒绝。操作者应为可信的 MCP 服务配置凭据，URL 应是普通端点地址。修改凭据文件后，下次 turn 或显式替换重新检查配置。移除授权后，下次 turn 拒绝执行并关闭旧连接。

## POST /api/sessions

`mcp_servers` 可省略，默认空数组，最多 8 个对象。每个对象仅接受下表字段。

| 字段 | 必填 | 取值 |
| --- | --- | --- |
| `name` | 是 | 每个请求内唯一，1–64 字符，首字符为 ASCII 字母或数字，其余可用 ASCII 字母、数字、下划线、点和连字符。须匹配本机批准的名称。 |
| `transport` | 是 | `streamable-http` 或等价的 `http`，均使用 MCP Streamable HTTP。 |
| `url` | 是 | 最长 2,048 字符。允许 HTTPS，以及用于本地服务的字面地址 `http://127.0.0.1`、`http://[::1]`。允许端口和路径。禁止 userinfo、查询串、片段或空白。连接不跟随重定向。 |

仅用于在本机执行的会话。远端、渠道和纯委托回放会话拒绝非空 `mcp_servers`。首版不支持 `stdio`、独立 SSE 传输、任意命令或环境变量注入、内联认证头、OAuth 交互，以及 scoped MCP Apps 资源/回调。Streamable HTTP 自身的 SSE 响应仍由 SDK 处理。任务下发明文令牌时，shim 必须报告配置需要本机预先配置凭据引用，不能把令牌透传或拼进 URL。

### 请求示例

```http
POST /api/sessions
Content-Type: application/json
```

```json
{
  "project_slug": "default",
  "workspace": "",
  "agent_id": "dev",
  "title": "智水任务",
  "mcp_servers": [
    {
      "name": "knowledge",
      "transport": "streamable-http",
      "url": "https://knowledge.example.com/mcp"
    }
  ]
}
```

### 成功响应节选

```json
{
  "ok": true,
  "id": "72966d5194d944c79ee784ad7507f090",
  "mcp": {
    "ok": true,
    "version": 1,
    "servers": [
      {
        "name": "knowledge",
        "state": "connected",
        "tools": ["session_mcp_knowledge_e0f895872d65_6a40850230be_find_docs"]
      }
    ]
  }
}
```

初始化和工具发现最多等待 10 秒，各服务器并行尝试。每台服务器最多发现 16 页、256 个工具。只要有一台失败，本次创建整体失败，已建立的连接随即回收。其他创建字段和模型错误沿用原接口语义。

## 查询、替换与清理

| 接口 | 行为 |
| --- | --- |
| `GET /api/sessions/{id}/mcp` | 返回与创建响应的 `mcp` 同形的对象。`pending` 表示尚未恢复连接，`disconnected` 表示已有失败或断连。`error` 随有诊断的服务器返回。此查询不发起网络连接。 |
| `PUT /api/sessions/{id}/mcp` | 用 `{"mcp_servers": [...]}` 全量替换。空数组移除该会话的 MCP。正在运行、压缩或等待批准/回答时返回 409。新配置全部连接并发现工具后才替换，失败保留旧配置。替换后下一轮绑定新工具集。 |
| `DELETE /api/sessions/{id}` | 随会话元数据删除引用并关闭该会话的连接。SDK 向支持 MCP 会话终止的服务发送 DELETE。本机信任配置和凭据文件由操作者管理。 |

同一会话在后续 turn 和 WebSocket 重连时复用健康连接。连接异常时，单次调用不自动重放，下一轮重新连接。连接恢复失败会产生含 `code` 和 `issues` 的 WebSocket `error`，业务消息不会进入模型。runtime 优雅退出会关闭连接。重启后读取保留的配置引用，在下一次新 turn、审批续接或 checkpoint 重试时重新授权和连接。空闲会话的图缓存被淘汰后也按同一方式恢复。

## 工具隔离与权限

全局工具保留 `mcp_…`，会话工具使用 `session_mcp_…`。即使全局服务器、会话服务器和原始工具都同名，模型也看到两个不同名称，调用分别路由到各自的连接。同一会话内重复服务器名或一台服务器上报重复的模型工具名会被拒绝。不同会话分别建立 MCP ClientSession，子会话不会自动继承这些连接。

API 里的 `tools` 是发现的模型工具名，绑定和执行仍应用会话工具策略、代理 `tools_allow`、PreToolUse 以及现有允许、拒绝、询问和特权模式。`minimal` 模式隐藏所有 MCP，`mcp_tools_disabled` 可用完整工具名禁用单个 scoped 工具。已有的全局 `mcp_*` 规则继续匹配原工具，限制型代理可以用 `session_mcp_*` 或具体工具名授权 scoped 工具。`/api/mcp` 与全局 `mcp.json` 保持独立。

## 错误示例

| HTTP 状态 | `code` | 定位方式 |
| --- | --- | --- |
| 422 | `invalid_configuration` | `issues[].index` 为数组下标，从 0 开始。`field` 指出已知字段。`unsupported_transport`、`duplicate_name`、`invalid_field` 分别定位传输、重复名称或无效字段。 |
| 422 | `local_executable_session_required` | 配置用于不在本机执行的会话。 |
| 403 | `endpoint_not_trusted` | `issues[].index` 对应缺少本机授权的请求项。 |
| 502 | `connection_failed` | `issues[].server` 对应失败的已授权服务器。诊断码包括 `initialize_or_list_tools_failed`、`connect_timeout` 和 `local_credentials_or_grant_invalid`。 |
| 404 | `session_not_found` | 查询和替换时会话不存在。 |
| 409 | `session_busy` | 等执行或等待状态结束后重新提交替换。 |

```json
{
  "ok": false,
  "code": "connection_failed",
  "error": "Session MCP: connection_failed: knowledge (initialize_or_list_tools_failed)",
  "issues": [
    {"index": 0, "server": "knowledge", "code": "initialize_or_list_tools_failed"}
  ]
}
```

## 验证

```bash
cd packages/runtime
uv run --group test --extra docs pytest -q tests/e2e/test_session_mcp.py
uv run --group test --extra docs pytest -q tests/api/test_openapi_contract.py
```

端到端用例使用实际 MCP HTTP 连接与 WebSocket，并以可记录工具绑定和输入的测试模型验证工具能够审批和执行。覆盖同名全局工具、双会话连接隔离、后续 turn、替换失败回滚、断连、真实进程重启、删除、拒绝 stdio/未授权地址/重定向，以及凭据未进入 REST、会话文件、日志和模型输入。
