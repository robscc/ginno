# Ginno 会话级 MCP 接口

Multica 命令需要任务身份环境变量时，见 [会话级环境变量接口](session-env-api.md)。

本接口供本机 `ginno-pi` 把 Multica（智水 2.0）任务附带的 MCP 服务器交给指定的 Ginno 会话。创建成功表示资料已通过本机信任检查，且所有指定服务器已经完成 MCP `initialize` 和 `tools/list`。

## 能力探测与 shim 契约

在创建会话前请求 runtime 的 `GET /openapi.json`。`paths["/api/sessions"].post["x-ginno-session-mcp"]` 必须为 `1`。请求若使用 `mcp_trust_dir`，还须检查 `x-ginno-session-mcp-trust-dir`。请求若使用 `request_headers`，还须检查 `x-ginno-session-mcp-request-headers`。所需标记缺失或值不为 `1` 时，shim 应停止派发并报告版本不支持。

```bash
curl -fsS http://127.0.0.1:8787/openapi.json | jq -e '
  .paths["/api/sessions"].post |
  .["x-ginno-session-mcp"] == 1 and
  .["x-ginno-session-mcp-trust-dir"] == 1 and
  .["x-ginno-session-mcp-request-headers"] == 1
'
```

`ginno-pi` 只需静态解析 Multica 生成的已知扩展格式，从 `const servers = JSON.parse(...)` 提取数据并转换成下方的数组。遇到无法识别的格式、不可表示的配置或不支持的传输类型，直接报错。扩展不需要执行，也不需要移动或删除 daemon 管理的原始文件。业务任务正文继续使用 WebSocket `invoke.message`，技能目录继续用 `skill_paths`。使用会话信任目录时，shim 同时提交 `mcp_servers` 和运维预先分配的 `mcp_trust_dir`。

发送非空 `mcp_servers` 后，shim 应验证 HTTP 200、`ok: true`、非空 `id`、`mcp.version: 1`，以及 `mcp.servers` 中每个请求名称都对应 `state: "connected"`。一个服务器可以连接成功并返回零个工具。任何条件不满足时，停止派发该任务并报告错误。`.mcp` 缺失不能当作接受。使用覆盖目录时，`mcp.trust_dir` 会返回选定目录的绝对真实路径。使用已有会话时，shim 可先用 `GET /api/sessions/{id}/mcp` 核对。

## 本机信任与认证

由本机操作者预先创建 `$GINNO_HOME/mcp/session-trust.json`（默认位于 `~/.ginno/mcp/`）。每项授权同时约束**服务器名称和完整 URL**，包括路径、端口和尾部斜杠。runtime 仅连接能在本机策略中匹配到授权的端点。本机操作者预置授权与凭据文件。任务载荷可以引用已获授权的服务器和目录，并为该 grant 声明的非凭据头提供值。

```json
{
  "directories": ["/Users/operator/mcp-trust"],
  "servers": {
    "knowledge": {
      "url": "https://knowledge.example.com/mcp",
      "header_refs": {
        "Knowledge-Token": "multica-knowledge"
      },
      "passthrough_headers": ["X-Multica-Task-Id"]
    }
  }
}
```

`header_refs` 可省略，最多 16 项。值是与信任文件同目录的 `session-credentials/` 中的文件名，匹配 `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`。每个文件包含一个完整请求头值。有需要时，文件里写完整的 `Bearer …` 值。默认使用目录权限 `0700`、文件权限 `0600`，由运行 Ginno 的用户持有。runtime 拒绝符号链接、非普通文件及可被组或其他用户访问的文件。认证值须为单行可打印 ASCII，最多 4,096 字节，允许末尾换行。此凭据方式需要 POSIX 文件权限。无认证的服务器可以省略 `header_refs`。

### 非凭据请求头

在对应服务器的 grant 中，以 `passthrough_headers` 列出允许由任务提供的非凭据头名称。名称比较忽略大小写。省略或留空此列表时，请求中的任何透传头都会被拒绝。`Knowledge-Token`、`Authorization` 等凭据头由本机 `header_refs` 引用读取。shim 从任务扩展中提取已配置的非凭据头，如 `X-Multica-Task-Id`，并放入 `request_headers`。shim 使用 `GINNO_PI_MCP_TRUST_DIR` 指向的信任文件。未配置此目录，或覆盖目录里缺少 `session-trust.json` 时，使用 `$GINNO_HOME/mcp/session-trust.json`（默认 `~/.ginno/mcp/`）。若 shim 与 Runtime 使用独立数据目录，应让 shim 的 `GINNO_HOME` 指向所连 Runtime 的数据目录。未获授权的扩展头只记录名称，便于定位配置遗漏。

