# SOPFlow 的 Ginno 应用（MCP Apps）设计

- 状态：**设计稿 v0.1（2026-12-27）**——按用户要求「先给设计，不着急实现」，本文只定方案，
  不包含代码改动。
- 关联：
  - Ginno：`docs/mcp-apps-design.md`（会话标签页 MCP App 现状）、
    `docs/design/mcp-apps-workbench-product.md` / `-technical.md`（应用中心 RFC，未实现）、
    `integrations/mcp/launchboard/`（参考样例）
  - SOPFlow：`~/workspace/sopflow-handbook`（`server/src/mcp/`、`server/contracts/openapi.json`、
    `sopflow/web/`）
  - 相关：`docs/sopflow-headless.md`（SOPFlow 调 Ginno 执行任务的反方向集成）

## 1. 目标与非目标

**目标**：把 SOPFlow 做成 Ginno 里的**可交互应用**——用户在 Ginno 会话标签页里直接打开
「SOPFlow 工作台」，不看聊天气泡也能完成：

1. 查看 **我的待审**、**运行中实例**、模板概览；
2. 打开实例详情：当前待办节点、运行时说明书（manual / nextActions / outputContract）、
   事件流；
3. 在宿主确认下推进节点：认领 / 提交 / 校验 / 审批 / 驳回（复用 SOPFlow 现有 MCP 工具
   与权限、审计链路）。

所有数据仍来自 SOPFlow MCP 工具，所有写操作仍经过 SOPFlow 角色能力校验与审计日志。

**非目标（v1 明确不做）**：
- 不实现 Ginno「应用中心 / 独立工作页」RFC（那是 Ginno 宿主侧另一条线；本应用先把声明
  字段按 RFC 写好，将来该 RFC 落地后自动出现在应用中心）。
- 不在 iframe 里直连 SOPFlow HTTP/WebSocket、不嵌外部 URL/字体/CDN。
- 不复刻 SOPFlow 浏览器工作台全部功能（模板编辑/发布/导入、材料上传、管理操作、人员/
  派发配置等留 P2/P3 或永不做）。
- 不在 Ginno 宿主里按服务名 `sopflow` 写任何分支逻辑。

## 2. 现状核对（设计前提）

### 2.1 Ginno 现有 MCP Apps 能力（已实现，可直接用）

| 能力 | 代码位置 | 对 SOPFlow 应用的意义 |
|---|---|---|
| 透传工具 `_meta.ui`（resourceUri/csp/permissions/visibility） | `mcp/registry.py::_wrap_tool`、`mcp/tool_schema.py::_visible_to` | SOPFlow 工具带 `ui://` 声明即可渲染卡片/标签页 |
| `ui://` 资源读取（text 或 base64 blob） | `mcp/apps_surface.py::read_resource`、`GET /api/mcp/ui` | SOPFlow 的 `resources/read` 返回内嵌 HTML |
| 应用回调 `POST /api/mcp/call` | `api/mcp_apps.py` | iframe 的 `tools/call` 转成 MCP 调用 |
| 沙箱 iframe `sandbox="allow-scripts"`（无 same-origin） | `McpAppFrame.tsx` | 页面不能碰宿主 DOM/localStorage/凭证 |
| postMessage 桥：`ui/initialize` / `ui/notifications/initialized` / `tools/call` / `logging/*`，宿主回推 `ui/notifications/tool-result` | `lib/mcpAppBridge.ts` | 页面只用标准 JSON-RPC 方言，启动时协商版本 |
| 只读入口声明 `_meta["io.ginno/app"]`（`version:1`、`launch:"entry-read"`、`readOnlyHint=true`、无必填参数、`visibility` 含 `app`、标题 ≤60 字符） | `mcp/apps_surface.py::_app_entry` | 标签栏 `＋` 可直接打开应用，不先发聊天消息 |
| 结构化结果保留 `structuredContent`（≤64 KiB，超出整条丢弃） | `mcp/app_results.py::app_result` | 应用数据走结构化字段，文本给模型 |
| 多实例匹配 `io.ginno/previewInstanceId` | `mcp/app_results.py` | 一个工作台实例固定 `sopflow-workbench` |
| 子视图 `io.ginno/open-view` + 偏好恢复 `io.ginno/view-state` / `io.ginno/restore-view-state` | `McpAppFrame.tsx`、`mcpAppBridge.ts` | 实例详情/模板详情作为同资源子视图打开 |
| 应用调用确认框（取消 / 允许这一次 / 永远允许；localStorage 绑定来源+页面摘要） | `McpAppFrame.tsx`、`mcpApps/appGrants.ts` | 写操作逐次确认；页面改版后授权失效重问 |
| 页面引用 `<ginno_mcp_page>` 标签 | `mcpApps/pageReference.ts` | 底部「分析当前页」可把「SOPFlow › 实例名」带给模型 |

**不存在（不要依赖）**：应用中心目录、独立工作页、服务端授权实例/操作记录（RFC 的
`/api/mcp/apps`、`/api/mcp/app-views` 等均未实现）；`POST /api/mcp/call` 对策略 `ask`
仍直接 403（非 bypass 模式必须在 `permissions.allow` 放行；客户端确认框不替代后端策略）。

### 2.2 SOPFlow MCP 现状与缺口

`server/src/mcp/mod.rs` 是一个极简 stdio JSON-RPC 服务：`initialize` 只声明
`capabilities: {tools: {}}`，`protocolVersion` 固定回 `2024-11-05`；只实现
`tools/list`、`tools/call`；`tools.json` 13 个工具；`tool_result` 只返回
`content:[{type:"text",text}]`；没有 `resources/*`、没有 `_meta`、没有
`structuredContent`。

