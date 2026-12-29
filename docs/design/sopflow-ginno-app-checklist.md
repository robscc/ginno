# SOPFlow × Ginno MCP App · P1 开发清单

- 日期：2026-12-29
- 对应设计：`docs/design/sopflow-ginno-app-design.md`（v0.2，2026-12-27 已拍板 6 条决策）
- 范围：P1 实现清单（SOPFlow 仓库改动 + Ginno 接入文档/验收）；**Ginno 宿主代码不改**；
  现有 13 个 SOPFlow MCP 工具零改动（开工前后各跑一次 golden 对照）。
- 开发分支建议：
  - SOPFlow：`feat/mcp-app-workbench`（在 `~/workspace/sopflow-handbook` 的独立 worktree）
  - Ginno（仅接入文档）：`docs/sopflow-app-setup`

## 0. 准备

- [ ] SOPFlow：`git worktree add ../sopflow-mcp-app -b feat/mcp-app-workbench origin/main`
- [ ] 基线：`cargo test --locked --workspace`，`server/tests/mcp_stdio.rs` 全绿；记录现有 13 工具
      `tools/list` 与典型调用输出（作 golden 基准）
- [ ] 确认本机测试库/产物目录（`SOPFLOW_HOME`、`SOPFLOW_DB`）与 Ginno 要连的库一致
- [ ] 读一遍设计稿 §6 / §8（`docs/design/sopflow-ginno-app-design.md` v0.2）

---

## A. MCP 协议增量（`server/src/mcp/mod.rs`）

- [ ] `initialize`：`capabilities` 追加 `resources:{subscribe:false,listChanged:false}`；
      `protocolVersion` 回显（支持 `2024-11-05` / `2025-06-18`，未知回落 `2025-06-18`）；
      `serverInfo` 填版本
- [ ] 新增 `resources/list`：返回单个资源 `ui://sopflow/workbench.html`
      （`name/title/description/mimeType:"text/html;profile=mcp-app"`）
- [ ] 新增 `resources/read`：`uri == "ui://sopflow/workbench.html"` 时返回
      `contents:[{uri, mimeType, text: include_str!("workbench.html")}]`；未知 URI → `-32602`
- [ ] 方法分发：`notifications/initialized` 等通知不回包；未知方法保持现有 `-32601`
- [ ] `tools/call` 分出两条路径：现有 13 工具走原 `tool_result`（**不加 structuredContent /
      `_meta`**）；新工具走双通道（`content` + `structuredContent` +
      `_meta.previewInstanceId`，失败带 `structuredContent.error{code,message,details}`）
- [ ] 确认现有 13 工具的成功/失败输出与改造前逐字节一致

**验收**：stdin 管道发 `initialize` / `resources/list` / `resources/read` 返回正确；现有
`mcp_stdio.rs` 用例全绿。

---

## B. `tools.json` 追加 6 个应用专用工具

> 只在末尾追加；现有 13 个条目**一字不改**（提交前 `git diff` 核对）。

- [ ] `show_workbench`：空参数（`properties:{}`，`additionalProperties:false`，无 `required`
      项）；`readOnlyHint:true`；`_meta.ui = {resourceUri:"ui://sopflow/workbench.html",
      visibility:["app"]}`；`_meta["io.ginno/app"] = {version:1, id:"sopflow-workbench",
      title:"SOPFlow 工作台", launch:"entry-read", tools:[6 个新工具]}`
- [ ] `list_instances`：`filter`（all/started/pending/today/mine）、
      `status/deptId/initiator/templateId/nodeStatus/search/page/pageSize/dayStart/dayEnd`
- [ ] `my_reviews`：`limit/cursor/instanceId/byDeadline`
- [ ] `get_instance`：`instanceId`（必填）
- [ ] `list_artifacts`：`instanceId`（必填）
- [ ] `get_artifact`：`artifactId`（必填）、`maxBytes`（≤32768）
- [ ] 6 个都带 `annotations.readOnlyHint:true`、`_meta.ui`、`visibility:["app"]`；除
      `show_workbench` 外不写 `io.ginno/app`

