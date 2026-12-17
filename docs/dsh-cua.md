# 单窗口 Computer Use 产品契约

## 从界面开始

1. 打开一个可写的本机根会话，在聊天顶部点 **电脑操作（实验）**。也可从 **连接器 → 电脑操作（实验） · 当前会话** 返回同一张授权卡。打开卡片只查询状态，不探测桌面。可用 Tab 移动焦点，空格切换选择，Enter 确认，关闭实验后按 Esc 收起。
2. 选 **原生** 或 **DSH**，点 **开启实验并检查可用性**。检查结果直接显示在卡内。预检通过仍未授权窗口。要更换后端，先拒绝或撤销。看到签名、宿主路径或版本错误时请先检查软件包，系统授权无法修复这些问题。
3. 原生点 **查找文本编辑窗口**，只查找已打开且未隐藏的系统 TextEdit，不会启动应用。若同时运行多个实例，请重新开启后展开 **手动指定进程**，从活动监视器核对进程号。DSH 要单独勾选允许必要时后台启动 TextEdit，再点 **选择 TextEdit 并列出窗口**。按左上角坐标和宽高辨认目标。列表不含标题。不能确定时点 **拒绝并关闭**。
4. 选择窗口和作用域。默认 **仅读取窗口结构**，另一项会读取并向下滚动一次。点 **确认授权一次** 后，核对授权摘要，可 **撤销并关闭**、**立即执行一次** 或在当前会话发起新一轮聊天使用授权。授权本身不会执行这次读取或滚动。直接执行看卡内回执，聊天工具看消息回执。
5. 请求中可用 **停止并撤销** 或 **我来接管**。这不能撤回已派发的动作，也不会撤销 DSH 长期许可或操作系统权限。超时、断连、结果未知或无法核验时先人工检查。需要重新观察时，先确认旧授权已关闭，再手动开启同一后端、重新选择窗口、仅授权读取。不要重复滚动。只读观察只确认窗口结构可读取，无法证明上次滚动生效。

## 设置与会话

每个本机根聊天的开关保存在 sidecar 内存。初始 `off`，用户仅能选择 `native` 或 `dsh`，不能并用或自动切换。每次开启最多 180 秒，重启或执行一次后关闭。固定系统 `/System/Applications/TextEdit.app`。用户应先打开不含敏感信息的测试文档。两个入口都不提供输入、键盘、任意点击、截图、文件、模型脚本或启动参数。

- 原生需要 macOS 14.2+、已打包固定目录、有效签名和相同叶证书。`NOT_INSTALLED` 缺少 helper，`UNTRUSTED_PATH` 包含开发热切换，`INVALID_SIGNATURE` 校验失败，`SIGNATURE_UNSUPPORTED` 包含 ad-hoc 和不同证书。以上情况均不引导权限设置。签名通过后 `AX_DENIED` 表示辅助功能预检未通过。产品无需录屏。
- DSH 仅接受下文所述版本和 `$GINNO_HOME/cua-dsh-textedit` 私有目录。`profile` 表示需核对模板，`grant` 表示没有可用的既有官方长期授权。Ginno 不生成许可、不代答审批。`TCC` 表示 DSH 预检的辅助功能或录屏未通过，`LOCKED` 表示桌面锁定或无法核实。`protocol` 表示服务或响应不能核验。签名要求 Apple 通用锚、`com.deepseek.dsh` 和 `NAN929V4UM`。只有 `enable` 成功才进入选择阶段。

## 本机界面调用

固定 `POST /api/sessions/{session_id}/computer-use`，JSON 请求，浏览器同源 `Origin`，`X-CUA-Session` 同路径 ID，沿用 `cua-access` 本机校验。授权要求有关联本机 WebSocket、根会话可写且无活动任务或委派。设置页和操作页使用同一个接口。下表的 `G` 是 enable 返回的 generation，`W` 是用户按窗口几何明确选择的 `windows[].window`，不得按顺序默认选中。

