# 代聊连接器插件 v1

代聊插件可提供固定单聊，或让用户在发起委托时从同一个已配置账号选择不同单聊。用户在管理页明确点击「安装」后，Ginno 才拉取默认分支并执行插件的协议探测。运行中的连接器和既有手配 shim 共用 [JSON Lines v1 协议](delegated-chat-shim.md)。

## 独立插件仓库

Git 仓库根目录提供 `ginno-connector.json`。提交内的 `entry` 指向单个普通 `.py` 文件，只依赖 Python 标准库。`manifest_version`、`protocol_version` 均为整数 `1`。清单拒绝未知字段和重复键。插件 ID 匹配 `[a-z][a-z0-9-]{0,62}`，字段 ID 匹配 `[a-z][a-z0-9_]{0,47}`。同一个插件 ID 只能安装一次，建议使用可区分仓库的 ID。`name` 和 `label` 为 1–100 字符的显示文本，`fields` 最多 24 项。

```json
{
  "manifest_version": 1,
  "protocol_version": 1,
  "id": "example-dm",
  "name": "Example DM",
  "entry": "src/shim.py",
  "auto_reply": true,
  "fields": [
    {"id": "team", "label": "工作区 ID"},
    {"id": "account", "label": "登录账号 ID"},
    {"id": "peer", "label": "对方账号 ID"},
    {"id": "dm", "label": "单聊 ID"},
    {"id": "account_label", "label": "账号显示名", "required": false},
    {"id": "token", "label": "用户令牌", "secret": true}
  ]
}
```

`auto_reply`、`auto_start`、`calendar_read`、`contact_discovery` 和字段的 `secret`、`auto_fill` 默认 `false`，`required` 默认 `true`，`fields` 默认 `[]`。字段值为最多 4096 字符的字符串。渠道特有的 ID、凭据和权限校验由插件执行。

可选的公开账号字段支持 `"auto_fill": true`。当这些字段留空时，检查模式在 `bindings.list` 的结果中用 `resolved_values` 返回已核对的值。这个对象只包含留空的 `auto_fill` 字段，各值都需非空。宿主保存该次核对得到的值，并传给正式运行模式。账号之后按保存的值执行。明确填写的账号字段优先。

声明 `"contact_discovery": true` 时，表单只需配置账号。三种启动模式的 `hello` 都必须声明 `contact_discovery=true`。检查模式的 `bindings.list` 必须实际验证账号，可返回空数组，或者返回已配置的旧绑定。随后宿主用 `contacts.list {"query":""}` 测试最近单聊的读取，空数组表示读取成功。正式模式用 `contacts.list` 搜索和 `contacts.bind` 核验并保存用户选中的单聊。`binding_ref` 只对应一条单聊，重复选中同一单聊返回同一个引用。插件在 `--data-dir` 下持久化已选单聊及各自的台账。账号在尚无任何绑定时也可在线。托管模式的重新授权由渠道自身的登录入口处理。

### 启动模式

Ginno 以 `python -I -S -B <pinned-entry>` 启动插件，追加以下三种模式之一。开发环境使用 runtime 的 Python，桌面包从固定系统目录查找外部 Python 3。插件在 stdin 读取请求，stdout 只输出 JSON Lines 协议帧，收到 EOF 后清理并退出。宿主负责提供工作目录和启动参数。

| 模式 | 启动参数 | 必须实现的行为 |
|---|---|---|
| 安装协议探测 | `--ginno-probe` | 只回复 `hello`。无需凭据或网络，无远端操作。`auto_reply_cursor`、`auto_start_cursor`、`calendar_read` 和 `contact_discovery` 按清单声明。 |
| 只读连接测试 | `--ginno-check --config <path> --secrets <path> --data-dir <path>` | `hello` 后用 `bindings.list` 核对授权账号。固定模式返回唯一单聊，由 `sync.head` 检查其历史；发现模式用 `contacts.list` 检查最近单聊。检查模式拒绝订阅、ACK、选人绑定、授权跳转和发信。 |
| 浏览器授权 | `--ginno-authorize --config <path> --secrets <path> --data-dir <path>` | 支持账号登录的插件实现。`hello` 声明 `account_login=true`，之后接受一次 `account.login {}`。只在收到请求时调用渠道的官方登录流程，成功后返回 `authorized=true` 和已核对的 `resolved_values`。 |
| 正式运行 | `--ginno-run --config <path> --secrets <path> --data-dir <path>` | 实现 v1 协议。固定模式保持配置时的唯一 `binding_ref`。发现模式返回所有已核对并保存在本机的绑定。台账、游标和去重键持久化到 `--data-dir`。 |