| # | 缺口 | 影响 | 设计处置 |
|---|---|---|---|
| G1 | 无 `resources` 能力与 `resources/list` / `read` | Ginno 取不到 `ui://` HTML | §6.1 增加内嵌资源 |
| G2 | 工具无 `_meta.ui` / `io.ginno/app` | 不渲染卡片、不能从 `＋` 打开 | §6.1 / §6.4 |
| G3 | `tools/call` 无 `structuredContent` | 页面只能解析文本 JSON，且 Ginno 的 `app_result` 不产出更新 | §6.1 双通道结果 |
| G4 | MCP 工具缺列表类读工具（HTTP 面有 `/api/v1/instances`、`/me/reviews`、`/instances/{id}`） | 看板只能一次看一个 `get_manual` | §6.2 新增 `list_instances` / `my_reviews` / `get_instance` |
| G5 | 无 UI HTML | —— | §8 单文件内嵌页面 |
| G6 | 错误只回文本 `{"error": ...}` | 页面无法按错误码分流（如 `STALE_REJECTED`） | §6.5 结构化错误 |
| G7 | `initialize` 不回显客户端版本 | 新版客户端可能协商不一致 | §6.1 回显支持版本 |

权限现状（服务端权威）：`SOPFLOW_API_KEY` → `Principal(roles)` →
`permissions::capabilities(role)`（`VIEW`/`CLAIM`/`SUBMIT`/`APPROVE`/`REJECT`/`CHECK`/
`ADMIN`/`TEMPLATE_MANAGE`…）；`get_manual` 已按当前 principal 投影
`current[].nextActions`、`epoch`、`attemptNo`、`responseSchema`、`formHint`，
直接可驱动页面按钮与审批表单。

## 3. 架构与选型

### 3.1 三个落点方案

| 方案 | 说明 | 结论 |
|---|---|---|
| **A. SOPFlow 原生 MCP App（推荐）** | 给现有 Rust `sopflow-server mcp` 加 `resources` + `ui://` 资源 + 工具 `_meta`；Ginno 直接连 `sopflow-server mcp` | **采用**。单一身份/权限/审计来源，无中间层，不改 Ginno 宿主 |
| B. Ginno 仓库新建 `integrations/mcp/sopflow/` Python MCP App | 用第二个 MCP 进程调 SOPFlow HTTP API | 不采用：需要多一份 SOPFlow token 配置、重复实现分页与权限映射、工具名与原生 MCP 冲突；且不是真「SOPFlow 应用」 |
| C. iframe 直接加载 SOPFlow Web 工作台 | 页面直连 `http://127.0.0.1:8800/ui/` | 不采用：沙箱禁止外部源/凭证注入，身份两套，破坏「应用只调所属服务获准工具」边界 |

### 3.2 运行时拓扑

```
Ginno Web（会话标签页 iframe，sandbox=allow-scripts）
   │ postMessage JSON-RPC（ui/initialize、tools/call、ui/notifications/*）
   ▼
Ginno Runtime（/api/mcp/ui 取 HTML；/api/mcp/call 回调；permission policy + 确认框）
   │ MCP stdio（同一条长连接）
   ▼
sopflow-server mcp（SOPFLOW_API_KEY → Principal；SQLite 同一份 SOPFLOW_DB）
   ▲
   └── include_str!("workbench.html")：ui://sopflow/workbench.html（HTML 内联 JS/CSS）
```

### 3.3 为什么是「原生但不新造协议」

- SOPFlow 已经有 MCP 工具、角色、事件审计；MCP Apps 只是给这些工具加一个**展示层声明**。
- 页面 = 纯静态 HTML（无网络请求），所有读写都经 `tools/call` 回到同一个
  `sopflow-server mcp` 进程——它和聊天里模型调用的是同一套工具、同一把
  `SOPFLOW_API_KEY`、同一个事务与审计。
- 不做 Ginno 专属 SDK：页面只用标准 MCP Apps postMessage 方言，Ginno 侧零分支。

## 4. 身份、权限与安全边界

**三层权限（缺一不可）**

1. **Ginno 宿主确认**（`McpAppFrame` 确认框，逐次参数展示）：应用每个 `tools/call`
   默认弹「取消 / 允许这一次 / 永远允许」；「永远允许」存 localStorage，绑定
   `server + resourceUri + appVersion`，页面 HTML 或来源变化后自动失效重问。
   只确认一次「这一次调用」，不做业务语义保证。
2. **Ginno 后端 permission policy**（`POST /api/mcp/call`）：非 bypass 模式下按
   `permissions.deny → ask → allow` 判定，`ask`/`deny` 都返回 403。只读工具建议加入
   `allow`；写工具可留 `ask`（但当前实现 ask=403，故 P1 要么用户显式 allow，要么
   保持 `bypass_permissions` 默认 ON）。
3. **SOPFlow 角色能力**：每个工具内 `authenticate(conn, config, SOPFLOW_API_KEY)` 得到
   `Principal`，`VIEW` 才能读、`APPROVE`/`REJECT`/`SUBMIT`/`CLAIM` 才能写；失败返回
   `PERM_DENIED` / `UNAUTHORIZED`。这是业务真相，前两层都不能绕过它。

**应用可见工具集（白名单）**

- 只读：`show_workbench`、`list_instances`、`my_reviews`、`get_instance`、`get_manual`、
  `list_events`、`list_templates`、`get_template` ——`_meta.ui.visibility` 含 `app`。
- 写操作：`submit_event`、`check_result`、`approve_node`、`reject_node`（+ 可选
  `create_instance`）——含 `app`，且由页面按 `nextActions` 呈现（服务端已经按角色裁剪过
  可用动作，页面不自行推测权限）。
- 管理类：`import_sop_markdown`、`propose_approval_rule`、`approve_approval_rule`、
  `rebuild` —— `_meta.ui.visibility: ["model"]`（无 resourceUri；Ginno `call_tool` 对 app
  直接 `PermissionError`，SOPFlow 角色/`ADMIN` 再校验一次），页面也不提供入口。

**其他安全约定**

- 页面 HTML 不包含 `SOPFLOW_API_KEY`、数据库路径、本机绝对路径；HTML 由 SOPFlow 二进制
  内嵌，`ui://sopflow/workbench.html` 的摘要会进入 Ginno 的授权绑定，改版即失效重确认。
