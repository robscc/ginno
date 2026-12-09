# Codex 模型的会话响应速度技术方案

> 状态：待评审 · 2026-12-10 · 基线 `a304df14`（Ginno v0.6.0 主线）

在本地聊天的模型按钮旁放一个闪电图标按钮。当前模型必须在所用连接上**明确保存了 Codex 标签**，才有资格显示这个入口。用户选择的速度作用于本会话下一条新消息，由运行时写入 `service_tier`。思考强度继续沿用 `thinking_effort` 和原来的模型菜单。

## 1. 界面与状态

- 输入框中只显示一个闪电图标。按钮无常驻文字、数值、徽标或下拉箭头。「跟随连接」使用普通色，选 Fast 或 Ultrafast 后高亮。悬停和键盘聚焦显示「响应速度 · 跟随连接」「响应速度 · Fast」或「响应速度 · Ultrafast」。
- 点击图标打开三档单选菜单。菜单保留文字和选中标记，提示「下条消息生效」与「可用性和费用由连接的服务商决定」。触屏点按使用同一个菜单。按钮有可访问名称「响应速度」，读屏可读取当前档位，支持键盘打开、方向键选择、Esc 关闭及焦点回到图标。
- 已有会话保存成功后更新图标状态。保存期间串行处理该会话的模型和速度操作，普通消息发送等这次保存返回。失败时恢复上次确认的档位并给出错误提示，输入草稿保留。正在运行的回合可以继续处理输入，例如回答审批。
- 首页与当前模型按钮用同一组生效模型和连接。首页选择随首条消息创建会话。已有会话使用服务器回读值，切换会话显示各自选择。改变 `(连接 ID, 完整模型 ID)` 时恢复「跟随连接」，同一模型调整思考强度时保留速度。
- 当前模型失去 Codex 标签、连接停用、切到不受支持的协议或远端执行时，卸载图标及菜单并将可提交的值归为「跟随连接」。如果焦点在速度控件里，关闭菜单并把焦点交回模型按钮或输入框。

| 菜单选项 | 会话保存值 | OpenAI 请求体 |
|---|---|---|
| 跟随连接（默认） | `follow`，历史会话缺省也读作 `follow` | 省略 `service_tier` |
| Fast | `priority` | `"service_tier": "priority"` |
| Ultrafast | `ultrafast` | `"service_tier": "ultrafast"` |

## 2. 能力判定

单个连接的 `model_tags[完整模型 ID].tag == "codex"` 是第一道门槛。后端复用 `codex_tag()`，前端读后端公开的模型能力表。以保存后的标签为准，自动推荐的标签在保存后生效。同名模型在两条连接上分别判断。

| 会话及连接 | 首版处理 |
|---|---|
| 本地普通聊天的 Codex 标签模型，OpenAI Responses | 显示可请求的档位。适用于 OpenAI 和接收 Responses 的网关。 |
| 本地普通聊天的 Codex 标签模型，OpenAI 兼容协议 | `service_tier` 走 Chat Completions 顶层字段，支持能接受该字段的网关。直连官方 Chat Completions 时 Ultrafast 灰显并提示使用 Responses。 |
| Anthropic 协议的 Codex 标签模型 | 使用连接默认速度。其 `speed` 参数在协议层另有含义。 |
| 普通标签模型、未有能力信息的模型、远端会话 | 使用连接默认速度，界面省略速度入口。 |

此处能力表表示 Ginno 能发出的档位。实际服务档位由网关、账号和服务商决定。Magpie 的 OpenAI Chat 与 Responses 路由均能读取 `service_tier`，网关 Key 可覆盖请求值，目标账号缺少 Ultrafast 时也可能回退到 Fast。菜单和提示始终表示**请求速度**。首版通过 Magpie 的 `tier_asked`、`tier_sent` 与 `tier_served` 验收，下游未报告的档位照实留空。直接连接如果拒绝档位，沿用本回合的错误展示，请求调整档位后可重新发送消息。

