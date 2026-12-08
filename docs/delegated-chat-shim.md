# Ginno 代聊窗口 · shim adapter 开发手册

协议 v1 · 2026-12-04 · 面向负责外部聊天工具接入的工程师

Ginno 给你一条绑定好的外部会话和一段已获准的正文。你的 shim 要把它准确发出，告诉 Ginno 实际发生了什么，并把对方后续发言原样带回来。文末链接到仓库内的 Python 3 标准库参考实现，可在开发机独立启动。Ginno runtime 的 `ShimPool` 实现下述 v1 标准输入输出协议。

配套文档：[代聊窗口技术方案](design/delegated-chat-window.md) · [钉钉 dws shim 开发手册](dingtalk-dws-shim.md)。

## 1. 开始之前先定职责

| shim 实现 | Ginno runtime 实现 |
|---|---|
| 连接具体工具，管理该端认证，解析收件账号和会话，持久化入站事件并转换成统一格式 | 展示联系人供人确认，绑定委托，管理目标、口吻、私下指导和本地工具授权 |
| 尽早报告每条正式来信，可选报告「正在输入」。标明对方、本人或本次代发回声 | 发起本地 turn，运行中 steering，收尾时 append，综合尚未答复的整批来信 |
| 按指定绑定、精确正文和 `send_key` 投递，回送接受、明确未接受或未知的结果 | 生成与审核草稿、静默等待、接管、选择何时提交、处理中断与恢复 |

例如王宁连续发三句话，shim 应交付三条有各自 ID 的事件。提前在 shim 拼接消息或等待对方说完，会让 Ginno 错过在运行中的本地回合吸收更正的机会。一次外发可能覆盖三条甚至更多来信，shim 完全按 Ginno 提交的那一条正文发送。

## 2. 怎样被 Ginno 启动

通过 Git 安装的插件遵循[代聊连接器插件 v1](delegated-connectors.md)。本节中的手配启动方式继续可用。

首版使用**本地子进程 + 双向标准输入输出**。宿主启动时从 `$GINNO_HOME/delegated-chat-shims.json` 读取配置。默认位置是 `~/.ginno/delegated-chat-shims.json`。配置文件缺失或 `instances` 为空数组时，宿主跳过手配绑定。修改此文件后需重新启动宿主。

`instance_id` 在配置中必须唯一，`command` 使用可执行程序的绝对路径，`args` 为字符串数组。宿主逐项传递参数并直接执行程序，不经 shell。只配置自己信任的本机程序。

宿主会向 shim 传入当前 Runtime 解析后的 `GINNO_HOME`。并行运行的后端各用自己的数据目录和端口。每个 shim 的游标与投递台账放在所属数据目录内，也可通过启动参数指定独立的台账路径。同一个数据目录只允许一个 Runtime 启动。dev-swap 预检使用空的临时目录，正式切换与回滚则复用主实例的数据目录和已保存的投递记录。

```json
{
  "instances": [
    {
      "instance_id": "demo-local",
      "command": "/usr/bin/python3",
      "args": ["/path/to/mock_shim.py", "--db", "/path/to/shim-demo.sqlite3"]
    }
  ]
}
```

把示例中的命令和路径改为本机绝对路径。重启后在普通本地会话点击「委托代聊」，可选择示例账号和联系人「王宁」。核对首句并明确点击「启动」，mock 才会把已接受的正文写到它自己的 SQLite `mock_remote` 表。此示例可用于核对次数、正文及回放。接入真实钉钉或其他渠道时，由渠道 adapter 实现认证、订阅与投递。