- 页面不发任何 `fetch`/`XHR`/`WebSocket`/external `<script>`；只用 `postMessage`。
- 页面不执行 `eval`/动态脚本；不信任工具返回的 HTML 片段（一律 `textContent` 或
  白名单渲染，防 XSS——SOPFlow 的 manual/事件内容来自用户模板与运行数据）。
- 写操作失败/超时**不自动重试**：展示错误与「重新读取」；成功后以服务端返回为准刷新。
- 不把页面内容塞进模型上下文：`show_workbench` 的文本 content 只是精简摘要；页面引用
  只带 `view`/`title`（现有 `<ginno_mcp_page>` 规则）。

## 5. 信息架构与界面

**应用标识**

- `resourceUri`: `ui://sopflow/workbench.html`
- `id`: `sopflow-workbench`，`title`: `SOPFlow 工作台`
- `launch`: `entry-read`，入口工具：`show_workbench`（空参数只读）
- `previewInstanceId`: `sopflow`（单实例；所有返回都带 `_meta["io.ginno/previewInstanceId"]="sopflow"`）

**视图（同一 HTML 资源，按 `io.ginno/viewId` 切换）**

| 视图 | viewId | 打开方式 | 内容 |
|---|---|---|---|
| 工作台首页 | 无（默认） | 标签 `＋` 选「SOPFlow 工作台」/ 聊天触发 `show_workbench` | 顶栏身份与角色；KPI（我的待审 / 运行中 / 今日完成 / 模板数）；「我的待审」列表；「进行中实例」列表；刷新 |
| 实例详情 | `instance:<instanceId>` | 点列表项 → 发 `io.ginno/open-view` | 头部状态/模板/发起人；当前待办卡（manual、hint、nextActions 按钮、epoch/attemptNo 提示）；审批驳回表单（responseSchema/formHint）；事件流 |
| 模板详情 | `template:<templateId>` | 点模板项 → `open-view` | 模板版本、节点清单、参数、实例数（只读） |
| 返回首页 | —— | 发 `io.ginno/open-view`，`params: null` | 回到默认视图（子视图关闭） |

**工作台首页线框**

```
┌────────────────────────────────────────────────────────────────┐
│ SOPFlow 工作台          身份 dev@…（dev）      [刷新]           │
│ 数据时间 14:32 · 来自 MCP 服务 sopflow                          │
├────────────────────────────────────────────────────────────────┤
│  我的待审 3     运行中 4     今日完成 2     模板 6               │
├─────────────────────────────┬──────────────────────────────────┤
│ 我的待审                     │ 进行中实例                        │
│ ┌─────────────────────────┐ │ ┌──────────────────────────────┐ │
│ │ 发布评审 · 发布前检查     │ │ │ 2026 Q4 上线 · 运行中          │ │
│ │ 节点 评审 / 等待业务审批  │ │ │ 当前 灰度检查 · 更新于 10m 前 │ │
│ │ 截止 18:00 · [去处理]     │ │ │ 进度 3/7                      │ │
│ └─────────────────────────┘ │ └──────────────────────────────┘ │
│ 共 3 项 · 下一页              │ 共 12 项 · [查看全部]            │
└─────────────────────────────┴──────────────────────────────────┘
```

**实例详情线框**

```
┌────────────────────────────────────────────────────────────────┐
│ ‹ 返回      2026 Q4 上线 · 发布评审        [刷新]              │
│ 模板 发布评审@v3 · 发起人 林 · 运行中 · 更新于 2 分钟前           │
├────────────────────────────────────────────────────────────────┤
│ 当前待办 · 节点 评审（PENDING_CONFIRM）                         │
│ 说明书：核实灰度范围与回滚方案…                                 │
│ 下一步（服务端按你的角色给出）： [批准] [驳回] [进度备注]         │
│ 读取版本 epoch=12 · attemptNo=2（提交时原样带回）                 │
├────────────────────────────────────────────────────────────────┤
│ 审批表单（responseSchema）：                                    │
│  结论*  (● 通过 ○ 有条件通过)   备注 [______________]            │
│                                                    [提交审批]   │
├────────────────────────────────────────────────────────────────┤
│ 事件流（最近 20 条）                                            │
│ 14:20 CLAIM  review_node by 林                                  │
│ 14:10 SUBMIT review_node attempt=1                              │
└────────────────────────────────────────────────────────────────┘
```

**界面规则**

- 所有时间显示为本地时间并标明「数据时间」（宿主收到成功结果的时刻），不推断业务更新
  时间之外的东西；数字/徽标只用服务端值，不本地累计。
- 写操作流：点击 → 前端校验（仅必填与否）→ 宿主确认框 → 调用 → 等待期间按钮禁用且
  **不改本地状态** → 成功用返回快照刷新，失败展示错误 + 「重新读取」。
- `STALE_REJECTED`（expectedEpoch 不符）：提示「节点已被他人更新，已按最新版本刷新」并
  自动重新 `get_manual`（只读重试安全；写不重放）。
- 错误条区分：服务端业务错误（SOPFlow 码）/ 宿主拒绝（403，提示权限策略）/ 超时（504
  `mcp_tool_timeout`）/ 断连（503）；写操作超时给「结果未知，请刷新确认」。
- 空态：无待审「当前没有需要你处理的节点」；无实例「还没有实例，可在对话中让 Agent 创建」；
  无模板「还没有模板」。
- 主题：初始化取 `hostContext.theme`，监听 `ui/notifications/host-context-changed` 切换
  `light/dark`；字号/间距沿用 Ginno 视觉规范，避免页面内固定宽度（窄标签 360px 仍可读，
  表格转卡片）。
- 可访问性：所有按钮为 `<button>`，图标带可读文本，表单 label 关联，键盘可达，尊重
  `prefers-reduced-motion`。
- 子视图状态：用 `io.ginno/view-state` 保存筛选/列表模式/滚动位置（≤2048 字符）；
  重新挂载时接收 `io.ginno/restore-view-state`。不保存审批表单内容/敏感数据。
