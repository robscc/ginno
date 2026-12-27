# Ginno MCP Apps 工作台 · 技术设计

2026-12-27 · RFC 草案 · 代码基线 `dd201139` · [产品与验收编号](mcp-apps-workbench-product.md) · [旧预览设计](../mcp-apps-design.md)

## 1. 决策和约束

采用 MCP Apps 2026-01-26 作为目标互操作基线 [1]。只扩展独立启动声明和宿主导航。借鉴 Pi Roam 的公共契约、可选能力和故障降级 [2]。不执行服务提供的宿主 React 模块，不给 App 注入 Tauri、文件系统或任意 HTTP 客户端。业务后端仍由现有 MCP 传输承载。首版没有 Ginno 专属前端 SDK 依赖。

| 方案 | 对现有服务影响 | 可主动打开 | 决策 |
|---|---|---|---|
| 枚举所有 UI 工具并调用 | 可能误触写入，必填参数不确定 | 不可靠 | 排除 |
| 仅有独立 manifest 和原生插件运行时 | 维护两套分发和信任体系 | 可以 | 暂缓 |
| 工具 `_meta` 显式选择加入，宿主保存固定项 | 已有卡片可保留，增加一条声明 | 可以 | 采用 |

### 基线核对

路径相对仓库根。下文所有新接口、阈值、数据表与流程都是提案。

| 文件 | 当前行为 | 改造 |
|---|---|---|
| `packages/runtime/src/ginno_runtime/mcp/registry.py` | 全局 `_discover_tools` 只取一页，`_active_tools` 与 `_wrap_tool` 供模型使用 | 分页、保留原始目录，分开建立模型和应用索引 |
| `mcp/session.py`（同一 runtime 包，下同） | 会话 MCP 有独立发现路径 | 只同步模型可见性过滤，不向全局应用目录注册 |
| `mcp/tool_schema.py`、`mcp/apps_surface.py` | 读工具 `ui`，读取资源时拼文本或解码 blob | 保留 Resource 内容元数据，精确校验单个响应 |
| `api/mcp_apps.py` | 全局 registry，客户端提交 server/tool，ask 和 deny 返回 403，特权模式跳过策略 | 所有可交互入口迁移到绑定实例的服务端授权路径 |
| `mcp/app_results.py`、`docs/mcp-apps-design.md` | 聊天结果快照上限 64 KiB，支持 `io.ginno/previewInstanceId` | 保留历史结构，独立页不生产聊天事件 |
| `apps/web/src/lib/mcpAppBridge.ts` | 初始化回显版本，声明 serverTools，队列串行、默认 10 秒，响应外还推送结果 | 协商版本、握手门控、区分调用响应和外部通知 |
| `components/chat/mcpApps/McpAppFrame.tsx`（相对 Web src） | 单层 `srcDoc` iframe | 新建共享跨源代理容器，原组件变为适配器 |
| `McpAppPreviewContext.tsx`、`components/right/McpAppPreviewPanel.tsx` | 绑定本地会话，按服务、URI、实例匹配 | 保留会话边界，独立页用独立的状态容器 |
| `components/shell/AppShell.tsx`、`components/settings/McpSettings.tsx` | 工作区布局、服务配置入口 | 在 shell 挂载目录和工作页，设置仅加反向入口 |

## 2. 组件与信任边界

```mermaid
flowchart LR
  H[宿主导航和确认框] --> B[App Bridge]
  B <-->|限定来源的 postMessage| P[独立源沙箱代理]
  P <-->|转发协议| V[不受信任的 View]
  B -->|宿主专用 HTTP| I[实例和授权管理]
  I --> C[工具目录与连接代次]
  I --> A[操作记录]
  C --> M[已配置 MCP 服务]
```

仅宿主可创建实例及确认操作。View、工具描述、服务返回的 HTML、服务声称的只读性质全部视为外部输入。浏览器隔离不能约束用户已安装的本机 stdio 进程。恶意或失陷的服务可能曲解任何工具的语义，权限界面应提示此边界。威胁模型包含恶意页面和被替换服务，不承诺抵御已可任意操作本机的进程。

### 身份分三层

