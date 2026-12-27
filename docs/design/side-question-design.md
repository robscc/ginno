# 侧问（Side Question）设计

> 状态：v1 已实现（本地聊天界面 + 本地 runtime）。
> 参考：MiniMax Code 的 `/btw`——"Ask a side question from the latest committed
> session boundary while a long turn is still running — without interrupting or
> polluting the main conversation"。

## 1. 入口

| 项 | 决定 |
|---|---|
| 入口形态 | 输入框右下的**「侧问」切换按钮**（`data-testid="composer-btw-toggle"`，`aria-pressed`），不是 `/btw ` 前缀 |
| 可用条件 | **入口常驻**（非首页的本地会话）。只有正在压缩上下文、远程会话（含已交接）、只读会话（只读镜像 / 角色归档 / 身份失效）以及外部硬锁时置灰禁用；空闲、等待确认（parked）、运行中均可用 |
| 主回合空闲时 | 照常可用：快照取提问时刻已提交的会话历史（`main_turn_id` 为空 → 不截断）；空闲时 `_TURN_STOP` 残留的上一回合停止信号不取消本次侧问 |
| 拒绝口径 | 服务端 `side_question.gate` 只在 远程/渠道/只读会话（`stream.btw_unavailable`）、压缩中（`stream.busy_compacting`）、已有另一个侧问在进行（`stream.btw_busy`）时拒绝 |
| 侧问模式 | 开启后输入框出现紫色徽标条、placeholder 变为「顺便问一下…」；Enter 发侧问并自动退出模式 |
| 键盘 | Tab 聚焦切换按钮 + Enter/Space 开关；侧问模式下 **Esc 只退出侧问模式，不会停掉主回合**（这是与既有「运行中 Esc = 停止」最关键的分流） |
| 文案 | `chat.btw.*`（界面）与 `stream.btw_*`（服务端事件）中英齐全 |

**为什么选切换按钮而不是 `/btw ` 前缀**：前缀方案要求用户记住命令，且与既有
斜杠命令菜单、`@` 提及解析共用同一个首 token 解析层；切换按钮是显式状态，
在运行态输入框里一眼可见、可键盘操作、文案可解释，也不会误把侧问内容当成
斜杠命令。

### 与 steering 的关系（必须分清的两条通道）

主回合运行时，输入有两条互斥的通道：

| | **steer**（既有） | **侧问（btw）** |
|---|---|---|
| 目的 | 给**正在跑的主回合**追加指示 | 用户自己想**顺便知道**一件事 |
| 是否进入主回合模型上下文 | 是（下个 superstep 边界注入） | **否** |
| 上行帧 | `{type:"steer"}`（经 `useSteerQueue`） | `{type:"btw"}`（`engine/btwActions.ts` 直发） |
| 回执 | `steer.accepted/absorbed` | `btw.start/…/end` |
| 被拒后 | 可能 parked 到下一回合 | **绝不**park / 重放 |

实现上的保证：侧问模式下的 Enter 不走 `useComposerSend`（那里在运行态会
`enqueueSteer`），直接发 `btw` 帧；`btw.*` 事件只写 `btwStore`，不读写
steer 队列、消息 store、`busyBySessionRef`、`liveBySessionRef`。侧问进行中
steer 照常可用（e2e：`test_side_question_and_steering_do_not_interfere`）。

## 2. 分叉点

「最近一个已提交的会话边界」= 主回合开始时刻的 checkpoint 快照：

- `FileCheckpointer.aget_tuple(thread_id=<会话>)` 读最新 checkpoint 的
  `channel_values.messages`（只读、按值取出）；
- checkpoint 每个 superstep 提交一次，所以最新快照里已经含主回合**进行中**的
  消息；在**入口那条 `HumanMessage`（`id == 运行中 turn_id`）之前**截断；
- 找不到入口消息（入口尚未提交 / 续跑段）则取全部已提交历史——两种情况下都
  不含主回合自己的产出；
- 侧问请求 = `[侧问系统提示, *快照（去 SystemMessage）, 侧问问题]`。

模型与配置：使用会话当前模型对象（`session["model"]`，含思考强度等配置）与
会话的 service tier（`request_options`）。

## 3. 只读工具清单

| 工具 | 绑定 | 理由 |
|---|---|---|
| `read_file` | ✅ | 纯读取，持读锁，无副作用 |
| `glob_files` | ✅ | 纯枚举 |
| `grep_files` | ✅ | 纯搜索 |
| `write_file` / `edit_file` / `bash` | ❌ | 写 / 执行 |
| MCP、浏览器、web_search、渲染输出（render_widget 等）、ask_user、goal/workflow、子代理、委派、mods | ❌ | 外部副作用 / 交互 / 会改变会话状态 |

执行前每个调用仍过既有权限系统 `evaluate_tool_call`（persona `tools_allow`、
权限规则、PreToolUse hooks、mod 拦截），并**强制 `bypass=False`**：

- `allow` → 执行（`ToolNode`，结果经 `truncate_tool_content`）；
- `ask` / `deny` / 白名单之外（含模型幻觉出的工具名）→ 直接回
  `[blocked:<tool>] …` 的 ToolMessage，**不弹审批**；前端工具行标为 blocked。