- 页面不自动轮询（避免后台请求）；只支持手动刷新与操作后刷新。后续如需实时，另立项
  （SOPFlow WebSocket 不在 P1 边界内）。

## 6. SOPFlow MCP 契约扩展

### 6.1 协议层（`server/src/mcp/mod.rs`）

**initialize**：`capabilities` 增加 resources；`protocolVersion` 回显客户端请求值（支持
`2024-11-05`、`2025-06-18`，未知则回 `2025-06-18`），`serverInfo` 不变。

```json
{
  "protocolVersion": "2025-06-18",
  "capabilities": {
    "tools": {"listChanged": false},
    "resources": {"subscribe": false, "listChanged": false}
  },
  "serverInfo": {"name": "sopflow", "version": "<CARGO_PKG_VERSION>"}
}
```

**resources/list** → 单个资源：

```json
{
  "resources": [{
    "uri": "ui://sopflow/workbench.html",
    "name": "sopflow-workbench",
    "title": "SOPFlow 工作台",
    "description": "SOPFlow MCP App 界面",
    "mimeType": "text/html;profile=mcp-app"
  }]
}
```

**resources/read**：`params.uri == "ui://sopflow/workbench.html"` 时返回
`{contents:[{uri, mimeType:"text/html;profile=mcp-app", text: <include_str!("workbench.html")>}]}`；
未知 URI → JSON-RPC error `-32602`。

**tools/list**：`tools.json` 条目原样返回，新增 `_meta` / `annotations` / `description`
（MCP Tool 字段，Ginno 已读取）。

**tools/call 结果双通道**（`tool_result` 改造）：

```json
{
  "content": [{"type": "text", "text": "一行给模型看的摘要 / 错误信息"}],
  "structuredContent": { "...给 UI 的完整结构..." },
  "_meta": {"io.ginno/previewInstanceId": "sopflow"},
  "isError": false
}
```

- 现有 13 个工具保持 `content` 文本语义（模型调用行为不变），并**追加** `structuredContent`
  （与既有 JSON 结果同构；`get_manual` / `list_events` / `list_templates` / `get_template`
  直接复用现有返回值）。成功结果的 `structuredContent` 序列化必须 ≤ 48 KiB（见 §6.3）。
- 仅当工具声明了 `_meta.ui` 时 Ginno 才会保留 `structuredContent` 给页面
  （`mcp/app_results.py`），所以 §6.4 表里标 `ui` 的工具都要带。

**`_meta` 约定**

```json
{
  "ui": {
    "resourceUri": "ui://sopflow/workbench.html",
    "visibility": ["model", "app"]
  },
  "io.ginno/app": {
    "version": 1,
    "id": "sopflow-workbench",
    "title": "SOPFlow 工作台",
    "launch": "entry-read",
    "tools": ["show_workbench", "list_instances", "my_reviews", "get_instance",
              "get_manual", "list_events", "list_templates", "get_template",
              "submit_event", "check_result", "approve_node", "reject_node"]
  }
}
```

（`io.ginno/app` 只写在 `show_workbench` 上；`tools` 列表供未来工作台 RFC 使用，当前
Ginno `_app_entry` 只校验 version/launch/title/readOnlyHint/required/visibility。）

### 6.2 新增 MCP 读工具（复用 HTTP 面已有实现）

| 工具 | 参数（camelCase） | 返回 `structuredContent` | 复用的现有函数 |
|---|---|---|---|
| `show_workbench` | 无（`{}`，`additionalProperties:false`） | 工作台快照（§6.3） | `list_templates` + `instance_directory` + `my_reviews` 组合 |
| `list_instances` | `filter?: "all"\|"started"\|"pending"\|"today"\|"mine"`（默认 `all`）、`status?`、`deptId?`、`initiator?`、`templateId?`、`nodeStatus?`、`search?`（≤200 字）、`page?`（≥1，默认 1）、`pageSize?`（1..100，默认 25）、`dayStart?`/`dayEnd?`（RFC3339） | `{counts, items, page, pageSize, total}`（`items` 含 `instanceId/name/templateId/templateName/status/updatedAt/pending/reviewKey`） | `runtime_store::instance_directory` + `instance_views::instance_created_view`（与 `instance_api.rs::list_instances` 同一逻辑） |
| `my_reviews` | `limit?`（1..200）、`cursor?`、`instanceId?`、`byDeadline?: bool` | `{items, total, nextCursor?}`（`items` 含 `instanceId/nodeKey/nodeName/templateId/attemptNo/epoch/...`） | `instance_views::my_reviews` |
| `get_instance` | `instanceId`（必填） | `instance_view`（与 `GET /api/v1/instances/{id}` 同构，含状态、当前节点、待审信息） | `instance_views::instance_view` |

- 四个工具都需要 `VIEW` 能力；走现有 `authenticate` + 读事务路径。`list_instances` 的
  `filter` 与 `DirectoryFilter` 枚举一致（`all/started/pending/today/mine`），`mine` 与
  HTTP 一样叠加 `my_reviews` 过滤。
- 参数校验错误返回 `VALIDATION_FAILED`（结构化错误，§6.5），保持与 HTTP 面一致的中文
  文案；不新增第二套错误语义。
- `show_workbench` 之外的新工具也可被模型直接调用（写进 tools.json 工具表后模型在聊天里
  就能「列出我的 SOPFlow 待审」）；若发现模型误用/太长，可在 P2 把 `visibility` 改为仅
  `app`（Ginno 支持 `_visible_to` 过滤，模型绑定自动排除）。

### 6.3 `show_workbench` 快照（≤48 KiB 纪律）

