# design-mocks — 交互原型索引

仓库里的可交互 HTML 原型 / 设计稿。**每个功能只留最终稿**（迭代中间版本不提交，成熟后直接覆盖）；
新增原型请在这里补一行，并尽量在对应的 `docs/` 设计文档里链上它。

| 文件 | 说明 | 关联文档 / 代码 |
|---|---|---|
| [browser-tab-session.html](browser-tab-session.html) | 点击网页标签的会话按钮或彩色圆点直达所属会话 | [BrowserPanel](../apps/web/src/components/right/BrowserPanel.tsx) |
| [model-config-delete.html](model-config-delete.html) | 模型配置行内删除确认，含默认切换、编辑中取消、引用拦截和失败重试 | [模型配置](../docs/design/multi-provider-model-config.md) · [配置卡](../apps/web/src/components/settings/ModelConfigCard.tsx) |
| [question-composer.html](question-composer.html) | 单题与多题输入框。单题直答，多题可逐题填写、回看修改、核对后提交 | [走查与设计建议](../docs/design/ui-ux-review-2026-12-29.html#s1) · [答复语义](../docs/steering-design.md) |
| [dingdocs.html](dingdocs.html) | 钉钉文档工作台、纯正文、版本对比、关注和顺丰网页试载 | [方案 A](../docs/design/dingdocs-dws-mcp-app.md) · [内嵌验证](dingdocs-probe/README.md) · [正式应用](../integrations/mcp/dingdocs/README.md) |
| `agent-studio.html` | 智能体设置 / 智能体工作室（V6 终稿，v1–v5 迭代稿已删） | — |
| `agent-team-design.html` | AgentTeam 模式原型（实体化 Agent + 团队协作，三视图） | `docs/agent-team-design.md` |
| `c-plus-agent-chips.html` | C+ 方向：Chip 增强 + 消息归属 | — |
| `chat-process-folding.html` | 执行过程自动折叠 | `docs/design/chat-process-folding.md` |
| `delegated-chat-autopilot-reports.html` | 全自动代聊与会话回报（含 `#flow` 数据流） | `docs/design/delegated-chat-autopilot-reports.md`、`docs/design/delegated-chat-feedback-dataflow.md` |
| `floating-chat-design.html` | 悬浮速聊窗（方案 B，已拍板） | `docs/floating-window-design.md` |
| `instincts-prototype.html` | Instincts 本能规则沉淀 | `docs/instincts-design.md` |
| `linked-session-subscription.html` | 会话订阅原型 | — |
| `markdown-image-demo.html` | 会话 Markdown 图片渲染示例 | — |
| `mcp-apps-interaction.html` | MCP Apps 交互动画（数据流时序） | `docs/mcp-apps-design.md` |
| `mcp-apps-session-tabs.html` | MCP Apps 应用中心 / 会话标签工作台原型 | `docs/design/mcp-apps-workbench-product.md` |
| `mention-menu-prototype.html` | @ Mention 菜单减负 | `docs/design/mention-menu-limits-design.md` |
| `model-tags.html` | 模型标签 | `docs/design/model-tags-design.md` |
| `project-redesign-diff-on-current-ui.html` | 项目重设计：基于现有 UI 的逐区改造 | `docs/design/project-workspace-redesign.md` |
| `project-redesign-ue-autoplay.html` | 项目重设计：UE 自动演示 | `docs/design/project-workspace-redesign.md` |
| `project-redesign-ue-walkthrough.html` | 项目重设计：UE 手动交互版 | `docs/design/project-workspace-redesign.md` |
| `responses-reasoning-summary.html` | Responses 思考摘要 | — |
| `session-delegated-chat.html` | 会话代聊 | — |
| `session-label-icon-preview.html` | 会话标签 / 图标 UI 预览 | `apps/web/src/components/shell/sessionTagIcons.tsx`、`SessionTagsPanel.tsx` |
| `tray-panel-optimized.html` | 托盘面板优化方案（默认） | `crates/tray-panel-helper/src/panel/theme.rs` |
| `tray-panel-optimized-light.html` | 托盘面板白色主题 | 同上 |
| `tray-panel-optimized-pixel.html` | 托盘面板像素主题 | 同上 |
| `tray-panel-usage-rune.png` | 托盘用量页（rune 图表）截图参考 | — |
| `voice-input.html` | 语音输入三套交互原型 | `docs/design/voice-input.md` |