- stdin 接收宿主请求，stdout 只写 UTF-8 JSON Lines，每个对象单独一行且立即 flush。正文中的换行作为 JSON 字符串转义。Ginno 将子进程的 stderr 重定向到空设备。需要排障时，由 shim 自行记录脱敏的请求 ID、错误码和耗时。
- 每个进程连接先协商版本。请求 `id` 在一次连接内唯一，用来配对响应。子进程意外退出后，宿主重启并重新握手，调用方根据持久游标恢复订阅。请求 ID 可以更换，业务发送键跨重启保持稳定。
- 样例帧上限为 256 KiB，包含末尾换行。开发首版只传文本和短元数据。并发实现使用单一 stdout 写入队列，避免响应和事件相互插入字节。同一绑定按游标顺序交付。
- 登录材料保存在 shim 侧适用的凭据存储中。窗口只获得显示标签及不透明引用。stdin 收到 EOF 表示宿主要关闭当前连接。停止接收新任务，保留已经落盘的事件与模糊回执，供下次查询或重放。

**第一帧。** 下例前一行由宿主写入，后一行由 shim 返回。下文用 `g1` 这类短 ID 示意请求关联。

```jsonl
{"type":"request","id":"g1","method":"hello","params":{"versions":[1]}}
{"type":"response","id":"g1","ok":true,"result":{"version":1,"capabilities":{"typing":true,"replay":true,"send_lookup":true,"send_idempotency":true,"self_events":true}}}
```

共同版本为空时回 `INCOMPATIBLE_VERSION`。运行时按能力声明选择路径。`typing` 表示有真实输入提示。`replay` 表示能补齐声明范围内的中断缺口。`send_lookup` 表示能按键核对。`send_idempotency` 表示**上游实际发送效果**支持按键去重。`self_events` 表示能报告本账号发言、至少对可见回声做标记。能力缺失可以明确设为 `false`。上线前头一次联调就要测试这些声明。

需要逐条确认的渠道可声明 `requires_confirmation=true`。宿主核验用户已确认的绑定和正文后，将当时的连续收件游标作为 `send.submit.params.approved_cursor`。支持该能力的 shim 在收到外发请求时复核游标和收件状态。绑定可额外声明 `auto_reply_cursor=true`，允许用户为委托选择「首条确认，后续自动回复」。自动回复使用 `send.submit.params.auto_reply_cursor`，首条和人工确认的发送继续使用 `approved_cursor`。两个字段互斥。支持自动回复的 shim 在写入前复核绑定、最新游标和连续 ACK。自动投递未知时只按 `send_key` 查询结果。

支持从渠道发现单聊的 shim 可声明 `contact_discovery=true`，并实现下面的 `contacts.list` 和 `contacts.bind`。未声明该能力的 shim 继续使用预配置绑定。需要用户在浏览器重新授权的渠道可声明 `contact_authorization=true`，并实现 `contacts.authorize`。该请求只在用户主动点击授权时发给返回 `AUTH_REQUIRED` 的适配器。

## 3. v1 命令表

| 宿主方法 | 输入 `params` | 成功响应 `result` 与行为 |
|---|---|---|
| `hello` | `versions` 整数数组 | 选定 `version`，返回 `capabilities`。 |
| `bindings.list` | `{}` | `bindings[]`，每项有 `binding_ref`、`account_label`、`peer_label`。重名仍是两条不同绑定。 |
| `contacts.list` | `query` 字符串，最多 80 字符，空串取最近单聊 | `contacts[]`，最多 20 项。每项返回临时 `contact_ref`、`account_label`、`peer_label` 和可选显示字段 `detail`。`cached=true` 表示完整查询的缓存候选，绑定时仍需在线核验。 |
| `contacts.bind` | `contact_ref` | 用户选定后核对单聊并返回 `binding`，字段同 `bindings.list` 的一项。成功后该稳定绑定应出现在 `bindings.list`。 |
| `contacts.authorize` | `{}` | 打开当前账号的官方授权页。用户完成后确认账号仍相同，再返回 `{ "authorized": true }`。凭据保存在适配器侧。 |
| `sync.head` | `binding_ref` | `cursor` 为当前持久流的末尾。空流为 `0`。首次交办用此值确定观察起点。 |
| `sync.open` | `binding_ref, after` | 返回捕获的 `head`，然后重放 `(after, head]`，发送 `sync.ready`，再推送新事件。`after` 是排他游标。 |
| `sync.ack` | `binding_ref, cursor` | 返回 `acked`。宿主已持久化截至此游标的连续事件。重复 ACK 幂等。 |
| `send.submit` | `binding_ref, send_key, text` | 返回 `state` 与可用的 `remote_id`，同一键只对应同一绑定与精确正文。 |
| `send.lookup` | `binding_ref, send_key` | 返回同样的结果结构。只有 `send_lookup=true` 才要求实现。没有记录、也无法证明上游未接受时返回 `unknown`。 |