```jsonc
{
  "generatedAt": "2026-12-27T14:32:05+08:00",
  "me": {"principalId": "u_lin", "roles": ["dev"]},
  "counts": {"all": 42, "started": 12, "running": 4, "pending": 3, "completed": 30, "completedToday": 2},
  "reviews": {"total": 3, "items": [ /* my_reviews 前 8 条 */ ], "nextCursor": "…或省略"},
  "instances": {"total": 12, "items": [ /* 最近更新 8 条，同 list_instances.items */ ]},
  "templates": {"total": 6, "items": [ /* templateId/name/latestVersion/status/instanceCount 前 8 条 */ ]},
  "truncated": false
}
```

- 排序确定：待审按截止时间（`byDeadline=true`）→ 实例按 `updatedAt` 降序 → 模板按名称。
- 尺寸守卫：序列化后若 > 48 KiB，依次截短 `templates.items` → `instances.items` →
  `reviews.items`（每条保留最小字段），置 `truncated` 与各自 `hasMore`；仍超限则返回
  `truncated:true` 的空列表 + counts。Ginno 侧硬上限 64 KiB（超限会整条丢 `mcpApp`，
  入口就会刷新失败），48 KiB 留余量。
- `content` 文本（给模型）示例：
  `我的待审 3 项（发布评审/发布前检查 等）；运行中实例 4 个（2026 Q4 上线 等）；模板 6 个。详情见工作台页面。`
- 现有工具（如 `list_events`）默认 `limit` 由 MCP 包装层夹到 200；页面请求时按 100 控制
  体积，`list_events` 超过时页面分页（`afterSeq`）。

### 6.4 工具元数据矩阵（工具 × UI × 可见性）

| 工具 | `_meta.ui` | `visibility` | readOnlyHint | 用途 |
|---|---|---|---|---|
| `show_workbench`（新） | ✅ + `io.ginno/app` | model+app | ✅ | 入口 / 首页 |
| `list_instances`（新） | ✅ | model+app | ✅ | 实例目录 / 分页 |
| `my_reviews`（新） | ✅ | model+app | ✅ | 我的待审 |
| `get_instance`（新） | ✅ | model+app | ✅ | 实例详情头 |
| `get_manual` | ✅ | model+app | ✅ | 当前待办 / nextActions / 表单 |
| `list_events` | ✅ | model+app | ✅ | 事件流 |
| `list_templates` | ✅ | model+app | ✅ | 模板列表 |
| `get_template` | ✅ | model+app | ✅ | 模板图 |
| `submit_event` | ✅ | model+app | ✗ | 认领/提交/进度 |
| `check_result` | ✅ | model+app | ✗ | L2 校验回写 |
| `approve_node` / `reject_node` | ✅ | model+app | ✗ | 审批 / 驳回 |
| `create_instance` | ✅（P2 表单用） | model+app | ✗ | 发起实例（P2） |
| `import_sop_markdown` / `propose_approval_rule` / `approve_approval_rule` / `rebuild` | ❌（只写 `_meta.ui.visibility:["model"]` 排除 app） | model | 视工具 | 管理类，页面不可见不可调 |

> 注：Ginno 的 `_visible_to` 对 `visibility` 缺失默认 `["app","model"]`——**没写 `_meta.ui`
> 的工具同样会被 app 调用到**（`apps_surface.call_tool` 只校验 `_visible_to(app)`，
> 只是不会产出 `mcpApp` 更新）。要排除管理类工具，必须给它们写
> `_meta: {"ui": {"visibility": ["model"]}}`（无 `resourceUri`：不进入 `tools_with_ui`、
> 不渲染卡片，模型照常可见；app 调用一律 `PermissionError`）。反过来，`submit_event`
> 等写工具要保留 `app` 可见性并把 `visibility` 写成合法值（`["model","app"]` 或省略）。

### 6.5 错误结构

失败时：

```json
{
  "content": [{"type": "text", "text": "{\"error\":\"expectedEpoch 与当前值不符\"}"}],
  "structuredContent": {
    "error": {
      "code": "STALE_REJECTED",
      "message": "expectedEpoch 与当前值不符",
      "details": {"errors": ["…"]}
    }
  },
  "isError": true
}
```

- `code` 直接用 `error::Code::name()`（`UNAUTHORIZED`/`NOT_FOUND`/`STALE_REJECTED`/
  `PERM_DENIED`/`VALIDATION_FAILED`/`NOT_ALLOWED`/`INSTANCE_NOT_RUNNING`/
  `ARTIFACT_MISSING`/`DSL_INVALID`/`CONFLICT`/`INTERNAL`）。
- 注意：Ginno `app_result()` 遇到 `isError=true` 时**不产出** `mcpApp` 更新（符合预期），
  但 iframe 的 `tools/call` 响应仍拿到 `content`；页面优先读 `structuredContent.error`
  （`mcpApp` 存在时）——若未来宿主在错误路径不透传 `structuredContent`，回退解析
  `content[0].text` 的 JSON。
- 前端错误映射：
  - `STALE_REJECTED` → 「该节点已更新」+ 自动重新 `get_manual`（只读）并提示用户重试动作；
  - `PERM_DENIED` → 「你的 SOPFlow 角色无权执行此操作」（不提供重试）；
  - `VALIDATION_FAILED` → 在表单/动作旁展示字段级信息；
  - `NOT_FOUND` → 提示实例不存在，返回首页；
  - `INSTANCE_NOT_RUNNING` / `NOT_ALLOWED` → 提示实例当前状态不允许该操作并刷新详情；
  - 宿主层 403（Ginno 权限策略拒绝）→ 显示 allow 规则提示（附工具全名
    `mcp_sopflow_<tool>`）；504 超时 → 「结果未知，请刷新确认」。

## 7. 关键时序

### A. 首次从标签栏打开（不经过聊天/模型）