**验收**：`tools/list` 仅多 6 条；新工具在 Ginno 里不进入模型工具表（`tools_with_ui` 只出现
`show_workbench` 作为 entry）。

---

## C. 新工具处理器（`server/src/mcp/tools.rs` + 可拆 `tools_workbench.rs`）

- [ ] **分发改造**：`call(state, key, name, args)` 里识别 6 个新工具；注意 `read()` 目前只拿
      `conn`，`get_artifact` 需要 `state.config`/`Store::from_env`，把 `state` 传进去或单开分支
- [ ] **`show_workbench`**：组合三块数据——`runtime_store::instance_directory`
      （counts + running/recent）、`instance_views` 的 `my_reviews`、模板列表（复用现有
      `list_templates` 查询逻辑）→ 快照
      `{generatedAt, me, counts, reviews, instances, templates, truncated}`，固定排序（待审按
      deadline、实例 updatedAt 降序、模板按名称）
- [ ] **`show_workbench` 尺寸守卫**：序列化 ≤48 KiB；超限按
      `templates.items → instances.items → reviews.items` 截短并置 `truncated`/`hasMore`；
      仍超则空列表 + counts
- [ ] **`list_instances`**：复用 `instance_api.rs::list_instances` 同逻辑（`DirectoryFilter`、
      `InstanceFilter`、`instance_directory` + `instance_created_view`）；校验：search ≤200 字、
      page ≥1、pageSize 1..100、dayStart/dayEnd RFC3339
- [ ] **`my_reviews`**：复用 `instance_views` 的 my_reviews；limit 1..200、cursor 往返、
      byDeadline
- [ ] **`get_instance`**：复用 `instance_views::instance_view(conn, principal, instance, true)`；
      不存在 → `NOT_FOUND`，无权 → `PERM_DENIED`
- [ ] **`list_artifacts`**：复用 `artifacts::list`；每条输出
      `{artifactId,nodeKey?,attemptNo?,type,name?,storageType,sizeBytes,checksum?,specRef?,structCheckResult?,createdBy?,createdAt?,hasContent}`；
      **去掉 `contentUrl`、ref、外链/签名 URL**
- [ ] **`get_artifact`**：
  - `artifacts::metadata` + `require_artifact_view`
  - `sizeBytes > maxBytes(≤32768)` → 不读内容，`kind:"too_large"`
  - 读取用 `artifacts::load_content(limit=min(config.max_artifact_bytes, maxBytes))`
  - UTF-8 文本 → `kind:"text"`；≤24 KiB 且 PNG/JPEG/GIF/WebP magic → `kind:"image"` +
    `dataUrl`（超 48 KiB 守卫降级 `too_large`）；其余 → `kind:"binary"`；外链/读不到 →
    `kind:"external"`（不带 ref）
  - 坏 checksum → `INTERNAL`
- [ ] **新工具统一信封**：`content` 简短摘要 + `structuredContent` +
      `_meta.previewInstanceId="sopflow"`；错误 `isError:true` +
      `structuredContent.error{code,message,details}`（`code = error::Code::name()`）
- [ ] 6 个工具都走 `authenticate(conn, &state.config, key)` + `VIEW` 能力校验

**验收**：每个工具单测覆盖正常/参数非法/无权限/不存在；快照/内容体积守卫有可触发的用例。

---

## D. `server/src/mcp/workbench.html`（新单文件，内嵌）

- [ ] **骨架**：内联 CSS/JS（无外部 URL/字体/CDN），`data-theme` 暗亮跟随
      `hostContext.theme`；颜色/圆角/控件取 Ginno `docs/design/ui-style.md` 语义 token；中文文案