`config.json` 的结构为 `{"mode":"review","values":{"peer":"user-id"}}`。`secrets.json` 是独立 JSON 对象，例如 `{"token":"…"}`。两份文件路径均为绝对路径，启动参数和环境变量只包含路径。插件无须在返回帧中填充 `instance_id`，由宿主绑定进程身份。账号标签、错误和日志应始终脱敏。

支持浏览器授权的插件在检查模式的 `hello` 中声明 `account_login=true`。检查模式仍只读，`AUTH_REQUIRED` 会由宿主映射为 `LOCAL_LOGIN_REQUIRED`。桌面点击「测试连接」后可进入同一账号的官方登录，登录完成后按核对过的账号自动重测。安装、更新和保存流程沿用独立的只读检查。

在检查和运行模式，`auto_reply_cursor=true` 仅用于已经配置 `mode=auto` 且渠道人机授权有效的绑定。旧的后续自动发送模式需要用户批准首句。常规确认和 auto 模式下由用户确认的发送均带 `approved_cursor`。启用 auto 的后续自动发信带 `auto_reply_cursor`，每次请求只能含一个游标字段。插件在写渠道前重新核对账号、单聊、最新持久游标和连续 ACK。以 `send_key` 查证未知投递，宿主不会重提未知的自动发送。

独立的 `auto_start` 清单项对应 `auto_start_cursor`。新版宿主只在用户于原会话明确授权当前 `full_auto` 委托、接收游标匹配且授权未到期时才提供该字段。`auto_start_cursor`、`auto_reply_cursor`、`approved_cursor` 互斥。回执未知沿用原发送键核实。`calendar_read` 对应同一绑定账号的 `calendar.self_busy {binding_ref,start,end}`，只返回已核对的忙闲状态。

### 安装与本地存储

- 安装源接受 `https://host/组织/仓库.git` 形态的 Git 地址及 HTTPS 默认端口。仓库路径允许多级命名空间和可选 `.git` 后缀。URL 内的用户名、密码、查询、片段、转义字符和非 HTTPS 协议均会被拒绝。Git 使用独立配置及目录，禁用重定向、凭据助手和终端凭据提示。本版适用于无需额外凭据的仓库。
- 宿主浅克隆裸仓库，固定 `HEAD^{commit}`，仅从该提交读取普通 blob 的清单和入口。清单限 32 KiB，入口限 2 MiB。宿主跳过仓库 checkout、hooks、子模块、依赖安装和自定义脚本，并在每次启动时重新校验固定入口摘要。
- 源和配置保存在 `$GINNO_HOME/delegated-connectors`。POSIX 目录使用 `0700`，凭据 JSON 使用 `0600`。凭据文件为本地明文，需要依靠本机账户权限保护。进程使用私有工作目录、独立会话和最小环境，仍以本机用户权限运行。只有信任仓库来源才应确认安装。
- 安装成功后初始状态为 `unconfigured`。保存经验证的配置后会激活一条 `ShimPool` 实例。配置发生实质变更时创建新实例，退休旧实例后切换。旧委托仍引用原实例和原台账，可由用户结束。配置降级到 `review` 且账号和凭据未变时直接撤销 auto 资格，网关无需在线。配置文件不变的保存幂等。
- 「从 Git 更新」只使用该插件原先的仓库地址和插件 ID。账号已配置时，更新先用现有配置验证新版，再重启托管进程，沿用配置、实例 ID 和台账目录。重新连接时按原游标核对，有缺口的委托会暂停。新版可读取旧配置里的已验证绑定。已有配置验证失败时保留当前版本，新进程无法重新连接时恢复旧版。
- `$GINNO_HOME/delegated-chat-shims.json` 继续按手配方式读取。

## Web 管理页 API

路径前缀为 `/api/delegated-chat/plugins`，沿用代聊桌面 Origin 校验。写请求使用 `Content-Type: application/json`。插件路由错误以 HTTP 状态和 `{ "code": "…" }` 返回，前端按 `code` 本地化，避免将原始输入和第三方错误直接展示给用户。