联系人候选属于返回它的 shim 实例。展示名称、工号和最近聊天时间供用户辨认。`contacts.bind` 使用临时引用，过期时返回 `CONTACT_EXPIRED`，无法核对单聊时返回 `CONTACT_UNVERIFIED`。两个联系人方法只查询或保存绑定，委托仍由宿主单独创建。

`binding_ref` 在**同一实例的同一外部账号与会话**上稳定，身份切换后不得把旧引用重用给新账号。宿主以 `(instance_id, binding_ref)` 定位，并在接收事件、提交和核对时检查同一绑定。显示名称和头像只供人辨认。

未知方法回 `UNSUPPORTED`。输入不合法回 `INVALID_ARGUMENT`。绑定不存在回 `UNKNOWN_BINDING`。需要重新授权回 `AUTH_REQUIRED`。错误帧如下所示。

```jsonl
{"type":"response","id":"g8","ok":false,"error":{"code":"KEY_CONFLICT","message":"该发送键已绑定其他正文"}}
```

`ok` 描述协议请求是否成功处理。发送结果由 `result.state` 单独表达。如果已经调用过上游、执行结果不确定，返回 `ok=true, state=unknown`。在请求超时、管道断开或进程崩溃时，即使完全没有响应，宿主也按 `unknown` 处理。

## 4. 把一条真实来信交给 Ginno

1. 从渠道得到原始事件，解析稳定的来源 ID、会话、作者和正文。把实际换行、空格和措辞保留在 `text`。消息顺序有来源序号时，可附 `data.source_order`。平台时间可附 `data.occurred_at`，供展示和核查。
2. 在 shim 的同一事务中以稳定来源 ID 去重，并为新的**持久事件**分配该绑定的下一个连续整数 `cursor`。存好后再向 stdout 发布。多次投递同一事件必须复用 `event_id` 与 `cursor`。相同正文可以是两条真实消息，不能据此合并。若平台提供独立编辑事件，可保留新事件 ID 并关联原消息。首版未约定的编辑类型应与宿主另行协商。
3. 宿主按 `(instance_id, binding_ref, event_id)` 去重。先持久化事件并推进连续游标，再发 `sync.ack`，最后调度本地 turn。ACK 表示入库，和回复生成、发送状态分别计算。

下面是同一会话的三种推送。typing 是临时状态，不分配持久游标，不触发模型。`sync.ready` 标示主机可以结束本次补读。

```jsonl
{"type":"event","name":"message","binding_ref":"demo:chat-01","cursor":1,"event_id":"in:101","data":{"author":"peer","text":"周五评审几点？"}}
{"type":"event","name":"typing","binding_ref":"demo:chat-01","data":{"active":true,"ttl_ms":6000}}
{"type":"event","name":"sync.ready","binding_ref":"demo:chat-01","data":{"through":1}}
```

| `message.data.author` | 识别依据和宿主用法 |
|---|---|
| `peer` | 对方发言。驱动本次委托的 steering 或 append。 |
| `self_manual` | 可辨认的本人手动发言。宿主接管并撤销尚可撤回的草稿。 |
| `self_echo` | 可用 `send_key` 或 `remote_id` 对应已提交的代发。与出站记录归并，不启动回合。 |
| `self_unknown` | 知道来自本人账号，但无法可靠区分手动或代发。宿主暂停外发，保留记录供核对。 |