1. `sourceId` 是本机为服务配置分配的随机 ID，删除即废弃。`sourceRevision` 随命令、参数、工作目录、URL、账号或安全配置变化递增。OAuth 正常续期仅在能证明账号未变时保持。不能确认身份则失效。原始凭据不进入索引或日志。
2. `appKey = (sourceId, appId)` 标识入口。服务重连递增 `generation`。权限还绑定声明、工具 schema、UI HTML 内容摘要和最终安全配置摘要。相同服务名或 URI 不表示相同信任。声明或内容变化需重新确认。
3. 每次挂载生成短期随机 `viewId` 和仅父页持有的实例凭证。记录 surface、来源版本、连接代次、资源、可调用集合和过期时间。会话预览另绑 sessionId、对象标识、消息来源。独立页无 sessionId。`previewInstanceId` 只用于数据匹配，不能授权。不同 frame 不共享凭证。

## 3. 发现与启动契约

沿用仓库现有 `io.ginno/` 前缀。以下为 Launchboard 的查询工具，只有它声明应用入口。`move_task` 可以继续引用同一 `resourceUri`，不重复声明入口。

```json
{
  "name": "show_board",
  "description": "Read the release board",
  "inputSchema": {"type": "object", "properties": {}, "additionalProperties": false},
  "annotations": {"readOnlyHint": true},
  "_meta": {
    "ui": {"resourceUri": "ui://launchboard/board.html", "visibility": ["model", "app"]},
    "io.ginno/app": {
      "version": 1,
      "id": "release-board",
      "title": "发布看板",
      "launch": "entry-read",
      "tools": ["show_board", "move_task"]
    }
  }
}
```

- `id` 匹配 `^[a-z][a-z0-9.-]{0,63}$`。`title` 为 1–60 个字符的纯文本，剔除控制符、双向覆写字符。`tools` 是同一服务原始工具名的去重列表，最多 64 项。未知大版本或冲突入口停用独立启动并给诊断，不阻断普通工具。声明不授予任何权限。
- `entry-read` 只允许调用声明所在工具一次，固定参数 `{}`，需通过 JSON Schema、`readOnlyHint=true`、包含 `app` 可见性及本机授权。`readOnlyHint` 仅作候选条件。无本机可信读取判定时不得静默执行，用户可仅批准此次精确调用。明确写工具不得作为入口。刷新重新生成操作 ID。
- `self` 只启动 UI，由页面在握手后主动发出获准的 `tools/call`。不调用入口工具、不重放历史、不注入伪造结果。需要等待原始工具输入的旧 App 不应声明此模式。
- 无扩展字段的工具继续走聊天。旧页面调用集合限当前同一服务且符合可见性和本机策略的工具，未明确绑定的操作逐次确认。声明了扩展的页面额外取 `tools` 交集。畸形扩展不得回落到更宽松权限。
- 分页读取 `tools/list` 到无下一游标。循环游标、重名、超限或中途失败不发布半份目录，旧目录置灰并使授权失效。建议上限 100 页或 2,000 个工具。按连接、配置 reload、支持的 listChanged 通知及用户手动刷新触发。构建不可变快照后原子替换，丢弃旧代次的晚到结果。
- `_meta.ui.visibility` 缺省为 `model` 和 `app`。显式值不含 `model` 时排除模型绑定、延迟发现、Code Mode、会话 MCP 和对应调用入口。不含 `app` 时拒绝 App 调用，即便已有授权。无 UI 资源的辅助工具仍执行此规则。非法值从两个执行面排除并告警。工具启停和既有过滤优先于声明。

## 4. 生命周期和协议顺序

```mermaid
sequenceDiagram
  participant H as Ginno 宿主
  participant R as Runtime
  participant P as 跨源代理
  participant V as 应用视图
  H->>R: 以目录项建立实例
  R->>R: 校验来源，读取 UI，计算权限边界
  R-->>H: 实例凭证、资源、有效策略
  H->>P: 加载受控代理
  P-->>H: sandbox-proxy-ready
  H->>P: sandbox-resource-ready 携带 HTML
  P->>V: 建立受限内层视图
  V->>H: 经代理发送 ui/initialize
  H-->>V: 协商版本和实际能力
  V->>H: ui/notifications/initialized
  H->>R: entry-read 模式申请查询
  R-->>H: 宿主确认后返回实际结果
  H-->>V: tool-input 和 tool-result 通知
```

