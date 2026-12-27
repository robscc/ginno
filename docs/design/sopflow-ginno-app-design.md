# SOPFlow 的 Ginno 应用（MCP Apps）设计

- 状态：**设计稿 v0.2（2026-12-27，6 条评审决策已拍板并入）**——仍为设计稿，未开始实现。
- 决策记录（2026-12-27 用户确认）：
  1. **只增量开发应用，不改现有应用行为**：现有 13 个 SOPFlow MCP 工具（定义、输出、元数据）
     与 Ginno 宿主行为一律不动；新增能力只放进应用专用工具与 `resources`。
  2. **身份：单 key**——一个 Ginno MCP 配置对应一把 `SOPFLOW_API_KEY`。
  3. **视觉：跟随 Ginno**（主题 token / 暗亮主题 / 语义色）。
  4. **P1 支持任意 JSON Schema 渲染**（结构化表单 + 客户端校验，见 §8.2）。
  5. **交付材料放 P1**（新增应用读工具 + 材料查看视图，见 §6.2 / §5）。
  6. **模板浏览进 P1**。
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

1. 查看 **我的待审**、**运行中实例**、模板概览与模板详情；
2. 打开实例详情：当前待办节点、运行时说明书（manual / nextActions / outputContract）、
   **节点交付材料（列出并可预览文本/小图片）**、事件流；
3. 在宿主确认下推进节点：认领 / 提交 / 校验 / 审批 / 驳回（**直接复用现有 MCP 工具**，
   不改它们的行为），审批/驳回表单支持**任意 JSON Schema 渲染**（§8.2）。

**硬约束：只增量开发应用，不改现有行为**

- 现有 13 个 SOPFlow MCP 工具的 `tools.json` 条目（名称、描述、inputSchema、输出文本、
  错误文本）逐字节不变；不添加 `_meta.ui`、不改输出形状。
- Ginno 宿主代码不改；模型工具表不因本应用新增工具而变化（新工具全部 `visibility=["app"]`）。
- 新增能力只通过：`initialize` 增加 `resources` 能力、`resources/list` / `resources/read`
  暴露内嵌 HTML、追加应用专用工具（app-only、只读）、追加新工具的结构化结果/错误。
- 回归守住：现有 13 个工具的调用结果与 `tools/list` 输出有 golden 断言（§12）。

**非目标（v1 明确不做）**：
- 不实现 Ginno「应用中心 / 独立工作页」RFC（那是 Ginno 宿主侧另一条线；本应用先把声明
  字段按 RFC 写好，将来该 RFC 落地后自动出现在应用中心）。
- 不在 iframe 里直连 SOPFlow HTTP/WebSocket、不嵌外部 URL/字体/CDN。
- 不复刻 SOPFlow 浏览器工作台全部功能（模板编辑/发布/导入、材料上传、管理操作、人员/
  派发配置、发起实例留 P2/P3 或永不做）。
- 不在 Ginno 宿主里按服务名 `sopflow` 写任何分支逻辑。

## 2. 现状核对（设计前提）

### 2.1 Ginno 现有 MCP Apps 能力（已实现，可直接用）

| 能力 | 代码位置 | 对 SOPFlow 应用的意义 |
|---|---|---|
| 透传工具 `_meta.ui`（resourceUri/csp/permissions/visibility） | `mcp/registry.py::_wrap_tool`、`mcp/tool_schema.py::_visible_to` | 新增的 app-only 工具带 `ui://` 声明即可在标签页渲染 |
| `ui://` 资源读取（text 或 base64 blob） | `mcp/apps_surface.py::read_resource`、`GET /api/mcp/ui` | SOPFlow 的 `resources/read` 返回内嵌 HTML |
| 应用回调 `POST /api/mcp/call` | `api/mcp_apps.py` | iframe 的 `tools/call` 转成 MCP 调用 |
| 沙箱 iframe `sandbox="allow-scripts"`（无 same-origin） | `McpAppFrame.tsx` | 页面不能碰宿主 DOM/localStorage/凭证 |
| postMessage 桥：`ui/initialize` / `ui/notifications/initialized` / `tools/call` / `logging/*`，宿主回推 `ui/notifications/tool-result` | `lib/mcpAppBridge.ts` | 页面只用标准 JSON-RPC 方言，启动时协商版本 |
| 只读入口声明 `_meta["io.ginno/app"]`（`version:1`、`launch:"entry-read"`、`readOnlyHint=true`、无必填参数、`visibility` 含 `app`、标题 ≤60 字符） | `mcp/apps_surface.py::_app_entry` | 标签栏 `＋` 可直接打开应用，不先发聊天消息 |
| 结构化结果保留 `structuredContent`（≤64 KiB，超出整条丢弃） | `mcp/app_results.py::app_result` | 仅新工具（带 `_meta.ui`）走结构化字段 |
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
| G3 | `tools/call` 无 `structuredContent` | 新应用工具缺少结构化结果 | §6.1 新工具双通道；现有 13 工具**保持不动**，页面解析其文本 JSON |
| G4 | MCP 工具缺列表/材料类读工具（HTTP 面有 `/api/v1/instances`、`/me/reviews`、`/instances/{id}`、`/artifacts`、`/artifacts/{id}/content`） | 看板只能一次看一个 `get_manual`，材料无法读取 | §6.2 新增 `list_instances` / `my_reviews` / `get_instance` / `list_artifacts` / `get_artifact` |
| G5 | 无 UI HTML | —— | §8 单文件内嵌页面 |
| G6 | 错误只回文本 `{"error": ...}` | 页面无法按错误码分流（如 `STALE_REJECTED`） | §6.5：新工具带结构化错误；现有工具错误文本不动，页面写失败后一律重读状态 |
| G7 | `initialize` 不回显客户端版本 | 新版客户端可能协商不一致 | §6.1 回显支持版本 |

权限现状（服务端权威）：`SOPFLOW_API_KEY` → `Principal(roles)` →
`permissions::capabilities(role)`（`VIEW`/`CLAIM`/`SUBMIT`/`APPROVE`/`REJECT`/`CHECK`/
`ADMIN`/`TEMPLATE_MANAGE`…）；`get_manual` 已按当前 principal 投影
`current[].nextActions`、`epoch`、`attemptNo`、`responseSchema`、`formHint`，
直接可驱动页面按钮与审批表单。材料元数据与内容由 `artifacts::list` / `artifacts::load_content`
搬运（`server/src/artifacts.rs`，内容有 `max_artifact_bytes` 上限、校验 SHA-256，外链永不抓取）。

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