## 4. 执行路径（为什么不走主引擎）

侧问跑一张独立的最小图 `agent → guard → tools → agent`（`side_question.py`
的 `_build_btw_graph`），用 `InMemorySaver` + 每次侧问独立的
`thread_id=<sid>::btw::<btw_id>`，**没有任何磁盘写入**。

不走 `dispatch_stream_graph` / `run_turn` 的原因：staged 引擎与全局注册表
（`_RUNNING_TURNS`、`_TURN_STOP`、遗言、停车登记、steer stash）深度耦合，第二个
图回合会改写主回合的这些登记项。侧问不占 turn lock、不进 `_TURN_TASKS`、不注册
`_RUNNING_TURNS`、不写 checkpoint / messages。

仍然用一张（内存）图而不是手写工具循环：`ToolNode` 必须在 langgraph 运行时内
执行。工具步数上限 8（`recursion_limit`），超出回 `stream.btw_step_limit`。

## 5. 事件

全部为**新增**事件，主回合的事件发射点（`api/stream/stages/`）零改动；
`tests/unit/test_event_contract.py` 的 i18n key 契约随新增 key 同步。

| 事件 | 载荷 | 说明 |
|---|---|---|
| `btw.start` | `btw_id, question, main_turn_id` | 已接受（广播；与本地乐观起始按 id 合并） |
| `btw.delta` | `btw_id, content` | 答案 token 增量 |
| `btw.tool` | `btw_id, id, name, args?, status` | `running / done / blocked / error` |
| `btw.end` | `btw_id, status, usage?, i18n_key?, message?, params?, question?` | `completed / stopped / error / rejected` |

入站帧：`{type:"btw", btw_id?, message}`、`{type:"btw.cancel", btw_id?}`。
所有事件不带 `turn_id`——侧问不是 turn。

前端注册表新增 4 个 handler（`handlers/17-btw.ts`），
`handleDispatch.test.ts` 的钉住清单与触达表已同步。

侧问回答在流式输出时隐藏引用协议，结束后用主对话的来源组件显示完整引用。网页使用明确的 HTTP(S) 地址，Wiki 使用路径或标题匹配。侧问没有自己的搜索编号表，不借用主回合的 `sN` 映射，不写主回合引用账本。

托盘的 `/api/badge.running` 在活跃主回合数上加上仍在运行的侧问数。同一会话两者并行时计 2，主回合先正常结束时侧问继续计 1。Dock 未读数、主回合并发锁和任务列表保持原有口径。

## 6. 持久化口径（v1）

**卡片只存在于当次界面会话的内存**（`btwStore`，按会话键控，最多保留 6 张已结束
卡片），刷新 / 应用重启后消失。服务端不落盘侧问的问答。

没有做「随会话回放但又不进模型历史」：那需要一条与 messages 通道并行的持久
通道（会话 jsonl 事件 + history 序列化 + 重连对账 + 删除/复制会话的级联），收益
（刷新后还能看到一次性的旁路问答）不足以抵消它对 checkpoint/history 链路的风险。
列为已知限制。

## 7. 并发与生命周期

| 场景 | 行为 |
|---|---|
| 同会话第二个侧问 | `stream.btw_busy` 拒绝；前端在进行中即禁用侧问发送键 |
| 主回合空闲 / 停在审批卡 | **可用**：`main_turn_id` 为空，快照取整份已提交历史；空闲时残留的 `_TURN_STOP` 信号不取消这次侧问 |
| 压缩进行中 | `stream.busy_compacting` 拒绝（压缩在改写状态） |
| 渠道 / 子代理 / 委托 / 远端会话 | `stream.btw_unavailable` 拒绝（这些链路的 `_run_stream` 入口不经过 `btw` 帧，行为不变） |
| 用户取消侧问 | `btw.cancel` → `btw.end{stopped, stream.btw_stopped}`；主回合不受影响 |
| 主回合被停止 | 侧问观察主回合的 `_TURN_STOP` 事件对象，随之取消 → `btw.end{stopped, stream.btw_main_stopped}` |
| 主回合正常结束 | 侧问继续答完（不丢一个快到的答案） |
| 侧问失败 | `btw.end{error}`，异常只回到卡片，绝不影响主回合 |

「不阻塞主回合」的保证：侧问是独立 task，唯一的共享点是事件循环与一次只读的
checkpoint 读（`aget_tuple`，在线程池里）。e2e 用对照跑证明主回合的事件序、
工具调用次数、模型请求次数与不发起侧问时一致。

## 8. 用量归账

`usage_store.record(source="btw", turn_id=<btw_id>, session_id=<会话>)`：
用量页可按来源区分，主回合的 turn 分组里没有侧问记录。`btw` 同时加入
`usage.NON_CONTEXT_SOURCES`——侧问的 prompt 不是本会话上下文，不能进上下文
圆环 / 压缩阈值的分子。侧问不发 `usage` 帧。

## 9. 范围外（保持行为不变）

- 渠道（企微 / 钉钉）直答与问答转发、子代理、委派、远端会话、A2A 入站；
- CLI `ginno exec`；
- 侧问的附件 / 图片 / `@` 提及 / 斜杠 skill；
- 侧问卡片持久化与回放（§6）。