代理消息全名为 `ui/notifications/sandbox-proxy-ready` 和 `ui/notifications/sandbox-resource-ready`。初始化完成前只响应握手，不提前发输入、结果或允许回调。`hostCapabilities` 只声明已实现的方法，主题与容器尺寸来自宿主。页面布局不是 MCP 显示模式，首版内容区按 `inline` 协商。版本不支持时明确失败。用单独兼容适配器验证仓库示例的 `2025-11-21`，不盲目回显。示例升级后同时保留旧版回归夹具。

**消息分流**　宿主发起的查询和匹配的聊天结果通过通知投递。App 发起的调用只回复原 JSON-RPC id，独立页不再额外广播同一结果。老预览依赖额外推送时限旧适配器兼容，并对同一 callId 去重。仅真实结果进入消息快照。历史消息默认静态展示，用户主动打开才取当前代码，历史来源无法验证时只给文本。

**状态机**　`resolving → loading → initializing → ready → closed`。授权是操作子状态，不能把人工等待算进工具超时。错误进入 `failed`。代次失效进入 `stale`，冻结操作并要求重开。切换页面撤销凭证、移除监听器、清空队列、销毁 iframe。预览仍按本地会话、来源、URI、实例及挂载代次匹配。独立页拒收所有聊天广播。切换时保留聊天树和草稿，隐藏的动态页面卸载，返回时按快照重建。

## 5. 宿主 API 与操作一致性

在 `api/mcp_apps.py` 同一 router 下新增以下接口。仅可信宿主使用，View 仍只看标准 JSON-RPC。任何请求都不能用客户端传入的 `origin` 字段证明身份。

| 路由 | 请求与响应 | 限制 |
|---|---|---|
| `GET /api/mcp/apps` | 返回目录 revision、opaque appKey、名称、来源、状态、固定顺序 | 不取 HTML，不返回配置或凭据 |
| `PATCH /api/mcp/apps/{key}/preferences` | `revision, pinned, order, hidden, disabled` | 乐观并发，冲突 409 后重读 |
| `POST /api/mcp/app-views` | `key, catalogRevision, surface` 或宿主验证过的聊天引用 | 返回 viewId、实例凭证、HTML、策略和代理启动信息，禁止缓存 |
| `POST /api/mcp/app-views/{id}/calls` | `requestId, purpose, tool, arguments` | `purpose=launch` 由服务端确定工具和空参数。返回 operationId、状态、必要时确认摘要 |
| `POST /api/mcp/app-operations/{id}/decision` | 宿主一次性 challenge 及 `once/remember-read/reject` | 不接受新参数。拒绝、到期、重复决定均不得再次执行 |
| `GET /api/mcp/app-operations?key=…` | 分页返回本机该应用最近操作的时间、工具、状态与核对入口 | 仅宿主可读，不返回参数或回执正文 |
| `GET /api/mcp/app-operations/{id}` | 查询状态、可用回执和错误码 | 短期结果仅给仍有效的原实例，操作历史仅返回脱敏摘要 |
| `DELETE /api/mcp/app-views/{id}` | 关闭实例 | 幂等，撤销未执行请求 |
| `DELETE /api/mcp/apps/{key}/grants` | 撤销权限 | 递增授权代次，关闭该来源对应应用的活动视图 |

认证沿用现有 `OriginGuardMiddleware` 并叠加可信宿主来源检查、宿主会话证明和实例凭证。拒绝代理源、`null`、浏览器扩展和缺少宿主证明的请求。宿主证明走 Tauri 受限 IPC 或受信 Web 会话启动通道，禁止经公开 GET 领取。确认接口额外校验由宿主持有的 challenge。旧 `POST /api/mcp/call` 不得成为旁路，迁移后无有效绑定直接拒绝，旧 UI GET 同步收口。保留只读工具发现兼容层。新旧前后端能力握手不匹配时退回文本。

**宿主请求和页面请求分开处理**　launch 只能由导航或刷新控件触发，由宿主为本次打开生成一次性 launchId，服务端对同一实例和 launchId 去重。重连或组件重新渲染不得重新生成用户意图。页面请求强制标记为 callback，只接受标准 `name` 和 `arguments`，任何来自页面的 `purpose`、`key`、`server` 和审批字段均无效。`entry-read` 在初始化结果送达前不接收页面调用，`self` 不接受 launch。页面的同一 JSON-RPC id 在同一实例内映射到同一宿主请求，重复携带不同参数时拒绝。

### 调用裁决