### 3.4 增量边界（「不改现有行为」的落地）

| 层 | 改什么 | 不改什么 |
|---|---|---|
| `server/src/mcp/mod.rs` | `initialize` 增加 `resources` 能力、协议版本回显；新增 `resources/list`、`resources/read`；`tools/call` 对**新工具**返回 `structuredContent` / 结构化错误 | `tools/call` 对现有 13 个工具的分支与 `tool_result` 输出逐字节不变 |
| `server/src/mcp/tools.json` | 末尾**追加** 6 个应用专用工具条目（`_meta.ui.visibility:["app"]`） | 现有 13 个条目一字不改 |
| `server/src/mcp/workbench.html`（新） | 单文件 UI，`include_str!` 内嵌 | —— |
| Ginno 宿主 | 不改代码 | 现有卡片、权限、桥协议不变 |

说明：现有工具没写 `_meta.ui`，Ginno 默认 `visibility=["app","model"]`，所以页面仍能调用
现有工具（`get_manual` / `list_events` / `list_templates` / `get_template` / `submit_event` /
`check_result` / `approve_node` / `reject_node`）——无需改它们。其响应里没有
`structuredContent`，页面从 `content[0].text` 解析既有 JSON（`server/src/mcp/mod.rs`
的 `tool_result` 一直是 `value.to_string()`）；也不会产生 `mcpApp` 推送，聊天卡片行为
保持现状。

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
   单 key：P1 一把 `SOPFLOW_API_KEY` = 一个固定 Principal（用户已拍板）；换角色需改 MCP
   配置并重载，P2 再考虑多 key。

**页面调用的工具白名单（全部走**现有**或新增 read-only 工具）**

- 新增应用专用（`visibility:["app"]`，模型不可见，不改模型工具表）：
  `show_workbench`、`list_instances`、`my_reviews`、`get_instance`、`list_artifacts`、
  `get_artifact`——全部 `readOnlyHint:true`、`_meta.ui` 指向同一 `resourceUri`。
- 现有只读工具（不改）：`get_manual`、`list_events`、`list_templates`、`get_template`。
- 现有写工具（不改）：`submit_event`、`check_result`、`approve_node`、`reject_node`——
  由页面按服务端 `nextActions` 呈现（服务端已按角色裁剪可用动作，页面不自行推测权限）。
- 管理类现有工具（`import_sop_markdown`、`propose_approval_rule`、`approve_approval_rule`、
  `rebuild`）：**不改它们的元数据**；页面源码不调用它们、也不提供入口。
  **残余边界（现有行为）**：Ginno 当前让 app 可调用所有默认可见的 MCP 工具，包括这 4 个
  管理工具；本设计不改该行为（符合「不改现有应用行为」）。若要收紧，应在 Ginno 侧另行
  立项（如要求 app 调用仅限带 `_meta.ui` 的工具），不在本应用范围内。

**其他安全约定**

- 页面 HTML 不包含 `SOPFLOW_API_KEY`、数据库路径、本机绝对路径；HTML 由 SOPFlow 二进制
  内嵌，`ui://sopflow/workbench.html` 的摘要会进入 Ginno 的授权绑定，改版即失效重确认。
- 页面不发任何 `fetch`/`XHR`/`WebSocket`/external `<script>`；只用 `postMessage`。
- 页面不执行 `eval`/动态脚本；不信任工具返回的 HTML 片段（一律 `textContent` 或
  白名单渲染，防 XSS——SOPFlow 的 manual/事件内容来自用户模板与运行数据）。
- 写操作失败/超时**不自动重试**：展示错误并重读状态；成功后以服务端返回为准刷新。
- 材料内容：`get_artifact` 只返回 ≤32 KiB 的内联内容（文本或小图片 data URL），更大的文件、
  二进制、外链只返回元数据，不暴露外链 URL/签名参数。
- 不把页面内容塞进模型上下文：`show_workbench` 不进入模型工具表（app-only）；页面引用
  只带 `view`/`title`（现有 `<ginno_mcp_page>` 规则）。

## 5. 信息架构与界面

**应用标识**

- `resourceUri`: `ui://sopflow/workbench.html`
- `id`: `sopflow-workbench`，`title`: `SOPFlow 工作台`
- `launch`: `entry-read`，入口工具：`show_workbench`（空参数只读、app-only）
- `previewInstanceId`: `sopflow`（单实例；所有应用专用工具返回都带
  `_meta["io.ginno/previewInstanceId"]="sopflow"`）

**视图（同一 HTML 资源，按 `io.ginno/viewId` 切换）**