平台没有输入状态时，声明 `typing=false`，及时转发已送达正文即可。看见 typing 只能报告开始、持续、停止和 TTL。未提交的文字不从状态提示推断。shim 自身失联时也不伪造「已停止输入」。

## 5. 发送、回执和最容易踩到的重发问题

```jsonl
{"type":"request","id":"g10","method":"send.submit","params":{"binding_ref":"demo:chat-01","send_key":"delivery-7","text":"服务端评审周五 16:00 开始，在竹厅。"}}
{"type":"response","id":"g10","ok":true,"result":{"state":"accepted","remote_id":"r-88"}}
{"type":"event","name":"send.receipt","binding_ref":"demo:chat-01","cursor":2,"event_id":"ack:r-88","data":{"send_key":"delivery-7","state":"accepted","remote_id":"r-88"}}
```

- `accepted` 表示上游明确接受这条消息。同步响应和稍后的回执可以同时出现，宿主按键和状态归并。下游明确给出送达或已读之前，界面最多显示「已发送」。迟到的 `unknown` 不应覆盖既有的 `accepted`。
- `failed_before_accept` 只用于能够证明没有产生发送效果的情况，例如在调用上游前就发现绑定无效，或平台权威返回明确拒收。可附 `reason_code` 给宿主决定是修正授权还是重拟。
- `unknown` 包括网络超时、进程退出、上游已写入但回复丢失。先按键或可靠的远端 ID 对账。若对端能力不足，返回 `unknown` 让 Ginno 显示「待核实」。单靠进程内标记、SQLite 的“准备发送”记录或搜最近一句相同文字，都不能证明远端没有发过。

**实现顺序。** 在调用上游前持久化 `send_key + binding_ref + 精确正文`。同键换正文或换收件人，拒绝并返回 `KEY_CONFLICT`。能透传幂等键时将同一个键透传到底。重复提交返回同一效果。仅能查询时，先查真实状态。既不能查也不能去重时，同键遇到中断只返回未知。新草稿重新审批后由宿主决定是否创建新的投递键。回声只用于可靠的关联，`self_echo` 的文本不会再生成回复。

## 6. 重连、补读与按键对账

首次授权时，宿主取 `sync.head` 并把起始游标与委托一起存好，然后 `sync.open(after=起始游标)`。两次调用之间到达的记录会从日志补回。每次重连用**宿主已经落盘的连续游标**重新打开订阅。shim 依次输出打开响应、截至捕获水位的全部记录、`sync.ready`，随后交付打开过程中新到的记录。实现订阅的同时截取上界或预先订阅再缓冲，确保两段之间没有漏信窗口。

处理上游断线时，先用稳定来源游标或历史接口修复缺口，再声明已追平。只有完成补读且投递状态明确，宿主才恢复自动发送。游标超出保留范围、渠道历史无法补齐或外部来源丢失排序保证时，显式报 `GAP`（可附 `earliest`、`head` 与范围）。不得跳过缺口后返回 `sync.ready`。纯在线 shim 可以声明 `replay=false`，正常收发仍可用。离线期间存在不确定消息时需要人工核对。

## 7. 将示例换成自己的渠道代码

1. **先接模拟宿主。** 跑附录验证帧格式、启动、基础收发、重放和恢复。保留协议层，将来源连接和发送端替换为你自己的实现。
2. **接账号与会话绑定。** 测试账号重登后 `binding_ref` 是否稳定，同名联系人是否可区分，账号切换能否阻止误投旧会话。
3. **接入消息源。** 在 shim 启动时订阅或读取来源，保存上游游标与本地入站日志。同一事务持久化来源事件及来源游标，成功后再向可重放的来源确认。若来源是外部 CLI，用参数数组或结构化 stdin 调用，避免正文参与 shell 命令解析。
4. **接文本发送，再接核对。** 先用测试账号观察上游接受时真实返回什么 ID，再验证「写入成功、响应丢失」是否可查回。按实测结果填写 `send_lookup` 和 `send_idempotency`。
5. **最后接可选能力。** 验证 typing、本人发言和回声的真实信号。钉钉 shim 在这一层映射实际 dws 接口。本手册没有假定某个 dws 命令或某种个人账号权限。