## 3. 会话 API 和存储

`SessionMeta` 新增可选 `service_tier`，沿用现有会话索引 JSON。`GET /api/providers` 可照现有 `model_thinking_efforts` 增加 `model_service_tiers`，按完整模型 ID 返回允许请求的值。使用同一后端能力函数生成菜单、校验写入与解析发送值。前端遇到旧服务端或模型能力缺省时隐藏图标。

### 创建和更新

- `POST /api/sessions` 接受可选 `service_tier`。首页选速度后，建会话请求携带解析出的目标 `provider` 和完整 `model`，与首页模型菜单使用同一绑定。服务器根据实际的会话种类和目标绑定校验，通过后与会话元数据同次落盘。
- `PATCH /api/sessions/{id}` 单独保存速度时，携带 `expected_provider` 和 `expected_model` 用于核对用户当时看到的模型。在现有会话元数据写入锁内核对当前绑定并落盘。绑定发生变化时返回 `409` 和 `session_model_changed`，发起端刷新会话。非法值、非 Codex 模型或当前不具备该档能力的请求返回 `422`，原值保留。`follow` 是显式清空加速的值。
- 单独换速度时，PATCH 的业务更新只有 `service_tier`，复用 `_session_meta_patch(..., touch=False)`，保留会话排序与当前模型实例。换模型时，在同一条模型 PATCH 内将速度恢复为 `follow`。复用连接配置更新后的会话归一化处理，在连接改绑、端点或协议变化及标签撤销时清除加速档位。已有历史会话和缺字段的旧客户端按 `follow` 读取。
- REST 返回服务端已保存的会话值。其他窗口复用 `session.model_changed` 的可选 `service_tier` 字段同步，速度单改用 `effective: "next_turn"`，以速度变更提示替代模型切换提示。旧事件没有这个字段时保留本地原值。新增字段进入 OpenAPI 和分发契约测试。

速度单改示例

```json
{
  "service_tier": "ultrafast",
  "expected_provider": "magpie-responses",
  "expected_model": "codex/gpt-6.2-sol"
}
```

## 4. 回合快照与请求构造

现有模型 getter 在每次 LLM 调用前读取当前模型实例，模型或思考强度热切可在同一回合的下一步生效。速度需要独立的回合边界。

1. 本地工作区的普通用户消息通过 `invoke` 接受检查后，在创建后台任务前抓取已保存档位和所选模型身份。`follow` 对应空快照。身份复用 `model_origin()` 的连接 ID、模型、有效地址、协议与标签指纹，只保存指纹和档位。
2. `_run_stream` 在 `AgentState` 的 `turn_service_tier` 通道写入快照，每次新回合都显式覆盖。定时、子代理、后台唤醒和遗言新建回合的输入使用空值。审批回复、同轮追加输入和从检查点重试沿用该回合已有快照。旧检查点缺字段时读取为空。
3. 主图在分类路由选出实际模型后进行最终校验。只有本回合的模型身份与实际执行模型相符、当前连接仍支持该档且模型仍有 Codex 标签，才为这次调用附加 `service_tier`。同轮切模型、分类器改派、失败回落到其他模型、标签撤销，均按实际模型走连接默认档位。同轮 LLM 重试重新校验能力，匹配时复用原速度。
4. 在调用参数里显式把档位交给 `ChatOpenAI`，保持 `reasoning_effort` 的现有构造。只修改当前调用的参数，辅助推理、压缩和标题等从各自入口走既有配置。请求日志按需记录模型 ID、请求档位和回合 ID，实际档位只采纳上游响应提供的字段。

例如 Sol 会话选择思考 `ultra` 和速度 Ultrafast，Ginno 发往 Responses 网关的相关字段为

```json
{
  "model": "codex/gpt-6.2-sol",
  "reasoning": { "effort": "ultra" },
  "service_tier": "ultrafast"
}
```

## 5. 代码落点