| 视图 | viewId | 打开方式 | 内容 |
|---|---|---|---|
| 工作台首页 | 无（默认） | 标签 `＋` 选「SOPFlow 工作台」 | 顶栏身份与角色；KPI（我的待审 / 运行中 / 今日完成 / 模板数）；「我的待审」列表；「进行中实例」列表；刷新 |
| 实例详情 | `instance:<instanceId>` | 点列表项 → 发 `io.ginno/open-view` | 头部状态/模板/发起人；当前待办卡（`get_manual` 的 current、hint、nextActions 按钮、epoch/attemptNo）；**审批/驳回表单（任意 JSON Schema 渲染，§8.2）**；**材料（交付物）列表与预览**；事件流 |
| 模板详情 | `template:<templateId>` | 点模板项 → `open-view` | 模板版本、节点清单、参数、实例数（只读，`get_template`） |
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
│ [待办] [材料 3] [事件流]                                        │
├────────────────────────────────────────────────────────────────┤
│ 当前待办 · 节点 评审（PENDING_CONFIRM）                         │
│ 说明书：核实灰度范围与回滚方案…                                 │
│ 下一步（服务端按你的角色给出）： [批准] [驳回] [进度备注]         │
│ 读取版本 epoch=12 · attemptNo=2（提交时原样带回）                 │
├────────────────────────────────────────────────────────────────┤
│ 审批表单（responseSchema → 任意 JSON Schema 渲染）：             │
│  结论*  (● 通过 ○ 有条件通过)   备注 [______________]            │
│  附件清单*  [ + 添加一项 ]                                      │
│                                                    [提交审批]   │
├────────────────────────────────────────────────────────────────┤
│ 材料（交付物）：                                                │
│  📄 灰度范围.md · text/markdown · 2.1 KB  [预览]                │
│  🖼 拓扑.png · image/png · 48 KB           [在 SOPFlow 中查看]  │
└────────────────────────────────────────────────────────────────┘
```

**界面规则**

- **视觉跟随 Ginno**（用户拍板）：`hostContext.theme` 的 dark/light；语义色、圆角、间距、
  控件样式对齐 Ginno `docs/design/ui-style.md`；保留 SOPFlow 中文术语（待审/实例/节点/
  门禁/说明书/nextActions/交付物）与信息密度；不复制 SOPFlow Web 的整套 CSS。
- 所有时间显示为本地时间并标明「数据时间」（宿主收到成功结果的时刻）；数字/徽标只用
  服务端值，不本地累计。
- 写操作流：点击 → 客户端按 JSON Schema 校验（§8.2）→ 宿主确认框 → 调用 → 等待期间
  按钮禁用且**不改本地状态** → 成功则重读实例/待办刷新，失败展示错误并**无条件重读状态**
  （现有写工具的错误文本可能只含 `expectedEpoch 与当前值不符`；重读后展示最新版本，若错误
  文本含 `expectedEpoch`/`STALE` 则提示「节点已被他人更新」）。
- 错误条区分：SOPFlow 业务错误（新工具带 `code`；现有工具只显示错误文本）/ 宿主拒绝
  （403，提示权限策略）/ 超时（504 `mcp_tool_timeout`）/ 断连（503）；写操作超时给
  「结果未知，请刷新确认」。
- 材料视图：`list_artifacts` 列元数据（名称/类型/大小/创建时间/所属节点）；点击
  `get_artifact` 预览：文本 ≤32 KiB 内联展示（`<pre>` 纯文本）、图片 ≤24 KiB 以 data URL
  展示、超出/二进制/外链显示元数据与提示（不产生外部请求）。
- 表单：`responseSchema` 用统一 JSON Schema 渲染器（§8.2），支持嵌套对象/数组、`$ref`、
  `oneOf/anyOf`、条件字段、枚举、校验；`formHint` 作为说明文本展示；服务端仍是权威校验。
- 空态：无待审「当前没有需要你处理的节点」；无实例「还没有实例，可在对话中让 Agent 创建」；
  无模板「还没有模板」；无材料「该实例还没有交付材料」。
- 可访问性：所有按钮为 `<button>`，图标带可读文本，表单 label 关联，键盘可达，错误用
  `role="alert"`，尊重 `prefers-reduced-motion`。
- 子视图状态：用 `io.ginno/view-state` 保存筛选/列表模式/当前详情 tab/滚动位置
  （≤2048 字符）；重新挂载时接收 `io.ginno/restore-view-state`。不保存表单内容/敏感数据。
- 页面不自动轮询；只支持手动刷新与操作后刷新。后续如需实时（SOPFlow WebSocket），另立项。

## 6. SOPFlow MCP 契约扩展（增量）

### 6.1 协议层（`server/src/mcp/mod.rs`）

**initialize**：`capabilities` 追加 resources；`protocolVersion` 回显客户端请求值（支持
`2024-11-05`、`2025-06-18`，未知则回 `2025-06-18`）；`serverInfo`、`tools` 能力不变。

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

**tools/list**：返回 `tools.json` 原样内容。**现有 13 个条目一字不改**，只在末尾追加
6 个应用专用工具条目（§6.2），每条带 `_meta.ui` 与 `annotations`。

**tools/call**

- 现有 13 个工具：**分支与输出保持原样**（`content:[{type:"text",text: value.to_string()}]`；
  错误 `{"error": message}` + `isError:true`）。不加 `structuredContent`、不加 `_meta`、
  不产出 `mcpApp`——聊天卡片与模型行为完全不变。
- 新增 6 个工具：返回双通道 + 实例标识：

```json
{
  "content": [{"type": "text", "text": "精简摘要 / 错误信息"}],
  "structuredContent": { "...给 UI 的完整结构..." },
  "_meta": {"io.ginno/previewInstanceId": "sopflow"},
  "isError": false
}
```

- 新工具的 `structuredContent` 序列化必须 ≤ 48 KiB（§6.3、§6.6）。

**新工具的 `_meta` 约定**（只出现在追加的 6 个条目上；现有工具不加）：

```json
{
  "ui": {
    "resourceUri": "ui://sopflow/workbench.html",
    "visibility": ["app"]
  },
  "io.ginno/app": {
    "version": 1,
    "id": "sopflow-workbench",
    "title": "SOPFlow 工作台",
    "launch": "entry-read",
    "tools": ["show_workbench", "list_instances", "my_reviews", "get_instance",
              "list_artifacts", "get_artifact"]
  }
}
```

- `io.ginno/app` 只写在 `show_workbench` 上；`tools` 列出应用专用工具（供未来工作台
  RFC 使用；现有被页面调用的工具不列入此表，因为它们本来就在模型工具表里）。
- `visibility: ["app"]`：Ginno `_visible_to` 把新工具从模型绑定/延迟发现/Code Mode 中
  排除——**模型工具表与现有行为零变化**；标签 `＋` 入口与页面调用不受影响。

### 6.2 新增应用专用工具（全部 app-only、只读、复用现有实现）

| 工具 | 参数（camelCase） | 返回 `structuredContent` | 复用的现有函数 |
|---|---|---|---|
| `show_workbench` | 无（`{}`，`additionalProperties:false`） | 工作台快照（§6.3） | `list_templates` + `instance_directory` + `my_reviews` 组合 |
| `list_instances` | `filter?: "all"\|"started"\|"pending"\|"today"\|"mine"`（默认 `all`）、`status?`、`deptId?`、`initiator?`、`templateId?`、`nodeStatus?`、`search?`（≤200 字）、`page?`（≥1，默认 1）、`pageSize?`（1..100，默认 25）、`dayStart?`/`dayEnd?`（RFC3339） | `{counts, items, page, pageSize, total}`（items 含 `instanceId/name/templateId/templateName/status/updatedAt/pending/reviewKey`） | `runtime_store::instance_directory` + `instance_views::instance_created_view`（与 `instance_api.rs::list_instances` 同一逻辑） |
| `my_reviews` | `limit?`（1..200）、`cursor?`、`instanceId?`、`byDeadline?: bool` | `{items, total, nextCursor?}`（items 含 `instanceId/nodeKey/nodeName/templateId/attemptNo/epoch/...`） | `instance_views::my_reviews` |
| `get_instance` | `instanceId`（必填） | `instance_view`（与 `GET /api/v1/instances/{id}` 同构：状态、`nodes[]`（含 `artifacts` id、`nextActions`、`epoch`、`attemptNo`）、participants、children） | `instance_views::instance_view` |
| `list_artifacts` | `instanceId`（必填） | `{items: [{artifactId, nodeKey?, attemptNo?, type, name?, storageType, sizeBytes, checksum?, specRef?, structCheckResult?, createdBy?, createdAt?, hasContent}]}` | `artifacts::list`（`VIEW` + `require_view`；**去掉** `contentUrl` 与任何外链/签名 URL） |
| `get_artifact` | `artifactId`（必填）、`maxBytes?`（≤32768，默认 32768） | `{artifact: {同上元数据}, content: {kind: "text"\|"image"\|"binary"\|"too_large"\|"external", text?, dataUrl?, truncated?, sizeBytes}}` | `artifacts::metadata` + `artifacts::require_artifact_view` + `artifacts::load_content`（本地/S3 store；经 `Store::from_env`，外链永不抓取） |

**现有工具（不改，页面直接调用；响应为 `content[0].text` 的既有 JSON）**

- 只读：`get_manual`（current/nextActions/responseSchema/formHint/epoch/attemptNo）、
  `list_events`、`list_templates`、`get_template`。
- 写：`submit_event`、`check_result`、`approve_node`、`reject_node`。
- 页面用现有读工具得到的 `nextActions`、`responseSchema`、`epoch`、`attemptNo` 驱动按钮
  与表单；写操作成功/失败后按 §5 规则刷新（重新调 `get_manual`/`get_instance`/
  `list_artifacts`）。

**规则**

- 6 个新工具都需要 `VIEW` 能力；走现有 `authenticate` + 读事务路径。
  `list_instances` 的 `filter` 与 `DirectoryFilter` 枚举一致（`all/started/pending/today/mine`）。
- 参数校验错误返回 `VALIDATION_FAILED`（结构化错误，§6.5），文案与 HTTP 面一致。
- `get_artifact` 内容策略：`artifact.sizeBytes > maxBytes` → 不读内容，返回
  `kind:"too_large"`；≤maxBytes 且 UTF-8 解码成功 → `kind:"text"`（`truncated:false`）；
  ≤24 KiB 且常见图片 magic（PNG/JPEG/GIF/WebP）→ `kind:"image"` + `dataUrl`
  （`data:<mime>;base64,...`；总响应仍受 48 KiB 守卫，超则降级为 `too_large`）；
  其余 → `kind:"binary"`；外部引用（无法读取/外链）→ `kind:"external"`（不带 ref/URL）。
  服务端先按 `metadata.size_bytes` 判断，再调 `load_content(limit=min(config.max_artifact_bytes, maxBytes))`；
  摘要不符等错误按现有 `INTERNAL` 返回。
- 新工具都是只读（`readOnlyHint:true`），写能力全部来自现有工具。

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
- `content` 文本（给模型/日志，简洁）：`SOPFlow 工作台快照：我的待审 3 项，运行中实例 4 个，模板 6 个。`
- 现有工具（如 `list_events`）默认 `limit` 由 MCP 包装层夹到 200；页面请求时按 100 控制
  体积，超过时页面分页（`afterSeq`）。

### 6.4 工具元数据矩阵（增量前后对照）

| 工具 | 来源 | `_meta.ui` | `visibility` | readOnlyHint | 页面是否调用 |
|---|---|---|---|---|---|
| `show_workbench` | 新增 | ✅ + `io.ginno/app` | `["app"]` | ✅ | ✅ 入口/首页 |
| `list_instances` | 新增 | ✅ | `["app"]` | ✅ | ✅ 实例目录 |
| `my_reviews` | 新增 | ✅ | `["app"]` | ✅ | ✅ 我的待审 |
| `get_instance` | 新增 | ✅ | `["app"]` | ✅ | ✅ 实例详情头 |
| `list_artifacts` | 新增 | ✅ | `["app"]` | ✅ | ✅ 材料列表 |
| `get_artifact` | 新增 | ✅ | `["app"]` | ✅ | ✅ 材料预览 |
| `get_manual` | 现有 | 不加 | 默认（app+model） | 原样 | ✅ 当前待办/表单 |
| `list_events` | 现有 | 不加 | 默认 | 原样 | ✅ 事件流 |
| `list_templates` | 现有 | 不加 | 默认 | 原样 | ✅ 模板列表 |
| `get_template` | 现有 | 不加 | 默认 | 原样 | ✅ 模板详情 |
| `submit_event` / `check_result` / `approve_node` / `reject_node` | 现有 | 不加 | 默认 | 原样 | ✅ 写操作 |
| `create_instance` | 现有 | 不加 | 默认 | 原样 | ❌（P2 才接） |
| `import_sop_markdown` / `propose_approval_rule` / `approve_approval_rule` / `rebuild` | 现有 | 不加 | 默认 | 原样 | ❌（管理类，不改） |

> 注：新工具「不加现有工具任何 `_meta`」是「不改现有应用行为」的直接要求。
> 现有工具带 `_meta.ui` 会让 Ginno 聊天渲染卡片，会改变现有行为——所以不做。

### 6.5 错误结构

**新工具**：失败时 `isError:true`，双通道：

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

- `code` 用 `error::Code::name()`（`UNAUTHORIZED`/`NOT_FOUND`/`STALE_REJECTED`/
  `PERM_DENIED`/`VALIDATION_FAILED`/`NOT_ALLOWED`/`INSTANCE_NOT_RUNNING`/
  `ARTIFACT_MISSING`/`DSL_INVALID`/`CONFLICT`/`INTERNAL`）。
- **现有工具错误保持原样**：`{"error": "<message>"}` + `isError:true`，无 `code`。
  页面从 `content[0].text` 解析；**任何写操作失败后无条件重读**（`get_manual` /
  `get_instance` / `list_artifacts`）并展示错误文本；错误文本含 `expectedEpoch` 时提示
  「节点已被他人更新」，其余按文本展示；**不重放写操作**。
- **Ginno 返回路径**（核对 `lib/mcpAppBridge.ts`）：新工具带 `_meta.ui`，Ginno 的
  `mcpApp.result` 含 `structuredContent`（≤64 KiB）并原样回给 iframe；现有工具无
  `mcpApp`，iframe 收到 `{content, structured?}`，页面从 `content[0].text` 解析。
  `isError:true` 时不产出 `mcpApp`，但 `content` 仍在；页面解析 `content[0].text` 的
  JSON 取 `message`（新工具若 `structuredContent` 被丢弃则回退到文本）。
- 前端错误映射：
  - 新工具业务码：`STALE_REJECTED` → 「该节点已更新」+ 重读；`PERM_DENIED` → 「你的
    SOPFlow 角色无权执行此操作」；`VALIDATION_FAILED` → 字段/动作旁展示；`NOT_FOUND` →
    提示实例不存在并返回首页；`INSTANCE_NOT_RUNNING` / `NOT_ALLOWED` → 提示并刷新详情；
  - 宿主层 403（Ginno 权限策略拒绝）→ 显示 allow 规则提示（附工具全名
    `mcp_sopflow_<tool>`）；504 超时 → 「结果未知，请刷新确认」；503 → 服务未连接，重连
    后重试。

### 6.6 材料读取的边界（P1）

- `list_artifacts` / `get_artifact` 只读、需 `VIEW`；`require_artifact_view` 复用现有
  授权（实例可见或创建者/全局）。
- 不返回 `contentUrl`、外链 `ref`、存储路径；不抓取外链（与 `artifact_store` 现有
  「External links are never fetched」一致）。
- 内容上限：文本 32 KiB、图片 24 KiB（data URL 计入 48 KiB 守卫）；超限只回元数据
  （`kind:"too_large"`）并在 UI 提示「请在 SOPFlow 工作台查看」。
- 材料原始字节不进入模型上下文（工具仅 app 可见，不暴露给模型）。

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
  U->>V: 填写审批表单（JSON Schema 客户端校验通过）→ 点「批准」
  V->>H: tools/call approve_node {instanceId,nodeKey,expectedEpoch,attemptNo,response}（现有工具，不改）
  H->>H: 确认框（参数纯文本展示，来源 sopflow）→「允许这一次」
  H->>R: POST /api/mcp/call
  R->>R: permission policy allow? 否 → 403
  R->>S: tools/call approve_node
  S->>S: authenticate → 角色检查 → 事务写事件 + 审计
  S-->>R: 成功结果（content[0].text = 既有 JSON；无 structuredContent）
  R-->>H: ok + content（无 mcpApp）
  H-->>V: JSON-RPC reply + ui/notifications/tool-result
  V->>V: 用新工具 get_manual / get_instance / list_artifacts 重读刷新；失败也一律重读
```