## 8. 最小联调验收

| 输入或故障 | 要观察的断言 |
|---|---|
| 同一来源事件回放两次 | shim 只分配一个游标，同一 `event_id` 对应一份内容。 |
| 三条不同来信连续送达，中间含 typing 心跳 | 宿主得到三个有序正文事件。typing 模型调用增量为零，shim 外发次数在收到 `send.submit` 前为零。 |
| 同一键和同一精确正文提交两次 | 声明幂等时远端记录数为一，两次得到同一远端 ID。换正文或换绑定不会投递到新目的地。 |
| 已接受但首次响应未知 | 原键查询仍得到原远端 ID。不能提供可靠查询的 shim 必须正确声明降级能力。 |
| 明确失败发生在上游接受之前 | `failed_before_accept` 且实际发送次数为零。 |
| 自己代发的回声与本人手输相同一句话 | 前者按键归并，后者通过来源标识触发接管。无法可靠区分时返回 `self_unknown`。 |
| 从已 ACK 游标重启。补读同时又来新消息 | 所有缺少的持久事件无缝交付一次或重放去重。`sync.ready` 覆盖的区间完整。缺口不能补齐就报 `GAP`。 |
| 王宁在旧 turn 结束后又补一句 | 由宿主追加本地 turn、撤销旧稿。shim 最终只接到一条经宿主放行的综合正文。 |

## 附录 · 五分钟跑通一个 shim

参考实现使用 Python 3 标准库，以下命令从仓库根目录运行。[mock_shim.py](../integrations/delegated-chat/mock_shim.py)

以下命令在临时数据库里完成握手、订阅、接收来信、模拟「实际上已接受但响应未知」、核对并重试。同样的输入可用于调试其他语言的 shim。`mock.*` 和 `_mock_*` 仅用于本地夹具。

```bash
SHIM_DEMO_DIR="$(mktemp -d)"
python3 integrations/delegated-chat/mock_shim.py --db "$SHIM_DEMO_DIR/demo.sqlite3" <<'JSONL'
{"type":"request","id":"g1","method":"hello","params":{"versions":[1]}}
{"type":"request","id":"g2","method":"bindings.list","params":{}}
{"type":"request","id":"g3","method":"sync.open","params":{"binding_ref":"demo:chat-01","after":0}}
{"type":"request","id":"g4","method":"mock.inbound","params":{"binding_ref":"demo:chat-01","event_id":"101","text":"还想知道会议室。"}}
{"type":"request","id":"g5","method":"sync.ack","params":{"binding_ref":"demo:chat-01","cursor":1}}
{"type":"request","id":"g6","method":"send.submit","params":{"binding_ref":"demo:chat-01","send_key":"delivery-7","text":"服务端评审周五 16:00 开始，在竹厅。","_mock_lose_response":true}}
{"type":"request","id":"g7","method":"send.lookup","params":{"binding_ref":"demo:chat-01","send_key":"delivery-7"}}
{"type":"request","id":"g8","method":"send.submit","params":{"binding_ref":"demo:chat-01","send_key":"delivery-7","text":"服务端评审周五 16:00 开始，在竹厅。"}}
JSONL
```

在空库上应看到 `g6` 为 `unknown`、随后的接受回执与回声携带同一发送键。`g7`、`g8` 均为 `accepted` 且 `remote_id` 都是 `"1"`。样例一次读取一个宿主帧并在单线程写出。全量保留事件，便于断言。实际 shim 持续监听来源，并由单一写队列串行分发。示例的 SQLite 表模拟一个可查询且可幂等的上游。对真实渠道，这两项能力必须在渠道端另行实证。