```mermaid
sequenceDiagram
  participant U as 用户
  participant H as Ginno 宿主
  participant R as Ginno Runtime
  participant S as sopflow-server mcp
  participant V as 应用 iframe
  U->>H: 标签栏 ＋ → 选「SOPFlow 工作台」
  H->>R: POST /api/mcp/call (show_workbench, {}, entryUri, sourceVersion)
  R->>S: tools/call show_workbench {}
  S-->>R: content + structuredContent + _meta(previewInstanceId)
  R-->>H: ok + mcpApp(update)
  H->>R: GET /api/mcp/ui?server=sopflow&tool=mcp_sopflow_show_workbench
  R->>S: resources/read ui://sopflow/workbench.html
  S-->>R: HTML
  H->>V: srcdoc + 推送 ui/notifications/tool-result（含 structuredContent）
  V->>H: ui/initialize → initialized
  V->>H: 渲染首页快照
```

### B. 打开实例子视图

```mermaid
sequenceDiagram
  participant U as 用户
  participant H as 宿主
  participant V as iframe
  participant S as sopflow-server mcp
  U->>V: 点击实例「2026 Q4 上线」
  V->>H: notification io.ginno/open-view {id:"instance:<id>", title:"2026 Q4 上线"}
  H->>H: 同一会话新建子视图（同资源 + 同 result，viewId 写入）
  H->>V: 重新挂载 iframe（tool-result._meta["io.ginno/viewId"]="instance:<id>"）
  V->>H: tools/call get_manual {instanceId}
  H->>H: 宿主确认框（首次）→ 调用
  H->>S: tools/call get_manual
  S-->>H: manual/current/nextActions
  H-->>V: reply（structuredContent）
  V->>V: 渲染详情；可继续 tools/call get_instance / list_events
```

> 说明：Ginno 的 `open-view` 不改变服务端状态，只是同资源新视图 + `viewId`；子视图从
> 重新挂载开始，靠自身 `tools/call` 拉取详情（`get_manual` 等），不依赖首页结果。

### C. 审批动作（写操作）

```mermaid
sequenceDiagram
  participant U as 用户
  participant V as iframe
  participant H as 宿主
  participant R as Ginno Runtime
  participant S as sopflow-server mcp
  U->>V: 填写审批表单 → 点「批准」
  V->>H: tools/call approve_node {instanceId,nodeKey,expectedEpoch,attemptNo,response}
  H->>H: 确认框（参数纯文本展示，来源 sopflow）→「允许这一次」
  H->>R: POST /api/mcp/call
  R->>R: permission policy allow? 否 → 403
  R->>S: tools/call approve_node
  S->>S: authenticate → 角色检查 → 事务写事件 + 审计
  S-->>R: 成功结果（新快照/structuredContent）
  R-->>H: ok + mcpApp
  H-->>V: JSON-RPC reply + ui/notifications/tool-result
  V->>V: 按提示刷新 get_manual / 回到首页
```

### D. 从对话进入

- 模型调用 `mcp_sopflow_show_workbench` → 聊天出现应用卡片（带「在标签页打开」）→ 点开
  标签页复用结果快照；后续页面动作与 §C 相同；页面动作的成功结果会同步更新聊天里的
  卡片与其它同实例标签（Ginno `preview.receiveApp`）。

## 8. 页面实现方案（`server/src/mcp/workbench.html`）

- **单文件**：内联 CSS + 原生 JS（无构建链、无 npm 依赖），由 `include_str!` 编进
  `sopflow-server`，`resources/read` 直接返回。目标 ≤ 80 KB（估算：样式 8 KB、逻辑
  25–40 KB）；不引用任何外部 URL。
- **桥客户端**（约 100 行，独立于业务）：
  1. `ui/initialize`：`{protocolVersion:"2025-11-21", appInfo:{name:"sopflow-workbench", version}}`
     → 读回 `hostInfo/hostCapabilities/hostContext.theme`；发送
     `ui/notifications/initialized`；
  2. 等待/接收 `ui/notifications/tool-result`：`params` 是 CallToolResult；若带
     `_meta["io.ginno/viewId"]`，切到对应子视图；
  3. `tools/call`：递增 `id`，串行队列（Ginno 桥就是串行的）；`reply.result`
     读 `structuredContent`（失败读 `structuredContent.error` 或 `content[0].text`）；
  4. 监听 `ui/notifications/host-context-changed`（切主题）、
     `io.ginno/restore-view-state`（恢复筛选）；
  5. 若 1.5s 内无 host 应答（非 Ginno 宿主）→ 显示「请在 Ginno 中打开此应用」；
  6. 发 `io.ginno/view-state`（≤2048 字符）与 `io.ginno/open-view`（仅用户点击后）。
- **SDK 兼容**：不引入 `@modelcontextprotocol/ext-apps` 包（无法外链）；手写协议客户端与
  官方 `App` 类行为一致。若未来允许内联构建产物，可换成官方 SDK 打包，但接口契约不变。
- **视图路由**：`viewId` 为空 = 首页；`instance:<id>` = 详情；`template:<id>` = 模板详情。
  `new URL`/`location.hash` 不用（沙箱 srcdoc 环境下无意义）。
- **数据缓存**：每个视图本地 `state`，操作后按服务端结果刷新；不把上一会话数据写回。
- **i18n**：P1 中文文案；预留 `LANG` 变量（来自 `<html lang>` 或 hostContext 若未来提供），
  不硬编码英文长文。
- **主题**：`data-theme="dark|light"` 根属性；颜色取自 Ginno `ui-style.md` 的语义色
  （背景/卡片/边框/主色/危险色），不照搬 SOPFlow Web 的整套 CSS（体积原因），但保留其
  信息密度与中文术语（待审/实例/节点/门禁/说明书/nextActions 等）。
- **渲染安全**：所有服务端字符串走 `textContent`；事件/材料等富文本只做纯文本展示；
  表单字段按 `responseSchema` 的 `type/enum/required/title` 映射到原生控件，不执行
  服务端提供的模板/HTML。
- **审批表单范围（P1）**：支持 `string`/`number`/`boolean`/`enum`/`object`（一层）/
  `array<string>`；`required` 校验。复杂嵌套/条件 schema 回退为 JSON 文本域，P2 再增强。

## 9. Ginno 侧改动范围

**P1：不改 Ginno 宿主代码**，仅：