```text
校验宿主、实例、过期时间、连接代次
→ 解析实例绑定服务和原始工具，拒绝跨服务
→ 校验启用、visibility、声明集合、参数 schema、参数大小
→ 检查本机禁止规则，始终优先拒绝
→ 可信只读且有匹配授权才可直接执行，其余逐次确认
→ 原子领取执行权，再核代次，使用已绑定连接调用
→ 写入结果状态，按实例和 requestId 投递
```

确认只批准本次 App 请求，不放宽其他权限。若上层策略要求每次询问，则不提供记住选项。模型特权开关不为 App 授权。参数先拒绝重复键、非有限数值、过深结构，按固定编码保存不可变副本及摘要。确认页从副本生成，执行使用同一副本。审批默认 120 秒失效。切换来源、取消和关闭与执行通过同一锁或事务协调，开始执行后只能标记可能仍在处理。

**去重**　宿主为每次用户意图生成 requestId，绑定 viewId，不直接信任页面 JSON-RPC id。相同请求返回原状态，同 ID 不同参数返回 409。操作状态为 `pending → executing → succeeded / failed / unknown`，或 `pending → rejected / expired`。事务条件更新只允许一方从 pending 进入 executing。超时、进程崩溃或断线后将未决执行记为 unknown，禁止自动重试写入。只能保证同一操作记录至多派发一次。不同 ID 的两次操作和服务端实际落库需要业务幂等键或查询核实。若无可核实的读取，提示到源系统检查。

**持久化**　建议使用本机应用数据目录独立 SQLite，文件仅当前用户可读写。`sources(source_id, config_ref, revision)`、`preferences(source_id, app_id, rank, hidden, disabled, revision)`、`grants(source_id, revision, app_id, contract_hash, ui_hash, tool, args_hash, expires_at)`、`operations(id, view_id, request_id, digest, state, timestamps, error_code)`。操作表唯一约束 `(view_id, request_id)`，元数据补来源、应用及工具名。精确读取授权默认只记空参数。实例、凭证、确认内容、完整回执仅驻内存。重启清理 pending，executing 转 unknown。建议操作摘要保留七天，过期清理，卸载清除授权。日志禁止写 HTML、参数、结果、令牌和上游原始异常。

## 6. 沙箱与资源策略

**上线前先做可行性验证**　`apps/desktop/tauri.conf.json` 当前有宿主 CSP。不能假定 WebKit 会允许嵌入新 origin，也不能把同一 `127.0.0.1:8787` 的 API 页面当隔离源。首选独立、无业务 API 的 loopback 代理源，运行时选端口、校验 Host 和每实例随机路径，仅返回固定代理与该实例受限文档。桌面壳只向主窗口提供精确代理地址，验证最小 `frame-src` 放行能否在签名包中实现。若动态端口无法精确授权，改试固定专用源且启动失败即关闭功能。禁止通配放行 localhost 或关闭宿主 CSP。

1. 服务端从 `resources/read` 取与请求 URI 一致的单个内容块，验证 `text/html;profile=mcp-app`、UTF-8 和严格 base64。保留 Resource 元数据中的 `_meta.ui.csp`、`permissions` 和 `domain`。读取结果优先，资源列表声明作为已核实的补充，冲突时取更严格策略或拒绝。工具上的旧 `csp` 字段不能扩大许可。建议解码后 HTML 上限 2 MiB，输送层也要限流。拒绝空、多义、错 URI 或不支持内容，返回普通文本。
2. 外层跨源可信代理使用 `sandbox="allow-scripts allow-same-origin"`，仅加载打包校验的代理脚本。内层不可信 View 使用 `sandbox="allow-scripts"`，不得获得同源、表单、下载、弹窗或顶层导航权限。代理按协议接收 HTML，内层通过独立受限响应或继承严格 CSP 的 `srcdoc` 加载。前者需证明资源与实例绑定，后者需实测策略继承。无论采用哪条路径，必须有浏览器实际执行的响应头约束，不能仅给未处理的 HTML 拼 meta 标签。
3. 首版仅允许自包含 HTML。有效策略取规范允许、本机允许和资源声明的交集。限制网络、子帧、对象、表单、基址和 worker，样式脚本允许内联，图片媒体允许 data。显式要求外部域、专属域或设备权限的应用给出不兼容提示。后续放开域名需额外评审重定向、内网目标和地址解析。无需网络的监测、日志也不得转发远程。
4. 宿主检查当前代理 `event.source`、精确 origin 和实例代次，发往代理用明确 `targetOrigin`。代理只接收绑定父窗口和当前内层 Window，内层 opaque origin 不能只靠字符串 `null` 识别。代理消费 `ui/notifications/sandbox-*`，其他消息按协议转发，宿主按协商白名单分派，未实现请求返回 JSON-RPC 方法错误。禁止将宿主凭证、确认 challenge 和本机配置下发 View。
5. 限制内层自导航、替换文档、嵌套窗口、外链、剪贴板和本机 IPC。CSP 的 `connect-src` 单独不能限制所有导航。必须实测导航请求的外泄风险并在平台层阻断，无法阻断时该平台不得开启不可信应用。禁止把 Tauri capability 授给代理源。验证跨源 iframe 无法读取本机 API，即使从 iframe 直接发请求也必须由服务端拒绝。