`request_headers` 中与 `header_refs` 重名的头一律拒绝。`Authorization` 以及以下保留头也一律拒绝，即使它们出现在 `passthrough_headers` 中。

- `Host`、`Origin`、`Cookie`、`Connection`、`Transfer-Encoding`、`Accept`、`Proxy-Authorization`、`Upgrade`、`TE`、`Trailer`、`Expect`
- 以 `content-`、`mcp-`、`sec-` 或 `proxy-` 开头的名称

runtime 先校验透传头，再从 `header_refs` 加载凭据，并将两者合并到发往该授权端点的请求。凭据头始终优先。

### 会话信任目录

全局 `session-trust.json` 的 `directories` 登记绝对目录路径。请求可选择列出的目录本身或其现有子目录。runtime 比较真实路径，符号链接指向白名单外的请求会被拒绝。省略或留空 `directories` 时，所有目录覆盖请求都会被拒绝。覆盖目录里的 `directories` 对白名单无效。操作者应登记自己管理的专用路径，并在任务可写目录之外存放信任文件及凭据。

例如，`/Users/operator/mcp-trust/task-42/` 可以存放 `session-trust.json` 和 `session-credentials/multica-knowledge`。信任文件使用相同的 `servers` 结构。该文件存在时，它和同目录的凭据目录共同作为完整的配置来源。只有 `session-trust.json` 缺失时，授权和凭据才一起回落到 `$GINNO_HOME/mcp/`。覆盖信任文件须为当前用户持有的普通文件，组和其他用户不可写。覆盖凭据文件须为 `0600`，信任文件、凭据子目录及凭据文件均拒绝符号链接。

凭据只在授权检查时读取到内存。会话记录保存已批准的名称和 URL 摘要，使用覆盖目录时另存其绝对真实路径 `mcp_trust_dir`。REST 响应和 WebSocket 错误给出诊断码，避免回显请求内容、认证头或上游异常正文。工具结果中的原样凭据值会脱敏，回显凭据的工具目录会在注册前拒绝。操作者应为可信的 MCP 服务配置凭据，URL 应是普通端点地址。每个 turn 和显式替换都会重新校验凭据及透传白名单。移除端点授权、目录白名单条目或会话使用的透传头授权后，下次 turn 拒绝执行并关闭旧连接。

## POST /api/sessions

`mcp_trust_dir` 为可选字符串或 `null`。绝对目录路径必须位于全局 `directories` 白名单内，并且请求必须携带非空的 `mcp_servers`，否则返回 HTTP 422。省略字段或传 `null` 时继续从 `$GINNO_HOME/mcp/` 读取配置。

`mcp_servers` 可省略，默认空数组，最多 8 个对象。每个对象仅接受下表字段。

| 字段 | 必填 | 取值 |
| --- | --- | --- |
| `name` | 是 | 每个请求内唯一，1–64 字符，首字符为 ASCII 字母或数字，其余可用 ASCII 字母、数字、下划线、点和连字符。须匹配本机批准的名称。 |
| `transport` | 是 | `streamable-http` 或等价的 `http`，均使用 MCP Streamable HTTP。 |
| `url` | 是 | 最长 2,048 字符。允许 HTTPS，以及用于本地服务的字面地址 `http://127.0.0.1`、`http://[::1]`。允许端口和路径。禁止 userinfo、查询串、片段或空白。连接不跟随重定向。 |
| `request_headers` | 否 | 字符串字典，默认 `{}`，最多 16 项。键匹配 `^[A-Za-z][A-Za-z0-9-]{0,63}$`，忽略大小写后唯一。值最多 512 个可打印 ASCII 字符（`0x20–0x7E`），禁止换行及控制字符。发送时按 HTTP 规则去掉值的首尾空格。 |

