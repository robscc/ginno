# 会话订阅：合并进右上角入口

右上角的「关联会话」改为 **「订阅会话」**。面板只做一件事：管理本会话对其他会话的订阅。手动「添加关联」移除。 [交互原型](../../design-mocks/linked-session-subscription.html)

## 为什么移除手动关联

- 手动挂载已经会触发对方的回复提醒，它不是一个「安静的书签」。它和「回传进度」订阅是同一件事，只是没有回传方式、没有取消入口。
- 本机 284 个会话里只有 1 个用过手动挂载。
- 快捷打开和 `@会话` 的候选来源是关联列表。订阅后目标同样进入这个列表，所以不需要第二条添加路径。
- 派活关系来自 `assign_worker`，和面板无关，继续保留。

## 面板

- **列表每个目标占一行。** 已订阅的常驻；只派活、未订阅的目标在对方结束前可见，结束后不再占位。
- **回传方式和关系来源分开展示。** 第二行是「回传进度 · 派活 · 运行中 · main」。同一目标既被派活又订阅时两者都可见。此前关系优先级让「派活」盖住订阅，面板看不出已订阅。
- **行内操作**（悬停或键盘聚焦到行时出现）：停止、打开、取消订阅；未订阅的派活目标显示「订阅」。
- **「谁在派我或订阅我」** 默认折叠，只读。
- 底部搜索框常驻。选中结果后出现确认区：任务类可选回传方式，普通会话只有「回传进度」。确认区提示 **「回传会进入本对话，空闲时可自动续跑。」** 取消确认回到结果列表，不登记。
- 渠道会话不可订阅，搜索结果直接标明。
- 徽标 = 已订阅数。

| 回传方式 | 适用 | 收到什么 |
| --- | --- | --- |
| **回传进度**（默认） | 普通会话和可订阅的任务 | 对方有新进度或失败时，本会话收到节选或失败说明 |
| **任务结束时回传** | 有终态的任务 | 完成、失败或停止后回传一次，订阅随即结束 |

对方已经结束的任务选「结束时回传」时不登记，直接显示已有结果。

## 实现时一起修掉的问题

[关联投影](../../packages/runtime/src/ginno_runtime/session_links.py) · [订阅注册与迁移](../../packages/runtime/src/ginno_runtime/worker_bus/watch.py) · [回合收尾](../../packages/runtime/src/ginno_runtime/api/stream/stages/finalize.py)

| 现状 | 问题 | 处理 |
| --- | --- | --- |
| 「解除关联」只把目标放进隐藏列表，`subscribers` 不动；之后重新订阅也不取消隐藏 | 存在活跃但看不见的订阅 | 隐藏列表随挂载一起删除；面板列表直接反映 `subscribers` |
| 同一目标只显示一种关系，订阅优先级最低 | 已派活的会话被订阅后面板仍只显示「派活」 | 每行新增 `subscriptions`，与 `rel` 独立 |
| 对方一轮结束同时触发回复提醒、进度提示和注入消息 | 订阅方对同一事件收到三层提示 | 有订阅登记的 incoming 不再收 `linked.done`；派活方等无登记的照旧 |
| 每次打开面板和每个交互回合结束都全量扫描所有项目索引反查「谁挂了我」 | 随项目数和会话数线性增长 | 随手动挂载一起删除 |

## 接口与数据

- 新增 `POST /api/sessions/{id}/subscriptions`，参数 `target`、`want`（缺省 `digest`），内部复用 `watch_worker`。非 2xx 时错误体带 `ok: false` 与 `error`。
- 退订沿用 `DELETE /api/sessions/{id}/subscriptions/{target}`，digest 与 terminal 一并移除，不动派活关系。
- `GET /linked`：`members` = 订阅派生 + 动作戳；`incoming` = 我的 `subscribers` + `in_links`。每行带 `subscriptions: [{want, since}]`。 [会话接口](../../packages/runtime/src/ginno_runtime/api/sessions/relations.py)
- `POST/DELETE /linked`（手动挂载与解除）下线。启动任务里 `migrate_mounted_links` 把存量 `linked_user` 转成「回传进度」订阅并删除 `linked_user` / `linked_hidden`，先于订阅对账执行；目标订阅满员（8）时跳过并记日志。
- `@会话` / `@result` 的候选来源不变（仍是 `members`），迁移后的订阅方不会丢目标。

## 验收

- [x] 从右上角订阅普通会话和任务会话，列表立即显示回传方式；重复提交只保留一条登记。
- [x] 取消订阅后，登记与订阅方戳一起消失，目标不再回传。
- [x] 已派活的会话被订阅后，列表同时显示派活关系和回传方式。
- [x] 有订阅登记的 incoming 不再收 `linked.done`。
- [x] 存量手动挂载迁移为进度订阅，`linked_user` / `linked_hidden` 清除，幂等。

回归：`tests/unit/test_session_links.py`、`tests/api/test_session_subscriptions.py`、`tests/e2e/test_stream_lastwords.py`、浏览器级 `tests/e2e/test_packaged_ui_session_subscription.py`（搜索、确认、取消确认、订阅、行内取消、已结束任务直接出结果）。