建议自包含 View 的实际 CSP 如下。外层还需单独允许受控内层加载，严禁应用继承宿主的宽松脚本或本地 API 权限。

```text
default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline';
img-src data:; media-src data:; connect-src 'none'; frame-src 'none';
base-uri 'none'; object-src 'none'; form-action 'none'; worker-src 'none'
```

**预算建议**　并发每实例一条，队列最多八条，保留 300 ms 间隔，确认期间合并相同待审请求。单条回调参数 64 KiB、页面结果 1 MiB、聊天快照沿用 64 KiB。资源和握手各 10 秒。工具执行采用所属服务的 `call_timeout`，前端通过 operationId 查看状态，避免旧 10 秒计时提前判定业务失败。超过结果上限且服务已响应时区分「已执行，结果无法展示」与「结果未知」。不在应用关闭后把响应投递给新页面。

## 7. 故障、兼容与验证

| 现象 | 处理 | 可观察信号 |
|---|---|---|
| 分页缺失、入口冲突 | 隔离有问题的服务或入口，不注册半份结果 | `catalog_invalid` |
| 实例被替换、版本变化 | 409，立即冻结旧视图，提示重开 | `stale_view` |
| 策略禁止、用户拒绝 | 403 或业务拒绝结果，恢复页面，不提示放开全局策略 | `policy_denied` / `user_declined` |
| 资源不兼容、握手失败 | 退回文本，保留原聊天工具结果 | `resource_invalid` / `init_timeout` |
| 服务明确返回 `isError` | 显示工具业务错误，保留标准响应结构 | `tool_error` |
| 指令已发出但无回执 | 记录 unknown，只提供读取核对 | `outcome_unknown` |

按 catalog、resource、proxy、initialize、approval、tool 分段计时。用随机 traceId 串联宿主和 runtime。调试信息仅包含阶段、状态码、版本和耗时。原始异常可能含 URL 参数或密钥，不能直接显示。所有指标默认本机可查。

### 测试矩阵

| 层次与现有入口 | 追加覆盖 | 对应产品验收 |
|---|---|---|
| `packages/runtime/tests/unit/test_mcp_apps.py` | 分页、重复 id、未知版本、资源元数据、UTF-8、过大内容、缺省及非法 visibility | P01、P07、P08 |
| `packages/runtime/tests/api/test_mcp_apps_api.py` | 旧调用拒绝、伪造来源、代次失效、特权模式、参数换绑、并发确认、撤销与派发竞态、崩溃恢复 | P04、P06、P08 |
| `apps/web/src/lib/mcpAppBridge.test.ts`、`lib/api/mcpApps.test.ts` | 握手顺序、版本、重复消息、旧 frame 晚到、调用回执去重、拒绝恢复、无伪造初始化 | P03、P04、P10 |
| `packages/runtime/tests/e2e/test_packaged_ui_mcp_app_preview.py` | 保留预览联动、历史恢复，新增无会话打开、同 URI 双对象、切换后隔离 | P02、P03、P05 |
| 新增工作页与安全用例 | 自初始化夹具、空状态、键盘、字体缩放、策略阻断、代理加载和实际网络请求计数 | P01、P08、P09、P10 |
| 签名桌面包人工验证 | WebKit 中 CSP 继承、代理 origin、Tauri IPC、导航、焦点、离线重连和窗口关闭 | P05、P06、P08、P09 |