| 步骤 | 请求体 | 回读 |
|---|---|---|
| 状态 | `{"command":"status"}` | `stage`、活动时的 `busy`、`backend`、`generation`、`target`、`windows`、`window`、`operation` |
| 开启 | `{"command":"enable","backend":"dsh"}` 或换为 `native` | `stage=select`，未授权树读取 |
| 选择应用 | `{"command":"select","backend":"dsh","generation":"G","allow_launch":true}` | 用户须单独同意可能后台启动 TextEdit 和读取窗口元数据。原生改用 `backend=native`，不传 `allow_launch`。省略 `pid` 时仅允许唯一可见的系统 TextEdit 进程，多实例可显式指定整数 `pid`。返回 `stage=authorize` 和无标题候选 |
| 授权一次 | `{"command":"authorize","backend":"dsh","generation":"G","window":"W","operation":"scroll_down"}` | `stage=granted`。也可只授权 `observe`。原生后续同样使用 `backend=native` |
| 直接终验 | `{"command":"execute","backend":"dsh","generation":"G"}` | `stage=closed`，`result` 和脱敏 `evidence`。再次查询为 `off` |
| 聊天执行 | 授权后直接发起新一轮聊天，跳过直接终验 | 仅注册 `ginno_computer_use` 或 `dsh_computer_use`，唯一参数 `operation` 必须等于本次授权值。工具描述随授权刷新，走既有权限与 Prepare |
| 拒绝、接管或终止 | `{"command":"revoke"}`、`{"command":"takeover"}`、`{"command":"stop"}` | 立即废弃代次、取消在途任务并回收连接。可能已经派发时返回 `outcome=unknown`。不撤销系统和 DSH 长期许可，不关闭目标应用 |

错误时检查 `code` 和 `hint`，仅按 `stage` 进入下一步。`BUSY` 和代次不符不能接着执行。执行失败、连接中断或收到 `OUTCOME_UNKNOWN` 时先人工核实，禁止重放。停止不能撤回已经送达的输入。DSH 共享原生服务受官方生命周期管理，Ginno 仅终止自己的 MCP 进程组。

## 原生失败回执

看到「实验已关闭」时，先读回执和错误码。请求返回 HTTP 200 只表示接口交付了结果。`REJECTED` 表示未派发，`OUTCOME_UNKNOWN` 表示可能已经发生操作，需要先人工核对，禁止自动重放。窗口结构读取失败既可能发生在派发前，也可能发生在滚动后的回读阶段，不能单凭错误码判断是否已经滚动。

| 错误码 | 含义与建议 |
|---|---|
| `AX_DENIED` | 辅助功能检查未通过。在系统设置中核对受信宿主。 |
| `AX_READ` | 无法读取或核验窗口结构。检查窗口是否仍可见、是否有未处理的对话框。 |
| `TREE_LIMIT` | 无法核对控件数量，或超过 256 个节点、16 层深度的限制。检查所选窗口布局。 |
| `NO_GRANT` | 一次性授权不适用于所选窗口或操作。核对窗口与范围。 |
| `IPC_FAILED`、`BAD_FRAME`、`BAD_REPLY` | 与 GinnoAX 通信或回执校验失败。先检查目标状态，不要重放。 |
| `FAILED` | 尚无可公开的具体原因，不能据此判断是权限问题。 |

排障可在运行时日志中搜索 `native_cua_failed`。该事件只记录阶段 `stage`、操作 `operation`、允许公开的错误码 `code` 和是否可能已派发 `possible`。不记录窗口标题、控件内容、会话标识、授权代次或异常正文。

## 回读含义与限制

| 入口 | observe | scroll_down |
|---|---|---|
| 原生 | 最多 256 节点，只返回节点数 | 只对唯一可测量滚动区尝试 `AXScrollDownByPage`。原生保留同一 AX 对象，读回相同控件的垂直滚动条值增加才返回 `SCROLL_POSITION_INCREASED`。不支持该动作时拒绝 |
| DSH | `getAccessibilityTree` 限 256 节点、深度 12，仅返回 `OBSERVED` | 同一连接中再次核对窗口，在相对坐标 `(500,500)` 向下滚一行，再读同窗树，返回 `DISPATCHED_READBACK_CHANGED` 或 `DISPATCHED_READBACK_UNCHANGED`，均为 `verified=null` |