- 本设计文档；
- （可选）`integrations/mcp/sopflow/README.md`：配置示例、权限 allow 片段、验证步骤
  （类似 launchboard 的接入说明）；
- （可选）回归夹具：把 SOPFlow MCP 作为第二个 MCP App 样例加入现有 packaged UI e2e
  或脚本冒烟（需要本机有 `sopflow-server` 二进制，可跳过）。

**Ginno 宿主已有能力的已知限制（写进用户文档）**：
- 应用入口在会话标签栏 `＋` 或聊天卡片；没有全局应用中心/独立页（RFC 未实现）；
- 刷新 = 重新调用入口工具（`show_workbench`），不重放写操作；
- 非 bypass 模式下应用调用受 `permissions.allow` 约束（`ask` 即 403）。

**P2 可选宿主增强（非本应用必需）**：`/api/mcp/call` 的 `ask` 决策回环到宿主确认卡
（让用户不必把写工具加入 allow）；应用中心 RFC 落地后 `sopflow-workbench` 直接出现。

## 10. 接入配置与验证

```jsonc
// ~/.ginno 配置的 mcpServers 段（设置 → MCP，保留已有条目）
{
  "mcpServers": {
    "sopflow": {
      "transport": "stdio",
      "command": "/Users/<you>/workspace/sopflow-handbook/build/server/sopflow-server",
      "args": ["mcp"],
      "env": {
        "SOPFLOW_DB": "/Users/<you>/.sopflow/sopflow.db",
        "SOPFLOW_HOME": "/Users/<you>/.sopflow",
        "SOPFLOW_SPECS_DIR": "/Users/<you>/workspace/sopflow-handbook/specs",
        "SOPFLOW_API_KEY": "<角色密钥>"
      }
    }
  }
}
```

> `sopflow-server mcp` 直接打开同一 `SOPFLOW_DB`（与常驻 HTTP 服务并存时按 SOPFlow 现有
> 约定共享 SQLite；不要求 HTTP 服务在线）。`SOPFLOW_API_KEY` 是 SOPFlow 角色密钥
> （admin / dev / product / business / test / ops…），只读浏览用任意有 `VIEW` 的角色即可，
> 审批需要 `APPROVE/REJECT`（如 `business`/`product`/`admin`）。

**权限 allow 建议（只读工具）**：

```jsonc
"permissions": {
  "allow": [
    "mcp_sopflow_show_workbench(*)",
    "mcp_sopflow_list_instances(*)",
    "mcp_sopflow_my_reviews(*)",
    "mcp_sopflow_get_instance(*)",
    "mcp_sopflow_get_manual(*)",
    "mcp_sopflow_list_events(*)",
    "mcp_sopflow_list_templates(*)",
    "mcp_sopflow_get_template(*)"
  ]
}
```

写工具（`mcp_sopflow_submit_event`、`mcp_sopflow_check_result`、
`mcp_sopflow_approve_node`、`mcp_sopflow_reject_node`）建议留 `ask`（由宿主确认框逐次
确认）；**注意当前 `ask` 在 `/api/mcp/call` 直接 403**——要么在 `permissions.allow`
显式放行，要么依赖默认 `bypass_permissions: true`。这是宿主现状，不是 SOPFlow 应用
的权限设计。

**验证步骤（实现后执行）**：

1. SOPFlow：`cargo test --locked --workspace`；用 stdin 管道逐条发
   `initialize` / `tools/list` / `resources/list` / `resources/read` / `tools/call`，
   核对 `_meta`、`structuredContent`、`isError` 与错误码。
2. Ginno：MCP 设置加载 `sopflow` → 会话标签 `＋` 出现「SOPFlow 工作台」→ 打开首页 →
   打开实例详情 → 审批动作触发宿主确认 → 成功刷新；关闭 bypass 且未 allow 时确认 403
   提示；禁用 `resources`/断连时降级提示。

## 11. 失败态与降级表

| 情形 | 页面/用户看到 | 恢复 |
|---|---|---|
| SOPFlow 未构建/命令不存在 | Ginno MCP 设置里服务显示连接失败；应用目录无 SOPFlow 入口 | 构建 `make rust` 并重载 MCP |
| `SOPFLOW_API_KEY` 缺失/无效 | 工具返回 `UNAUTHORIZED` 结构化错误，页面错误条 | 修正 env 后重载 MCP 服务 |
| 密钥角色不足（无 VIEW/APPROVE） | `PERM_DENIED`；页面隐藏/禁用对应按钮（nextActions 已按角色裁剪） | 换有权限的 key 或由有权限者处理 |
| `SOPFLOW_DB` 不可写/锁冲突 | `INTERNAL`/错误文本 | 检查数据库路径/并发；页面可重试读 |
| MCP 服务未连接/断连 | 宿主卡片显示未连接；刷新失败提示 | 设置 → MCP 重连；页面「重新打开」 |
| 结果 > 64 KiB | Ginno 丢弃 `mcpApp`（入口刷新失败） | SOPFlow 侧 48 KiB 截断 + `truncated` 标记；分页拉取 |
| 页面加载超时/握手失败 | 页面显示连接失败提示 | 关闭重开标签；检查 Ginno 版本 |
| 权限策略 403 | 页面错误条带工具全名与 allow 指引 | 用户加 allow 或调整策略 |
| 宿主确认框取消 | 无状态变化，页面恢复可操作 | 用户重试 |
| `STALE_REJECTED` | 「节点已更新」提示 + 自动重读详情 | 用户按最新状态重试动作 |
| 写操作超时 504 | 「结果未知，请刷新确认」（不自动重试） | 手动刷新详情核对 |
| 实例已结束/不存在 | 提示并返回首页 | —— |
| 页面 HTML 改版 | Ginno 记住的「永远允许」失效，重新确认 | 用户确认新版本 |
| 旧版 Ginno（无 MCP Apps） | 普通文本工具结果照常工作（`content` 文本保留） | 升级 Ginno |

## 12. 测试清单（实现时按此补）