### D. 从对话与「不改现有行为」

- 6 个新工具 `visibility:["app"]`，模型工具表里看不到它们——对话里的工具调用与卡片渲染
  保持现状（现有 13 工具无 `_meta.ui`，仍渲染普通文本结果，不会出现应用卡片）。
- 应用入口只有会话标签栏 `＋` 的只读入口（`show_workbench` 的 `entry-read` 声明）；
  用户想从对话进入时可在回复里说「打开标签栏 ＋ → SOPFlow 工作台」。将来若 Ginno 工作台
  RFC 落地，同一入口声明会自动出现在应用中心。

## 8. 页面实现方案（`server/src/mcp/workbench.html`）

- **单文件**：内联 CSS + 原生 JS（无构建链、无 npm 依赖），由 `include_str!` 编进
  `sopflow-server`，`resources/read` 直接返回。目标 ≤ 120 KB（估算：样式 10 KB、桥 4 KB、
  schema 表单/校验 18–25 KB、视图逻辑 35–50 KB）；不引用任何外部 URL。
- **桥客户端**（独立于业务，约 100–150 行）：
  1. `ui/initialize`：`{protocolVersion:"2025-11-21", appInfo:{name:"sopflow-workbench", version}}`
     → 读回 `hostInfo/hostCapabilities/hostContext.theme`；发送
     `ui/notifications/initialized`；
  2. 等待/接收 `ui/notifications/tool-result`：`params` 是 CallToolResult；若带
     `_meta["io.ginno/viewId"]`，切到对应子视图；
  3. `tools/call`：递增 `id`，串行队列（Ginno 桥串行）；结果规整：
     `structuredContent ?? structured ?? JSON.parse(content[0].text)`；
     失败：`structuredContent.error`（新工具）或 `content[0].text` 的 `{error}`（现有工具），
     取 message/code；`isError` 时绝不把半截数据当成功；
  4. 监听 `ui/notifications/host-context-changed`（切主题）、
     `io.ginno/restore-view-state`（恢复筛选/tab）；
  5. 若 1.5s 内无 host 应答（非 Ginno 宿主）→ 显示「请在 Ginno 中打开此应用」；
  6. 发 `io.ginno/view-state`（≤2048 字符）与 `io.ginno/open-view`（仅用户点击后）。