| 范围 | 落点 |
|---|---|
| 图标、提示与菜单 | 在 [Composer.tsx](../apps/web/src/components/chat/stream/Composer.tsx#L548) 的现有模型按钮后加入速度控件，文案进入 `chat` 语言字典。使用 [useModelPick.ts](../apps/web/src/components/chat/useModelPick.ts#L109) 的首页与会话模型解析。复用 [useComposerSend.ts](../apps/web/src/components/chat/stream/useComposerSend.ts#L319) 的创建及发送链路。 |
| 标签与会话配置 | [model_tags.py](../packages/runtime/src/ginno_runtime/model_tags.py#L13) 判定 Codex 标签。[api/config.py](../packages/runtime/src/ginno_runtime/api/config.py#L900) 输出可请求档位并归一化连接变更。[crud.py](../packages/runtime/src/ginno_runtime/api/sessions/crud.py#L213)、[meta.py](../packages/runtime/src/ginno_runtime/api/sessions/meta.py#L150) 和 [_base.py](../packages/runtime/src/ginno_runtime/api/sessions/_base.py#L134) 负责创建、更新、读取。 |
| 回合和请求 | [ws/invoke.py](../packages/runtime/src/ginno_runtime/api/stream/ws/invoke.py#L379) 抓取快照，[turn.py](../packages/runtime/src/ginno_runtime/api/stream/turn.py#L842) 注入 [AgentState](../packages/runtime/src/ginno_runtime/state.py#L12)，[graph.py](../packages/runtime/src/ginno_runtime/graph.py#L379) 按最终模型决定调用参数。[models.py](../packages/runtime/src/ginno_runtime/models.py#L823) 的两类 OpenAI 构造路径使用 SDK 的 `service_tier` 字段。 |
| 前端多窗口 | [sessions.ts](../apps/web/src/lib/api/sessions.ts#L241) 增加会话写入契约，[03-store-reload.ts](../apps/web/src/components/chat/engine/handlers/03-store-reload.ts#L51) 同步事件值。 |

关联说明与上游行为见 [思考强度设计](thinking-effort-design.md)、[模型热切设计](model-assignment-design.md) 及 [Magpie 路由服务档位](https://github.com/yetone/magpie/blob/v0.1.6047/docs/subsystems/gateway-routing.md#L737-L745)。

## 6. 验收

- [ ] **仅 Codex**。用两个显示名相同、标签不同的模型验证可见性。切到普通模型或远端后，图标、Tooltip、菜单和键盘焦点均移除。伪造 PATCH 时精确验证拒绝结果和旧值。
- [ ] **图标交互**。确认速度按钮只有一个闪电图标。悬停和键盘聚焦读到当前档位，Esc 关闭，窄窗和触屏能打开菜单。Fast 和 Ultrafast 高亮，菜单中准确标记已选项。
- [ ] **分别保存**。速度单改只发一次 PATCH，思考值保持原样。调思考档位时保留速度。换模型一次 PATCH 清除速度。切会话、保存失败和两窗口同时修改模型时，服务器值与界面一致。验证首页首条消息及旧会话缺省字段。
- [ ] **真实出站 JSON**。用本地假服务捕获 Responses 与 Chat Completions 请求。精确检查 Fast、Ultrafast、跟随连接和非 Codex 四类请求的字段和值。校验 `reasoning.effort` 或 `reasoning_effort` 与速度独立，直连官方 Chat 的 Ultrafast 被阻止。
- [ ] **保持回合边界**。在第一个 LLM 步骤用确定性屏障暂停，改速度后释放。验证本轮第二次请求沿用原档，下一条新消息使用新档。待答恢复、检查点重试、切换到另一个实际模型及后台新回合各有出站断言。
- [ ] **网关实测**。在测试连接上各发一条 Fast、Ultrafast 请求。对照 Magpie 的档位记录确认转发或降档行为，报告上游实际回报的档位。验证和合并按仓库的 `tsc`、Vitest、i18n、Ruff、相关运行时回归及打包浏览器门禁执行。