**SOPFlow Rust（`server/src/mcp/tests.rs` 或独立测试模块）**
- `initialize`：capabilities 含 resources；protocolVersion 回显；未知版本回落。
- `resources/list` 返回 1 个 `ui://` 资源且 mimeType 正确；`resources/read` 返回内嵌
  HTML 且摘要稳定；未知 URI → -32602。
- `tools/list`：`_meta.ui`、`io.ginno/app`、`annotations.readOnlyHint` 出现在对应工具；
  管理类工具无 `_meta.ui` 且不带 `app` 可见性。
- `show_workbench`：角色/分页/空库；快照 ≤48 KiB（构造大量实例触发截断并断言
  `truncated` 与 `hasMore`）；`content` 摘要不超长；`_meta.previewInstanceId` 存在。
- `list_instances`：与 HTTP `/api/v1/instances` 同参数同结果（filter=mine、搜索词 >200
  字拒绝、pageSize 越界拒绝、无 VIEW 角色 `PERM_DENIED`）。
- `my_reviews`：limit 边界 1..200、cursor 往返、byDeadline 排序、角色投影。
- `get_instance`：不存在 → NOT_FOUND；无权 → PERM_DENIED；带头部字段。
- `get_manual` / `list_events` / `list_templates` / `get_template`：`structuredContent`
  与 `content` 一致；`isError` 路径带 `structuredContent.error.code`（`STALE_REJECTED`
  用过期 expectedEpoch 触发）；写工具成功结果也带 `_meta.ui` 更新。
- 回归：模型纯文本调用路径不回归（`content[0].text` 仍是可读 JSON/摘要）。

**Ginno 侧（宿主不改，验证适配）**
- 用现有 packaged UI 冒烟或手工脚本：加载 sopflow MCP → `tools-with-ui` 含
  `mcp_sopflow_show_workbench`（entry）→ `GET /api/mcp/ui` 返回 HTML 且 appVersion 稳定 →
  entry 调用返回 `mcpApp`；`/api/mcp/call` 调 `approve_node` 走权限策略（allow/bypass
  成功、ask 403）。
- 如新增 `integrations/mcp/sopflow/` 样例：mock SOPFlow MCP 服务（测试夹具）覆盖 entry-read、
  open-view、view-state、`structuredContent` 超 64 KiB 降级。
- 安全：页面无法调用管理类工具（app visibility 拒绝）；页面 HTML 变化使记住的授权失效；
  页面无外部网络请求；错误消息不泄露数据库路径/密钥。

**手工验收脚本（P1 完成定义）**
1. 打开首页看到 counts/待审/实例，无模型请求；
2. 点实例进详情，看到当前待办与 nextActions，事件流；
3. 用角色有 APPROVE 的 key 审批：弹宿主确认框 → 成功 → 状态更新；同会话聊天卡片同步；
4. 用无 APPROVE 的 key：按钮不可见/被拒 `PERM_DENIED`；
5. 过期 epoch 提交 → `STALE_REJECTED` → 自动重读；
6. 关掉网络/断连 → 错误可恢复，不崩不白屏；
7. 关闭 bypass 且未 allow 写工具 → 403 提示带 allow 指引。

## 13. 里程碑拆分

**P1（MVP，一次交付）**
1. SOPFlow MCP：resources 能力 + `resources/list/read` + `_meta.ui`/`io.ginno/app` +
   `structuredContent` + 结构化错误 + `initialize` 版本回显；
2. 新工具：`show_workbench`、`list_instances`、`my_reviews`、`get_instance`；
3. `workbench.html`：首页 + 实例详情（当前待办/nextActions/事件流）+ 操作（认领/提交/
   校验/审批/驳回，approve/reject 按 `responseSchema` 基础表单）+ 错误/空态/主题/子视图/
   view-state；
4. 模板列表/详情（只读，可在 P1 内完成，纯读）；
5. Ginno 接入文档 + 权限 allow 片段 + 测试；
6. 手工验收 §12。

**P2**
- 发起实例（`create_instance` 表单）、实例材料/交付物查看（新增 `get_artifact` 等读工具）、
  待审按截止时间排序/分页增强、复杂表单 schema、页面内搜索防抖；
- Ginno 宿主 `/api/mcp/call` 的 `ask` 回环确认；应用中心 RFC 落地后校验目录展示；
- 把新读工具的 `visibility` 调为仅 `app`（如果模型工具表过载）。

**P3**
- 模板导入/发布/版本对比（风险高，需额外确认）；
- 独立工作页 / 多应用切换（依赖 Ginno RFC）；
- 实时更新（SOPFlow WebSocket 桥，非 P1 边界）。

**永不做**
- iframe 内直连 HTTP、注入密钥、外部 CDN、`eval`；
- Ginno 宿主按 `sopflow` 服务名分支；
- 自动重放写操作。

## 14. 待确认（评审时请拍板）

1. **入口工具是否对模型可见**：默认 `show_workbench` 对 model+app 可见（聊天里也能
   「看看我的 SOPFlow 待审」）；若不想污染模型工具表，可改 `visibility: ["app"]`（标签
   `＋` 仍可用）。
2. **SOPFlow 身份**：P1 一个 Ginno MCP 配置对应用一把 `SOPFLOW_API_KEY`（一个 Principal）。
   是否需要在 Ginno 侧支持同一服务多 key 切换？建议 P2。
3. **UI 视觉**：默认跟随 Ginno 主题 token + 保留 SOPFlow 信息密度；是否需要严格复刻
   SOPFlow Web 的视觉（会增加单文件体积）？
4. **审批表单范围**：P1 基础字段（string/number/boolean/enum/object 一层/array<string>），
   复杂 schema 回退 JSON 文本域——是否可接受？
5. **材料/交付物**：P1 是否必须能看到节点交付材料列表？（需要新增 `get_artifact` 读工具，
   涉及文件/签名 URL；建议放 P2，先看 manual + 事件流。）
6. **P1 是否包含模板浏览**：建议包含（纯读、成本低）；如要压缩范围可挪 P2。