| 方法与路径 | 请求 | 成功响应 |
|---|---|---|
| `GET /api/delegated-chat/plugins` | 无 | `200 {plugins: ConnectorView[]}` |
| `POST /installations` | `{url: string}`，仅在用户确认安装时调用 | `202 InstallView` |
| `GET /installations/{job_id}` | 无 | `200 InstallView` |
| `POST /{plugin_id}/updates` | `{revision: number}`，用户确认更新时调用 | `202 InstallView` |
| `POST /{plugin_id}/test` | `ConnectorConfig` | `200 {ok, stages, error}` |
| `POST /{plugin_id}/authorize` | `ConnectorConfig` | `200 {connection: ConnectionTest, resolved_values}` |
| `PUT /{plugin_id}/config` | `ConnectorConfig` | `200 ConnectorView` |

`InstallView` 含 `id`、`url`、`state`、`stages`、`plugin_id`、`error`。轮询到 `state` 为 `succeeded` 或 `failed`；运行态为 `running`。字段 `stages` 包含 `clone`、`manifest`、`protocol` 三项，依次对应 Git 拉取、清单与入口验证、子进程 `hello` 及安装发布。每项状态为 `waiting`、`running`、`passed` 或 `failed`。成功时 `plugin_id` 非空，失败时 `error` 为短错误码。重复提交运行中的同一规范地址返回同一 `id`。失败后重复提交同一 URL 开始新任务。已安装仓库返回 `409 ALREADY_INSTALLED`。任务进度保存在当前 runtime，重启后以持久插件列表为准。近期任务保留上限为 64，同时安装上限为 4，超限返回 `429 TOO_MANY_INSTALLS`。

`ConnectorView` 含 `manifest`、`url`、`commit`、`revision`、`instance_id`、`status`、`mode`、`values`、`secret_fields_set`。`status` 为 `unconfigured`、`online` 或 `offline`，`online` 表示正式进程已完成 `hello` 并核对账号。固定模式返回已配置的绑定，发现模式可以返回空列表。连接测试结果单独展示。前端用 `manifest.fields` 构建表单，用 `manifest.auto_reply` 控制是否显示「首条确认，后续自动回复」，可用 `secret_fields_set` 标注已保存。已有 `/api/delegated-chat/bindings` 直接返回活动托管插件绑定。`mode=auto` 仅允许用户为具体委托选择自动档。

```json
{
  "revision": 0,
  "mode": "review",
  "values": {"team": "T123", "account": "U123", "peer": "U456", "dm": "D789"},
  "secrets": {"token": "<用户输入>"}
}
```

`ConnectorConfig.values` 提交完整的公开字段。已保存秘密留空时从 `secrets` 对象省略该字段以保留，提交 `null` 可清除可选秘密。`revision` 来自最近的插件列表或保存响应。发生 `409 STALE_CONFIG` 时刷新列表并让用户核对后再保存。首次保存，以及凭据、单聊或 auto 资格的变化，在写入前执行只读验证。`POST /test` 只测试当前表单，返回 `account_binding` 和 `history_read` 阶段及错误码 `ACCOUNT_OR_BINDING_UNREADABLE` 或 `HISTORY_UNREADABLE`。发现模式对应 `ACCOUNT_UNREADABLE` 和 `DISCOVERY_UNAVAILABLE`。该调用启动临时子进程，测试后回收进程并清理临时文件。保存验证失败返回 `422` 及相同错误码。`POST /test` 无需先保存，可帮助用户确认现有配置或未提交变更。

## 验收命令

在集成 worktree 根目录运行。API 回归用受控本地 Git fixture 和假 shim 进程，覆盖重试、并发、只读、配置保密、重启和真实 `ShimPool` 接入。

```bash
uv run --directory packages/runtime --locked --group test --extra docs pytest -q \
  tests/api/test_delegated_connectors.py tests/api/test_delegated_chat_api.py \
  tests/api/test_openapi_contract.py tests/unit/test_delegated_chat_shim.py \
  tests/unit/test_delegated_chat_coordinator.py tests/unit/test_delegated_chat_store.py \
  tests/unit/test_delegated_chat_turns.py tests/unit/test_event_contract.py \
  tests/unit/test_startup_tasks.py
uv run --directory packages/runtime --locked --group test --extra docs ruff check .
```

独立插件仓库也应使用本地假渠道验证三种启动模式，捕获 `--ginno-check` 发出的渠道请求并断言只有授权、会话与历史的读取调用。自动档应断言首句带 `approved_cursor`，后续自动发送带 `auto_reply_cursor`，未知结果只通过 `send.lookup` 核查。