随包 `dsh-cua/src/api.ts:111-125,221-227` 校验状态中的句柄和窗口 ID，并把最近的 snapshotId 交给滚动。`dsh-cua-macos/native/Sources/CuaNative/AXWorker.swift:162-170`、`NativePlatform.swift:148-160` 用 PID 和启动时间复核同一 appHandle。`RequestAdmission.swift:60-65` 要求十进制 UInt32 窗口 ID。应用选择仅一次，随后一直使用同一 MCP 连接里保存的对象，按 ID 唯一匹配，额外核对可见性、标题和几何。DSH 没有公开窗口创建代次，不能排除同一进程内 ID 与全部元数据同时复用。`AXTextFormatter.swift:26-29` 的 valueRoles 不包含 AXScrollBar，树变化无法证明滚动距离或方向，禁用“已验证滚动成功”。原始树仅在受信程序内比较，Ginno 不回传标题、树、截图、stderr 或转录。DSH 自有存储和系统进程仍在信任边界内。

## 窗口计数诊断接口

仅审计 macOS DeepSeek Harness Desktop `0.3.0-rc.2` 当前发行包。适配器固定 `/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`，对启动脚本、`app.asar` 和配置模板锁定 SHA-256。升级或不同构建会关闭委托，需重新比对源码和隔离配置再更新。安装、宿主和专用目录均须可信，摘要不能防御本机同用户恶意修改或替代代码签名验证。

```python
from pathlib import Path
from ginno_runtime.tools.external_agents.dsh_cua import detect, delegate_window_count

async def count_approved_windows(private_dsh_home: Path):
    # 宿主已批准此应用、必要时后台启动，以及窗口计数。参数不得从模型透传。
    target = Path('/System/Applications/Calculator.app')
    return await delegate_window_count(home=private_dsh_home, app=target, timeout=60)
```

`detect(home=..., app=...)` 同步检查，可在线程中运行。仅在临时空目录跑帮助，不开 MCP 连接。`cli_available` 表示能找到普通 CLI，不验证账号或模型。`profile_supported` 表示已核对发行包和帮助。`target_authorized` 表示专用 profile 中是否查到符合要求的长期许可。`cua_loaded` 只有显式委托在同一连接上核对 `tools/list`、程序 schema 和 API 参考后才为真。`None` 表示尚未核验。静态通过返回 `unprobed`，不可缓存为执行许可。

宿主在每次调用前应完成用户确认及 Ginno 的策略检查。计数程序会检查会话未锁定和两项系统权限，再对单一绝对路径调用 `getApp` 和 `getWindows`。**应用未运行时 DSH 可能后台启动它**。未批准启动时不要调用。只支持 `/System/Applications` 直属的 `com.apple.*` 应用。无自由任务、代码、附加参数、输入、截图、续跑或自动回退。未注册到普通委托工具或 UI。

返回 `DelegationResult`。读取 `meta.code` 和 `diagnostic`，仅 `stop_reason == 'success'` 时使用 `meta.window_count`。`dispatched` 表示程序请求写入 MCP 管道，无法证明原生操作已发生。`verified` 表示收到该请求对应的唯一合法计数且进程成功退出，不证明任何桌面变更。原始回复、工具输入、应用路径、stderr、异常正文和转录均不返回。DSH 自身仍可在专用目录保存会话和授权记录。

## 前提与恢复