- **SDK 兼容**：不引入 `@modelcontextprotocol/ext-apps` 包（无法外链）；手写协议客户端与
  官方 `App` 类行为一致。
- **视图路由**：`viewId` 为空 = 首页；`instance:<id>` = 详情；`template:<id>` = 模板详情。
  不用 `new URL`/`location.hash`（沙箱 srcdoc 环境无意义）。
- **数据缓存**：每个视图本地 `state`，操作后按服务端结果刷新；不把上一会话数据写回。
  切换详情 tab 用本地状态；筛选/tab 写 `io.ginno/view-state`。
- **i18n**：P1 中文文案；预留 `LANG` 变量，不硬编码英文长文。
- **主题**：`data-theme="dark|light"` 根属性；颜色取自 Ginno `docs/design/ui-style.md`
  的语义色（背景/卡片/边框/主色/危险色/成功/警告），圆角/字号/间距沿用 Ginno；不搬
  SOPFlow Web CSS。**跟随 Ginno**（用户拍板）。
- **渲染安全**：所有服务端字符串走 `textContent`；事件/材料文本只做纯文本展示；不执行
  服务端提供的模板/HTML；图片 data URL 仅接受 `data:image/(png|jpeg|gif|webp);base64,`
  前缀。

### 8.1 材料查看（P1）

- 详情页「材料」tab：`list_artifacts {instanceId}` → 按节点/时间分组列表（名称、type、
  大小、创建时间、`hasContent`）；点击 → `get_artifact {artifactId}`：
  - `kind:"text"` → `<pre>` 纯文本（保留换行；不渲染 markdown 为 HTML，P2 可选安全渲染）；
  - `kind:"image"` → `<img src=dataUrl alt=name>`（限 `data:image/*;base64`）；
  - `kind:"too_large"` / `"binary"` / `"external"` → 元数据 + 提示「请在 SOPFlow 工作台
    查看」；不发起外部请求。