**Launchboard 样例改造**　仅给 `integrations/mcp/launchboard/server.py` 的 `show_board` 加独立启动元数据，两个工具当前共用 `UI` 字典，应创建新字典避免误标 `move_task`。`board.html` 同时支持初始化结果、标准回调响应和取消复原，保留 `release-demo` 标识。测试用工具计数器记录原始调用名和次数，保持 `LB-28`、`LB-31` 作为可观察对象。另用独立 `self` 夹具证明只依赖公开声明。历史和状态分开轮询，不用固定 sleep。

**工程门禁**　REST 变化更新 OpenAPI 快照，保持 `tool.end` 帧不变，核对事件契约。后端运行相关 pytest 和 Ruff，前端执行类型检查和 Vitest。打包浏览器回归先构建测试 runtime，遵循仓库运行中换包保护。测试夹具放根 conftest。Chromium 通过不能替代实际桌面 WebKit 验证。

## 8. 交付拆分与退出条件

| 批次 | 独立交付 | 合并条件 |
|---|---|---|
| T0 | 两种平台的沙箱最小样例、宿主身份通道、旧协议夹具 | 无法隔离的平台默认文本，记录平台支持清单 |
| T1 | 原始工具快照、双向 visibility、资源解析和目录 | P01、P07，现有模型工具可用，目录默认关闭 |
| T2 | 实例授权、审批和操作记录，共用代理组件替换旧渲染路径 | P04、P05、P06、P08，旧调用无旁路 |
| T3 | 导航、固定偏好、独立工作页、两个样例 | P02、P03、P09、P10，全套回归和性能记录 |
| T4 | 小范围开启并观察 | 无重复写、无越权、无跨会话泄漏，逐平台放量 |

建议两个独立开关。`apps.workspace` 关闭时撤销独立页、隐藏目录，保留已通过安全验证的预览。`apps.interactive` 关闭时注销全部实例、撤销待审、停用旧回调，卡片只保留文本。二者关闭都不回滚工具可见性，不删除服务配置、历史或固定偏好。旧版本若缺安全边界，不得通过回退 UI 重新启用旧回调。数据迁移只增表，记录 schema 版本。停用期间已派发的业务写入只能核对，应用回滚不会撤销它们。

## 9. 后续如何验证 Pi Roam 式扩展

下面两项仅验证架构演进方向，不加入首版能力声明。宿主未声明对应能力时，普通 MCP Apps 功能应独立运行。

| 试点 | 新增的最小能力 | 禁止默认开放 | 通过标准 |
|---|---|---|---|
| Multica 交给 Agent | 用户点选一个任务后，宿主展示来源、项目和将传入的内容，确认后返回一次性关联号 | 任意工作目录、工具集、自选凭据、自动执行 | 取消不建会话，重复确认只建一个，原服务停用后不能继续提交 |
| Inbox 收件箱 | 用户主动授权当前项目的会话摘要和状态变化订阅，点击后由宿主导航 | 所有项目、会话全文、任意消息发送 | 切换项目取消订阅，事件断档用版本化快照重拉，撤销后立即清屏 |

若两个试点都需要相同的对象查询、操作和变更通知，再考虑统一 Resource Provider。后端优先复用已有会话、任务 API 的业务逻辑，禁止把整个内部工具列表透传给页面。

## 10. 待实证的评审项

- Tauri 在生产签名配置下能否安全加载专用跨源代理，WebKit 能否阻断 View 自导航。T0 用受控的本地请求计数与正反例验证，未通过不开放对应平台。
- 现有身份和设置存储能否稳定辨别同名换源与账号切换。若无法可靠辨别，首版读取授权仅本次有效，固定项仍可保存为待重新绑定状态。
- 跨服务、宿主数据、Agent 创建会话均未纳入首版。后续建议以用户主动选择的对象摘要和项目范围做一次性授权，独立评审，禁止直接开放全部内部工具。

## 参考

- [1] [MCP Apps 2026-01-26 规范](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/2026-01-26/apps.mdx)，核对资源、可见性、握手、沙箱代理和 CSP。
- [2] [Pi Roam 插件与 Kind 设计](https://github.com/earendil-works/pi/blob/295ba95efc37a1096fe9aea1f6ee518447968008/apps/roam/docs/plugins.md)，参考公共契约和可选插件故障隔离。
- [现有 Launchboard 试用路径](../../integrations/mcp/launchboard/README.md)，仅描述当前已实现的聊天和预览。