1. 由可信宿主指定私有、物理绝对路径的 `DSH_HOME`，当前用户所有，权限 `0700`，仅供此目标使用。保留原版 `profiles/cua-mcp`，无 `.env` 或本地插件。勿指向日常 DSH 目录。只读帮助可在空的隔离 HOME 和 DSH_HOME 下用 `dsh --profile cua-mcp --help` 初始化模板。
2. `grant` 时需由用户在同一专用目录的官方 `cua-mcp` 中通过支持 2025 MCP 表单 elicitation 的可信交互客户端自行审查授权。仅接受目标已有的 `Always allow`，拒绝额外长期允许、拒绝记录和旧会话许可。DSH 的长期许可范围包括启动、读取、截图和控制，同 bundle ID 的副本共享许可。若不能接受该范围，保持停用。不要复制、编辑授权文件或启用 `DSH_CUA_CONSENT=allow`。适配器不声明 elicitation，不回答授权问题。锁屏、系统权限缺失或用户撤销时停止操作，由用户自行核对。适配器不会申请系统权限。
3. `profile` 或 `unsupported` 请核对专用目录和版本。`protocol` 请检查服务名、工具和提供方。`operation`、`exit`、`timeout` 或取消后先人工确认现状。任务取消用 `task.cancel()` 并等待 `CancelledError`。正常关闭 stdin，超时或失败终止独立进程组。帮助探测在线程中独立受 10 秒上限约束，取消时可能短暂继续。计数每次新建连接，复核授权代次，不自动重放。取消不会撤销授权或关闭已启动的应用。

## 同版本依据和验证范围

下列路径相对 `app.asar/dsh/node_modules/@deepseek-ai/`。隔离空配置运行两个 profile 的 `--help` 和 `--dump-config`，另用隔离的官方 MCP 运行器验证无桌面程序。

- `dsh-headless/cordis.patch.yml:1-47`、`src/startup.ts:55-65`、`README.zh.md:92`。默认 headless 配置没有 CUA。`--permission-mode` 和 `--approval-policy ask|never` 不提供应用白名单，`never` 拒绝需人工审批的调用。`dsh-headless/src/json-stream.ts:290-327` 的 NDJSON 用 `callId` 关联 `tool_call` 与 `tool_result`，`turn_end.reason` 和 `final.reason` 表示终态。工具完成或模型文本均不能证明授权或效果。普通 `DshBackend` 不变。
- `dsh-cua-mcp/cordis.patch.yml:115-149`、`src/server.ts:154-182,272-281`、`src/consent.ts:55-68,99-114`。独立 stdio MCP 服务无模型。注册表动态提供 `cua_run_code`，其余为参考和重置工具。`allow` 放行所有审批，`elicit` 缺少客户端能力时失败。程序参数见 `dsh-tool-registry-ptc/src/ptc.ts:898-905`。复用 `DshBackend.build_env` 和 `run_delegation` 做受监督帮助探测。共享执行器将 stdin 设为 DEVNULL 且在 meta 附原始输出，交互阶段改用独立双向管道和同一结果类型。
- `dsh-cua/src/permission-store.ts:13-39,115-126`、`dsh-storage-json/src/format.ts:32-37`。`storages/cua_permissions_<sha256(realpath(profile))>.json` 的 `global.applications` 按授权 ID 索引。检查 `always.id` 和 `revoked`，发程序前再读。`dsh-cua/src/application-access.ts:251-266,289-336` 和 `src/index.ts:457-471` 在选择和启动时由 DSH 做最终授权。`dsh-cua-macos/native/Sources/CuaNative/ApplicationAuthorization.swift:54-67` 对 `macos:bundle-id:<ID>` 取 SHA-256。随包 `native/tests/swift/ApplicationDiscoveryTests.swift:269-282` 用安装路径回选应用，仅阅读，未运行原生测试。
- 空配置实测 `cli_available=True, profile_supported=True, cua_loaded=None, target_authorized=False, code=grant`。官方 `initialize` 返回 `2025-11-25` 和 `dsh_cua 0.3.0-rc.2`，三工具清单和参考通过 `_connect` 校验，常量程序返回 `OFFLINE_ONLY`，退出 0。官方运行器拒绝顶层 return，固定程序使用异步函数包裹。跨调用对象保存已用合成对象实测。没有真实授权或桌面操作。

```sh
uv sync --directory packages/runtime --group test --extra docs --locked
uv run --directory packages/runtime --locked --group test --extra docs pytest -q tests/unit/test_desktop_cua.py tests/unit/test_cua_native.py tests/unit/test_dsh_cua.py tests/unit/test_external_agent_tools.py tests/unit/test_external_agents_adapters.py tests/unit/test_external_agents_usage_contracts.py
```