- 加载中/失败/空态；切换材料不串数据（用请求序号丢弃迟到的响应）。

### 8.2 JSON Schema 表单渲染器（P1，用户拍板「支持任意 JSON Schema 渲染」）

`responseSchema`（审批/驳回等）与未来表单统一走一个自写渲染器（无外部依赖，作为
`workbench.html` 内的独立模块）：

**支持范围（结构化渲染 + 校验）**

| JSON Schema 构造 | 渲染 / 行为 |
|---|---|
| `type`: `object` / `array` / `string` / `number` / `integer` / `boolean` / `null`，类型数组（nullable） | 对应控件；类型数组渲染为「Null 开关 + 主类型」 |
| `properties` + `required` | 递归字段组；必填标 `*`；缺失/类型不符给出字段级错误 |
| `additionalProperties: false / true / schema` | `false` 禁止添加；`true` 提供键值添加器；schema 则作为「任意键 → 子 schema」映射编辑 |
| `items`（单 schema 或元组 `prefixItems`）、`minItems`/`maxItems`、`uniqueItems` | 数组编辑器（添加/删除/排序）；校验长度/唯一性 |
| `enum` / `const` | 下拉（枚举值 >7 用 select）；`const` 只读展示 |
| `oneOf` / `anyOf` | 分支选择器（按分支 `title`/类型生成），只渲染选中分支；校验按 anyOf/oneOf 语义 |
| `allOf` | 合并属性（对象）或依次校验；冲突时展示为交集字段 |
| `$ref`（本地 `$defs` / `definitions`） | 解析后递归渲染；循环引用在渲染层检测并报「不支持递归 schema」 |
| `if` / `then` / `else` | 条件字段：按当前值求 `if`，动态显示/隐藏并校验 `then`/`else` |
| `default`、`title`、`description`、`examples`、`deprecated` | 初始化默认值、标签、说明、placeholder |
| 字符串：`minLength`、`maxLength`、`pattern`、`format`(date/date-time/email/uri) | 长度/正则/格式提示与校验（日期/时间用原生控件） |
| 数字：`minimum`、`maximum`、`exclusiveMinimum`、`exclusiveMaximum`、`multipleOf` | 边界与步进校验 |
| `not`、`patternProperties`、`dependentRequired`、`dependentSchemas`、远程/动态 `$ref` | 无法静态可靠渲染的构造 → 该子树自动降级为 **JSON 文本域**（带 schema 说明），提交前用同一校验器校验并显示错误 |

**渲染与校验架构**

- 纯函数 `schemaToForm(schema, rootSchema)` → 虚拟表单树；`FormView` 维护
  `values`、`errors`（按 JSON Pointer 路径）、`touched`；字段 id 用稳定路径
  （`response.reviewers.0.name`），支持键盘与屏幕阅读器。
- 自写紧凑 JSON Schema 校验器（`validate(schema, value, root)`，递归 ~200 行）覆盖上表
  校验关键字，输出 `[{path, message}]`；表单提交前必须 `errors.length === 0`；**服务端
  仍按 SOPFlow 原有 `responseSchema` 校验**（客户端校验只是提前反馈，不是权威）。
- `formHint` 作为表单顶部说明文本展示（纯文本）；schema 本身从 `get_manual.current[]`
  的 `responseSchema` 取（现有工具，不改）。
- 表单值只在当前视图内存中保存；不写 `view-state`（防敏感数据持久化）；切换 tab/视图后
  丢弃未提交表单（P1 明确不做草稿保存）。
- 测试用 fixture schema 覆盖：嵌套对象+必填、数组对象、枚举、`oneOf`、`allOf`、本地
  `$ref`、条件 `if/then/else`、映射 `additionalProperties`、`null` 类型数组、数字/字符串
  边界、无法渲染构造的 JSON 文本域降级（§12）。

## 9. Ginno 侧改动范围

**P1：不改 Ginno 宿主代码**，仅：

- 本设计文档；
- （可选）`integrations/mcp/sopflow/README.md`：配置示例、权限 allow 片段、验证步骤
  （类似 launchboard 的接入说明）；
- （可选）回归夹具：把 SOPFlow MCP 作为第二个 MCP App 样例加入现有 packaged UI e2e
  或脚本冒烟（需要本机有 `sopflow-server` 二进制，可跳过）。

**Ginno 宿主已有能力的已知限制（写进用户文档）**：
- 应用入口在会话标签栏 `＋` 的只读入口（没有全局应用中心/独立页；RFC 未实现）；新工具 app-only，不会出现在聊天卡片或模型工具表；
- 刷新 = 重新调用入口工具（`show_workbench`），不重放写操作；
- 非 bypass 模式下应用调用受 `permissions.allow` 约束（`ask` 即 403）。

**P2 可选宿主增强（非本应用必需）**：`/api/mcp/call` 的 `ask` 决策回环到宿主确认卡
（让用户不必把写工具加入 allow）；应用中心 RFC 落地后 `sopflow-workbench` 直接出现。

## 10. 接入配置与验证