- [ ] **桥客户端**：
  - `ui/initialize`（`protocolVersion:"2025-11-21"`）→ `ui/notifications/initialized`
  - 接收 `ui/notifications/tool-result`（含 `_meta["io.ginno/viewId"]` 切子视图）
  - `tools/call` 串行队列；结果规整
    `structuredContent ?? structured ?? JSON.parse(content[0].text)`；错误两条路径
    （`structuredContent.error` / 文本 `{error}`）
  - 监听 `host-context-changed`、`io.ginno/restore-view-state`；发 `io.ginno/view-state`
    （≤2048 字符）、`io.ginno/open-view`
  - 1.5s 无宿主应答 → 显示「请在 Ginno 中打开此应用」
- [ ] **首页视图**：身份/角色、4 个 KPI、我的待审列表、进行中实例列表、刷新、分页/查看全部
- [ ] **实例详情视图**（`instance:<id>`）：
  - header 用 `get_instance`；待办卡用 `get_manual`（current/nextActions/epoch/attemptNo）
  - 动作按钮：按 `nextActions` 生成；`submit_event` / `check_result` / `approve_node` /
    `reject_node` 参数组装（`expectedEpoch`/`attemptNo` 原样带回）；`responseSchema` 表单
  - 写操作：客户端 schema 校验 → 宿主确认框 → 调用 → 成功/失败都重读状态；错误文本含
    `expectedEpoch` → 提示「节点已被更新」；**不重放写操作**
- [ ] **JSON Schema 渲染器 + 校验器**（设计稿 §8.2 全部条目）：
  - 递归 object/array/string/number/integer/boolean/null/类型数组、`properties`+`required`、
    `additionalProperties`、`items`/`prefixItems`/`minItems`/`maxItems`/`uniqueItems`、
    `enum`/`const`、`oneOf`/`anyOf`/`allOf`、本地 `$ref`、`if/then/else`、
    `default/title/description`、字符串/数字校验关键字、`format`(date/date-time/email/uri)
  - 不可静态解析（远程/动态 `$ref`、复杂 `not`/`patternProperties` 等）→ 子树降级 JSON
    文本域 + 校验
  - `validate()` 输出 `[{path,message}]`，提交前拦截；服务端仍权威
  - `formHint` 作为顶部说明文本
- [ ] **材料 tab**：`list_artifacts` 列表（名称/type/大小/时间/节点）；点击 `get_artifact`：
      text → `<pre>` 纯文本、image → `<img src=data:image/...>`、too_large/binary/external →
      元数据 + 提示；迟到响应丢弃
- [ ] **模板视图**：`list_templates` 列表 + `get_template` 详情（只读）
- [ ] **事件流**：`list_events`（按需分页）
- [ ] **状态与安全**：空态/加载/错误条/`role="alert"`；全部字符串 `textContent`；`data:`
      前缀白名单；不写表单草稿到 view-state；不自动轮询
- [ ] **可访问性**：button 化、label 关联、键盘可达、`prefers-reduced-motion`

**验收**：单文件 ≤120 KB；Ginno 标签 `＋` 能打开首页并完整走通「待办 → 任意 schema 表单 →
审批 → 刷新」「材料预览」。

---

## E. 测试（`server/tests/mcp_stdio.rs` 扩展 + 页面夹具）

- [ ] **增量回归（最高优先）**：现有 13 工具 `tools/list` 条目、`tools/call` 成功/失败输出与
      基线逐字节一致；`initialize` 除 resources/协议版本外不变；模型工具集合不变
- [ ] `initialize` / `resources/list` / `resources/read` / 未知 URI `-32602`
- [ ] `tools/list`：仅追加 6 条；新工具 `_meta.ui.visibility==["app"]`、`readOnlyHint==true`；
      `show_workbench` 带 `io.ginno/app`；现有工具不带 `_meta`