仅用于在本机执行的会话。远端、渠道和纯委托回放会话拒绝非空 `mcp_servers`。当前支持 Streamable HTTP 及其 SSE 响应。shim 使用已预置授权和凭据的本机目录。API 拒绝原始 `headers` 对象、带凭据的 URL、独立 SSE、`stdio`、任意命令和环境变量注入。目前 OAuth 交互与会话级 MCP Apps 资源或回调也不在接口范围内。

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
  "mcp_trust_dir": "/Users/operator/mcp-trust/task-42",
  "mcp_servers": [
    {
      "name": "knowledge",
      "transport": "streamable-http",
      "url": "https://knowledge.example.com/mcp",
      "request_headers": {
        "X-Multica-Task-Id": "multica-trace-97b2"
      }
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
    "trust_dir": "/Users/operator/mcp-trust/task-42",
    "servers": [
      {
        "name": "knowledge",
        "state": "connected",
        "request_header_names": ["x-multica-task-id"],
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
| `GET /api/sessions/{id}/mcp` | 查询工具与连接状态。`pending` 表示尚未恢复连接，`disconnected` 表示已有失败或断连。使用覆盖目录时返回 `trust_dir`，为配置了透传头的服务器返回 `request_header_names`。shim 可在续接前传入 `mcp_trust_dir` 查询参数，和原会话保存的路径核对。查询不发起网络连接。 |
| `PUT /api/sessions/{id}/mcp` | 用 `{"mcp_servers": [...]}` 全量替换。新数组为每台服务器提供完整的 `request_headers`，省略表示空字典。空数组移除服务器及其透传头，并保留会话的信任目录。可附带 `mcp_trust_dir` 核对原目录。正在运行、压缩或等待批准/回答时返回 409。新配置全部连接并发现工具后才替换，失败保留旧配置。替换后下一轮绑定新工具集。 |
| `DELETE /api/sessions/{id}` | 随会话元数据删除引用并关闭该会话的连接。SDK 向支持 MCP 会话终止的服务发送 DELETE。本机信任配置和凭据文件由操作者管理。 |

续接与替换沿用创建时选定的信任目录。客户端传入的目录与保存路径不一致时，REST 接口返回 `422 trust_dir_mismatch`。同一会话在后续 turn 和 WebSocket 重连时复用健康连接。连接异常时，单次调用不自动重放，下一轮重新连接。连接恢复失败会产生含 `code` 和 `issues` 的 WebSocket `error`，业务消息不会进入模型。runtime 优雅退出会关闭连接。重启后读取保留的配置引用，在下一次新 turn、审批续接或 checkpoint 重试时重新授权和连接。空闲会话的图缓存被淘汰后也按同一方式恢复。透传值随 MCP 服务器配置保存在本机会话记录。创建、查询和替换返回小写头名称。会话元数据接口、项目导出和错误诊断省略透传值。

## 工具隔离与权限

全局工具保留 `mcp_…`，会话工具使用 `session_mcp_…`。即使全局服务器、会话服务器和原始工具都同名，模型也看到两个不同名称，调用分别路由到各自的连接。同一会话内重复服务器名或一台服务器上报重复的模型工具名会被拒绝。不同会话分别建立 MCP ClientSession，子会话不会自动继承这些连接。

API 里的 `tools` 是发现的模型工具名，绑定和执行仍应用会话工具策略、代理 `tools_allow`、PreToolUse 以及现有允许、拒绝、询问和特权模式。`minimal` 模式隐藏所有 MCP，`mcp_tools_disabled` 可用完整工具名禁用单个 scoped 工具。已有的全局 `mcp_*` 规则继续匹配原工具，限制型代理可以用 `session_mcp_*` 或具体工具名授权 scoped 工具。`/api/mcp` 与全局 `mcp.json` 保持独立。

## 错误示例

| HTTP 状态 | `code` | 定位方式 |
| --- | --- | --- |
| 422 | `invalid_configuration` | `issues[].index` 为数组下标，从 0 开始。`field` 指出已知字段。`request_headers` 的名称、值或数量不合规时，`field` 为 `request_headers`。单独提交目录时，`mcp_trust_dir` 的诊断码为 `requires_mcp_servers`。其他诊断码包括 `unsupported_transport`、`duplicate_name` 和 `invalid_field`。 |
| 422 | `header_not_allowed` | 透传头未获 grant 授权、属于保留头或与凭据头重名。`issues[].server` 指明服务器，`field` 为 `request_headers.<小写头名>`，`code` 为 `header_not_allowed`。 |
| 422 | `trust_dir_not_allowed` | 目录无法解析、真实路径越过白名单，或原目录已不再获准。创建请求失败时不会生成会话。 |
| 422 | `trust_dir_mismatch` | 续接查询或替换请求指定的目录与会话记录不一致。 |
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
uv run --group test --extra docs pytest -q tests/unit/test_session_mcp*.py tests/e2e/test_session_mcp.py
uv run --group test --extra docs pytest -q tests/api/test_openapi_contract.py
```

端到端用例使用实际 MCP HTTP 连接与 WebSocket，并以可记录工具绑定和输入的测试模型验证工具能够审批和执行。覆盖凭据头与追踪头同时发送、缺任一头时的握手失败、白名单撤销后的拒绝、透传值脱敏与更新、不同信任目录下的隔离和真实进程重启。