```jsonc
// ~/.ginno 配置的 mcpServers 段（设置 → MCP，保留已有条目）；单 key（用户拍板）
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
> 审批需要 `APPROVE/REJECT`（如 `business`/`product`/`admin`）；P1 单 key 固定一个
> Principal，换角色=改配置重载 MCP。**材料读取**需要与 HTTP 服务相同的材料存储配置
> （本地 artifacts 目录 / S3 相关 env 与 `SOPFLOW_HOME` / `SOPFLOW_DB`），否则
> `get_artifact` 只能读 SQLite 内联材料，文件类返回 `kind:"external"`/错误。

**权限 allow 建议（只读工具；新工具 + 现有只读）**：

```jsonc
"permissions": {
  "allow": [
    "mcp_sopflow_show_workbench(*)",
    "mcp_sopflow_list_instances(*)",
    "mcp_sopflow_my_reviews(*)",
    "mcp_sopflow_get_instance(*)",
    "mcp_sopflow_list_artifacts(*)",
    "mcp_sopflow_get_artifact(*)",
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
   核对现有工具条目与输出**未变**、新工具 `_meta`/`structuredContent`/错误、材料内容上限。
2. Ginno：MCP 设置加载 `sopflow` → 会话标签 `＋` 出现「SOPFlow 工作台」→ 打开首页 →
   打开实例详情（待办/材料/事件流）→ 审批表单（任意 schema）→ 宿主确认 → 成功刷新；
   关闭 bypass 且未 allow 时确认 403 提示；禁用 `resources`/断连时降级提示。
3. 现有行为回归：模型工具表不出现 6 个新工具；现有 13 个工具在聊天里的文本结果与渲染不变。

## 11. 失败态与降级表

| 情形 | 页面/用户看到 | 恢复 |
|---|---|---|
| SOPFlow 未构建/命令不存在 | Ginno MCP 设置里服务显示连接失败；无 SOPFlow 入口 | 构建 `make rust` 并重载 MCP |
| `SOPFLOW_API_KEY` 缺失/无效 | 新工具返回 `UNAUTHORIZED` 结构化错误；现有工具错误文本；页面错误条 | 修正 env 后重载 MCP 服务 |
| 密钥角色不足（无 VIEW/APPROVE） | `PERM_DENIED` / 现有工具错误文本；nextActions 已按角色裁剪 | 换有权限的 key 或由有权限者处理 |
| `SOPFLOW_DB` 不可写/锁冲突 | `INTERNAL`/错误文本 | 检查数据库路径/并发；页面可重试读 |
| MCP 服务未连接/断连 | 宿主卡片显示未连接；刷新失败提示 | 设置 → MCP 重连；页面「重新打开」 |
| 新工具结果 > 48 KiB | SOPFlow 侧截断 + `truncated`；若仍超 64 KiB Ginno 丢弃 `mcpApp` | 分页拉取；`show_workbench` 守卫保底 |
| 表单 schema 含无法渲染的构造 | 该子树显示 JSON 文本域 + 说明 | 按 schema 填 JSON；提交前校验；服务端权威校验 |
| 表单校验失败 | 字段级错误，不发起调用 | 修正后提交 |
| 材料 > 32 KiB 文本 / 图片超限 / 二进制 / 外链 | 元数据 + 「请在 SOPFlow 工作台查看」 | 去 SOPFlow Web 查看；P2 可加下载/深链 |
| 材料文件缺失/摘要不符 | `ARTIFACT_MISSING` / `INTERNAL` 错误条 | 检查存储配置（artifacts 目录/S3 env） |
| 页面加载超时/握手失败 | 页面显示连接失败提示 | 关闭重开标签；检查 Ginno 版本 |
| 权限策略 403 | 错误条带工具全名与 allow 指引 | 用户加 allow 或调整策略 |
| 宿主确认框取消 | 无状态变化，页面恢复可操作 | 用户重试 |
| 写操作返回 `expectedEpoch 与当前值不符`（现有工具文本错误） | 「节点已被他人更新」+ 自动重读最新详情（不重放写） | 用户按最新状态重试动作 |
| 写操作其他错误 | 显示服务端错误文本 + 自动重读状态 | 按提示处理 |
| 写操作超时 504 | 「结果未知，请刷新确认」（不自动重试） | 手动刷新详情核对 |
| 实例已结束/不存在 | 提示并返回首页 | —— |
| 页面 HTML 改版 | Ginno 记住的「永远允许」失效，重新确认 | 用户确认新版本 |
| 旧版 Ginno（无 MCP Apps） | 现有文本工具照常工作；新 app-only 工具不出现 | 升级 Ginno |

## 12. 测试清单（实现时按此补）

**SOPFlow Rust（`server/src/mcp/tests.rs` 或独立测试模块）**
- **增量回归（最高优先）**：现有 13 个工具的 `tools/list` JSON 与 `tools/call` 成功/失败
  输出与改造前 golden 逐字节一致；`initialize` 除新增 `resources` 能力与协议版本回显外
  不变；模型侧工具集合不变。
- `initialize`：capabilities 含 resources；protocolVersion 回显（2024-11-05 / 2025-06-18 /
  未知回落）。
- `resources/list` 返回 1 个 `ui://` 资源且 mimeType 正确；`resources/read` 返回内嵌
  HTML 且摘要稳定；未知 URI → -32602。
- `tools/list`：仅追加 6 个新条目；新工具 `_meta.ui.visibility == ["app"]`、
  `annotations.readOnlyHint == true`；`show_workbench` 带 `io.ginno/app`（version 1 /
  launch entry-read / title）；现有工具条目不带 `_meta`。
- `show_workbench`：角色/空库；快照 ≤48 KiB（构造大量实例触发截断并断言 `truncated` 与
  `hasMore`）；`content` 摘要不超长；`_meta.previewInstanceId` 存在；`inputSchema` 无必填。
- `list_instances`：与 HTTP `/api/v1/instances` 同参数同结果（filter=mine、搜索词 >200
  字拒绝、pageSize 越界拒绝、无 VIEW 角色 `PERM_DENIED`）。
- `my_reviews`：limit 边界 1..200、cursor 往返、byDeadline 排序、角色投影。
- `get_instance`：不存在 → NOT_FOUND；无权 → PERM_DENIED；含 nodes/artifacts 元数据。
- `list_artifacts`：只返回元数据、不含 `contentUrl`/外链 ref；无权 `PERM_DENIED`；空列表。
- `get_artifact`：文本 ≤32 KiB → `kind:"text"` 原文；>32 KiB → `too_large` 不读内容；
  PNG ≤24 KiB → `kind:"image"` dataUrl；二进制 → `binary`；外链/缺失 → `external`；
  `maxBytes` 超 32768 被夹到上限；坏 checksum → `INTERNAL`；跨实例无权 → `PERM_DENIED`。
- 新工具结构化错误带 `structuredContent.error.code`（新工具如 `get_artifact` 的
  NOT_FOUND 带 code；现有工具过期 expectedEpoch 仍只有文本错误，确认未变）。
- `get_manual` / `list_events` / `list_templates` / `get_template`：输出与改造前一致
  （无 structuredContent，无 `_meta`）。

**页面（自测/夹具）**
- JSON Schema 表单渲染 fixture：嵌套对象+必填、对象数组、枚举/const、`oneOf`/`anyOf`
  分支切换、`allOf`、本地 `$ref`、`if/then/else` 条件字段、`additionalProperties` 映射、
  类型数组 null、字符串/数字边界、`pattern`/`format`、`uniqueItems`；无法渲染构造降级
  JSON 文本域；校验错误路径与消息；提交前拦截。
- 材料视图：四种 kind 的渲染/提示；迟到响应丢弃；不发起外部请求。
- 桥客户端：初始化握手、viewId 子视图切换、view-state 往返、错误（新工具 structured /
  现有工具文本）解析、1.5s 无宿主应答提示。
- 回归：现有工具调用不带 `mcpApp` 时页面仍正常；聊天卡片渲染不变。

**Ginno 侧（宿主不改，验证适配）**
- 用现有 packaged UI 冒烟或手工脚本：加载 sopflow MCP → `tools-with-ui` 含
  `mcp_sopflow_show_workbench`（entry），且**不含**（模型侧）6 个新工具 →
  `GET /api/mcp/ui` 返回 HTML 且 appVersion 稳定 → entry 调用返回 `mcpApp`；
  `/api/mcp/call` 调 `approve_node` 走权限策略（allow/bypass 成功、ask 403）。
- 如新增 `integrations/mcp/sopflow/` 样例：mock SOPFlow MCP 服务（测试夹具）覆盖 entry-read、
  open-view、view-state、`structuredContent` 超 64 KiB 降级。
- 安全：页面无外部网络请求；错误消息不泄露数据库路径/密钥/材料外链；页面 HTML 变化使
  记住的授权失效。

**手工验收脚本（P1 完成定义）**
1. 打开首页看到 counts/待审/实例/模板，无模型请求；模型工具表里没有 6 个新工具。
2. 点实例进详情，看到当前待办与 nextActions、材料列表（文本可预览、大文件只显示元数据）、
   事件流。
3. 用角色有 APPROVE 的 key 审批：任意 JSON Schema 表单（含嵌套/数组/条件字段）校验 →
   弹宿主确认框 → 成功 → 状态更新。
4. 用无 APPROVE 的 key：按钮不可见/被拒（现有工具错误文本）。
5. 过期 epoch 提交 → 错误提示「节点已被更新」→ 自动重读最新详情。
6. 关掉网络/断连 → 错误可恢复，不崩不白屏。
7. 关闭 bypass 且未 allow 写工具 → 403 提示带 allow 指引。
8. 聊天里现有 13 个工具的文本结果、卡片渲染与改造前一致。

## 13. 里程碑拆分

**P1（MVP，一次交付；含用户拍板的 6 条决策）**
1. SOPFlow MCP 增量层：`initialize` resources + 版本回显、`resources/list/read`、
   6 个 app-only 读工具（`show_workbench`、`list_instances`、`my_reviews`、
   `get_instance`、`list_artifacts`、`get_artifact`）、新工具结构化结果与错误；
   **现有 13 工具与 `tools/list` 条目零改动**（golden 回归）。
2. `workbench.html`（跟随 Ginno 视觉）：
   - 首页（身份/KPI/我的待审/进行中实例/刷新）；
   - 实例详情（当前待办、nextActions、epoch/attemptNo、**任意 JSON Schema 表单**、
     **材料列表+预览**、事件流）→ 写操作走现有工具；
   - 模板列表/详情（只读，用户拍板进 P1）；
   - 错误/空态/主题/子视图/view-state/可访问性。
3. 现有工具写操作（`submit_event`/`check_result`/`approve_node`/`reject_node`）直接调用；
   失败一律重读状态；不重放写。
4. Ginno 接入文档（单 key 配置、权限 allow 片段）+ 测试（§12）+ 手工验收。

**P2**
- 发起实例（`create_instance` 表单，走同一 JSON Schema 渲染器）、材料下载/深链打开、
  待审按截止时间排序/分页增强、页面内搜索防抖；
- Ginno 宿主 `/api/mcp/call` 的 `ask` 回环确认；应用中心 RFC 落地后校验目录展示；
- 多 key 身份切换（若确有需求）；
- 材料 markdown 安全渲染、更多图片类型。

**P3**
- 模板导入/发布/版本对比（风险高，需额外确认）；
- 独立工作页 / 多应用切换（依赖 Ginno RFC）；
- 实时更新（SOPFlow WebSocket 桥，非 P1 边界）。

**永不做**
- 改现有 13 个工具的行为/元数据/输出；
- iframe 内直连 HTTP、注入密钥、外部 CDN、`eval`；
- Ginno 宿主按 `sopflow` 服务名分支；
- 自动重放写操作。

## 14. 已拍板决策（2026-12-27）

| # | 问题 | 决策 | 落地位置 |
|---|---|---|---|
| 1 | 入口工具是否对模型可见 | 只增量开发应用、不改现有应用行为：**6 个新工具全部 `visibility:["app"]`**，模型工具表与现有 13 工具零改动；现有工具继续被页面直接调用（默认 app+model 可见，不改元数据） | §3.4、§4、§6.1、§6.4 |
| 2 | SOPFlow 身份 | **单 key**：一把 `SOPFLOW_API_KEY` = 一个 Principal；P2 再议多 key | §4、§10 |
| 3 | UI 视觉 | **跟随 Ginno**（主题 token/暗亮/语义色/控件），保留 SOPFlow 术语与信息密度 | §5、§8 |
| 4 | 审批表单 | **P1 支持任意 JSON Schema 渲染**（结构化渲染 + 客户端校验；仅远程/动态 `$ref` 等不可静态解析构造降级 JSON 文本域） | §8.2 |
| 5 | 交付材料 | **放 P1**：新增 `list_artifacts` / `get_artifact`（app-only、只读）+ 详情页材料 tab + 文本/小图片预览，大文件/二进制/外链只回元数据 | §5、§6.2、§6.6、§8.1 |
| 6 | 模板浏览 | **进 P1**（`list_templates` / `get_template` 现有工具，只读） | §5、§13 |

**实现前无需再确认的设计假设**（如与预期不符请指出）：

1. Q1 的落地按「不改现有行为」理解为：不修改现有工具定义/输出/元数据，也不把新工具暴露
   给模型（app-only）；标签 `＋` 入口仍用 `show_workbench` 的 `entry-read` 声明。
2. 材料预览的 32 KiB 文本 / 24 KiB 图片上限是为满足 Ginno `structuredContent` 64 KiB
   硬上限（SOPFlow 侧 48 KiB 守卫）；超出部分不截断原文展示，只回元数据。
3. 「任意 JSON Schema」允许对无法静态解析的构造（远程 `$ref`、`$dynamicRef`、复杂
   `not`/`patternProperties`）自动降级为 JSON 文本域 + 客户端校验 + 服务端权威校验。
4. 写操作失败后不重放、一律重读最新状态（现有工具错误文本无错误码）。
5. 表单草稿不跨视图保存（不写 view-state），避免敏感数据落盘。