- [ ] 新工具：正常/空库/参数边界/无 VIEW 角色 `PERM_DENIED`/不存在 `NOT_FOUND`
- [ ] `show_workbench` 截断（≥48 KiB 构造）、`content` 摘要长度、`_meta.previewInstanceId`
- [ ] `get_artifact` 五种 kind + `maxBytes` 夹限 + 坏 checksum + 跨实例无权 + 不泄露
      `contentUrl`/ref
- [ ] 新工具结构化错误 `code`；现有工具过期 `expectedEpoch` 仍只有文本错误（未变）
- [ ] 页面夹具：用 node 脚本从 `workbench.html` 抽取内联脚本（或把纯函数放独立源文件拼进
      HTML）跑 JSON Schema fixture（嵌套对象+必填、数组对象、枚举、`oneOf`/`allOf`、`$ref`、
      条件字段、映射、类型数组、边界、降级 JSON 文本域）与响应规整/错误解析
- [ ] 命令：`cargo fmt --all -- --check`、`cargo check --locked --workspace`、
      `cargo clippy --locked --workspace --all-targets -- -D warnings`、
      `cargo test --locked --workspace`
- [ ] 可选：`scripts/test-native.sh` 加冒烟步骤（若环境有 Chrome）

---

## F. Ginno 侧接入与文档（不改宿主代码）

- [ ] 在 Ginno 仓库新增 `integrations/mcp/sopflow/README.md`：`mcpServers.sopflow` 配置示例
      （`command`/`args:["mcp"]`/`env` 含 `SOPFLOW_DB`、`SOPFLOW_HOME`、`SOPFLOW_SPECS_DIR`、
      `SOPFLOW_API_KEY`、材料存储 env）、`permissions.allow` 只读片段、验证步骤
- [ ] 确认材料环境变量名与 HTTP 服务一致（读 `config.rs` 后写进 README）
- [ ] （可选）Ginno 侧 mock SOPFlow MCP 夹具：entry-read / open-view / view-state / 超 64 KiB
      降级
- [ ] 更新设计稿状态（v0.2 → 已实现）与 CHANGELOG（两边仓库按各自规范）

---

## G. 手工验收（P1 完成定义）

- [ ] 1. 标签 `＋` 打开首页：counts/待审/实例/模板正确；模型工具表无 6 个新工具
- [ ] 2. 实例详情：当前待办/nextActions/事件流/材料（文本可预览、大文件只显示元数据）
- [ ] 3. 有 APPROVE 角色 key：任意 JSON Schema 表单校验 → 宿主确认框 → 审批成功 → 状态更新
- [ ] 4. 无 APPROVE 角色 key：按钮不可见 / 被拒（现有工具错误文本）
- [ ] 5. 过期 epoch 提交 → 提示「节点已被更新」→ 自动重读
- [ ] 6. 断连/网络错误 → 错误可恢复，不白屏
- [ ] 7. 关闭 bypass 且未 allow 写工具 → 403 提示带 allow 指引
- [ ] 8. 聊天里现有 13 工具文本结果/卡片渲染与改造前一致

---

## 依赖顺序与风险

| 顺序 | 原因 |
|---|---|
| A → B → C → E（服务端） → D → E（页面） → F → G | 先把 MCP 契约与 golden 回归钉死，再做页面 |

| 风险 | 缓解 |
|---|---|
| 48 KiB / 64 KiB 体积 | 统一 `size_guard` helper；测试构造超限数据 |
| 改到现有工具行为 | A/E 第一条 golden 回归；`git diff` 核对 tools.json 只追加 |
| `get_artifact` 存储 env 不一致 | README 写明 env；失败降级 `external`/错误提示 |
| JSON Schema 渲染器膨胀 | 单文件 ≤120 KB 预算；schema 逻辑独立模块 + fixture 测试；不支持构造走 JSON 文本域 |
| 非 bypass 下 `ask` 被 403 | 文档写清 allow 规则/默认 bypass；不为此改 Ginno 宿主 |
