# Ginno 钉钉 dws shim 开发手册

2026-12-04 · 对接 Ginno shim v1 · 钉钉官方 dws `v1.0.71`

首版支持**一个已登录的个人 OAuth 账号、配置中选定的单聊、纯文本消息**。shim 把每条钉钉来信原样送给 Ginno，并按 Ginno 提交的固定收件人与正文发送。目标、口吻、连续来信合并、草稿批准与接管均由 Ginno 处理。通用帧定义见 [Ginno shim v1 手册](https://github.com/robscc/ginno/blob/bfd211fc3bd0e6b1e71a2a46e8b8261aa36e5e53/docs/delegated-chat-shim.md)。

## 1. 已核实的 dws 能力

| 环节 | v1.0.71 可用的接口 | 对 shim 的影响 |
|---|---|---|
| 账号 | `auth login`、`profile list`、`auth status --readonly`、单次 `--profile corpId:userId` | 固定账号执行全部操作。组织须允许该账号使用 CLI。 |
| 来信 | `event consume user_im_message_receive_o2o --open-dingtalk-id … --flatten -f ndjson` | 监听一个指定单聊。每条正式来信独立交付，按会话和稳定发送人复核。 |
| 历史 | `chat +chat-messages --open-dingtalk-id … --start … --end … --order asc --page-all` | 用于断线补查、辨认本账号发言和核对收件会话。是否能补齐缺口需实测。 |
| 发送 | `chat +messages-send --as user --open-dingtalk-id … --msg-type text --text - --body-stdin --idempotency-key …` | 通过个人 OAuth 身份发送，正文走 stdin。该命令要求用户确认，并支持传递 `uuid`。 |
| 回执 | 默认发送结果可能提供 `sendReceipt.openTaskId` 或 `messageRef`。`chat +messages-query-send-status --open-task-id …` 查询任务。 | 按原任务核对。只有拿到可信的消息标识和成功依据才记为已接受。 |
| 本人发言与输入状态 | 官方个人 IM 订阅会过滤本账号发言。该版本公开的 16 个 IM 事件没有对方正在输入事件。 | 通过历史补查本人发言。`typing=false`，Ginno 用正式来信与静默窗口决定何时发送。 |

本手册核对了官方 tag `d59df15787f8044d2c9b7f5b188b4893318ef887`，并验证 macOS arm64 发行包 SHA-256 为 `9f6a33341bdcdeace1110c5067c0f54ab059037e26fd8b15258ce307c4ac7897`。实际运行了 `--version`、leaf Schema、单聊事件 Schema、事件目录及 5 次离线 `--dry-run`。测试使用空的 dws 配置和合成 ID，发送计划均返回 `executed=false`。账号授权、真实事件形状、收件人界面中的发送者、历史完整性及远端幂等仍需要双账号联调。[官方发行包](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/tag/v1.0.71) · [官方认证与个人事件](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/README_zh.md) · [IM 事件范围与 self-loop](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-event/references/event-im.md)

## 2. 绑定账号和单聊

开发时先在终端以将来运行 shim 的系统用户完成 `dws auth login`，按组织流程授权。shim 启动时读取选定账号的状态和绑定清单。校验失败时让用户处理登录或组织权限，后台子进程无需代登录。

```sh
DWS=/absolute/path/to/dws
"$DWS" --version
"$DWS" profile list --format json
"$DWS" --profile "$PROFILE" auth status --readonly --format json
"$DWS" --profile "$PROFILE" contact user get-self --format json
"$DWS" --profile "$PROFILE" chat +conversation-info \
  --open-dingtalk-id "$PEER_OPEN_ID" --format json
```

`PROFILE` 取 `profile list` 返回的完整 `corpId:userId`。`PEER_OPEN_ID` 取同一 profile 下已由用户选中的真实 `openDingTalkId`，例如已确认的联系人数据或单聊事件。把组织、账号和联系人显示给用户核对。同名候选必须明确选定。`userId`、`openDingTalkId` 与 `openConversationId` 分开保存；名称和钉钉号用于展示。即便用户后来在 dws 切换默认账号，每一次订阅、读取、发送和查回执仍显式传入同一 `--profile`。`--readonly` 只读本地快照，检查 `authenticated` 和 `reason`，服务器权限要用实际只读调用验证。[账号选择和只读状态](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/README_zh.md#开始使用) · [单聊会话详情](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-chat/references/chat/chat-conversation.md)

建议在 shim 私有配置或 SQLite 中记录以下字段。`binding_ref` 使用生成一次即持久化的随机引用。换账号、联系人或确认到不同的会话 ID 时，停用旧绑定并重新确认。首版仅开放已能核对会话 ID 的私聊。

```json
{
  "binding_ref": "dws:binding-01",
  "profile": "<profile list 返回值>",
  "self_user_id": "<本账号的组织内 userId>",
  "self_open_id": "<同一账号下核实的本人 openDingTalkId，可选>",
  "peer_open_id": "<已核实的对方 openDingTalkId>",
  "conversation_id": "<已核实的单聊 openConversationId>",
  "account_label": "我的钉钉 · 测试组织",
  "peer_label": "测试联系人"
}
```

`bindings.list` 只返回 `binding_ref`、`account_label`、`peer_label`。Ginno 配置中的 `instance_id` 由宿主绑定。一项实现可以每个 profile 运行一个 shim 实例，便于把能力声明、登录与故障隔离到账号。dws 登录态保留在原账号的凭据存储中。shim 的配置、数据库与脱敏诊断文件仅供当前系统用户读取。

## 3. 接收与重放

对已经绑定的单聊启动一个受控子进程。下面的 90 秒示例供测试账号验证接收，正式运行由 shim 管理生命周期。

```sh
"$DWS" event schema user_im_message_receive_o2o --flatten --format json
"$DWS" --profile "$PROFILE" event consume user_im_message_receive_o2o \
  --open-dingtalk-id "$PEER_OPEN_ID" --flatten --format ndjson --duration 90s
```

- **读两个管道。** stdout 是逐行 NDJSON。stderr 中的 `[event] ready event_key=… bus_pid=… subscribe_id=…` 表示本地 IPC 就绪。另一个 `[event] transport {…}` 提供上游状态。在首次就绪或重连时，结合 `observed`、`state` 和 `reconnect_count` 判定是否需要补读。源状态可能是推断值，静默时的 `idle` 可以是健康连接。两侧管道同时排空，避免写满。长驻调用保持 stdin 管道打开，退出时关闭本次 listener 的 stdin 或发 SIGTERM，再等待回收。
- **只接收已绑定会话。** 白名单是 `type=user_im_message_receive_o2o`、约定的订阅归属、本绑定的 `conversation_id` 和 `sender_open_dingtalk_id`。以 `message_id` 作为跨事件与历史的主身份，以 `event_id` 记录来源投递。若两条接口的消息 ID 在目标组织中不处于同一命名空间，先取得可验证的映射。拿不到文本分类或发现转发、附件等暂不支持的内容时，提示用户检查该会话，保留待核实记录。事件 `content` 对媒体可能只是说明。可用同一会话的消息详情核实 `messageType` 与正文后交付原文。
- **先入库。** 用 `(binding_ref, conversation_id, message_id)` 去重。已验证的文本保持原样，不能按正文、发送时间或展示名去重。SQLite 同一事务分配该绑定的下一个连续 `cursor` 并保存帧，然后推给 Ginno。对方连发三句，发出三帧。Ginno 自己决定 steering、append 和综合回复。

```jsonl
{"type":"event","name":"message","binding_ref":"dws:binding-01","cursor":12,"event_id":"dws:msg:test-message-id","data":{"author":"peer","text":"周五评审几点？","occurred_at":"2026-12-04T09:30:00+08:00"}}
```

`data` 中的平台时间可选。持续来信的顺序以同一绑定持久化的 `cursor` 为准。原事件 ID 和上游序号可另存用于追溯。输出顺序及同窗消息的稳定性用双账号连续发送测试确认。[Flatten 输出字段](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-event/references/event-im-output.md) · [进程与 ready 协议](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/docs/event-subprocess-contract.md) · [Transport 状态实现](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/internal/event/consume/run.go)

### Ginno 水位怎样接到 dws

| Ginno 请求 | shim 行为 |
|---|---|
| `sync.head` | 对首次绑定，先取得可靠的观察基线并开始收件，再返回本地当前水位。后续来信落库进入下一游标，覆盖 `head` 与 `open` 之间的窗口。历史基线之前的消息只用于定位和去重。 |
| `sync.open(after)` | 从 shim 的 SQLite 重放。先写成功响应 `head`，再依游标发出 `(after,head]`，最后写 `sync.ready` 且 `through=head`。同时到达的直播帧排在 `ready` 后。Ginno 会拒绝响应前的该绑定事件。 |
| `sync.ack(cursor)` | 持久化 Ginno 已收的连续游标，返回 `{acked:cursor}` 或更高的已确认水位。ACK 对应 Ginno 落盘，与 dws 订阅回执及发送回执各自独立。 |

本地持久队列解决 shim 到 Ginno 的重放。dws 到 shim 的断线缺口要单独对账。建议重连时先拉起 listener 并缓冲直播，再按同一 profile 和私聊回查重叠时间窗，充分翻页。检查 `complete`、`paginationKnown`、`hasMore`、`nextPage`、`partial`、`truncated`、`failures`。用经过验证的上游顺序合并，跨来源按可对应的 `message_id` 去重。分页结束只能说明此次读取结束，是否存在索引延迟或同时间戳漏页仍须实测。保存连续性断点和补读结果，完成对账后再对 Ginno 报 `sync.ready`。[消息查询与分页](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-chat/references/chat/message-query.md) · [历史结果契约](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-chat/references/contracts.md)

```sh
"$DWS" --profile "$PROFILE" chat +chat-messages \
  --open-dingtalk-id "$PEER_OPEN_ID" --start "$WINDOW_START" --end "$WINDOW_END" \
  --order asc --page-all --page-limit 20 --format json
```

如果 listener 退出、上游重连、解析失败造成可能漏信，立即暂停该绑定投递。Ginno v1 没有通用 `transport.down` 事件。已在线的 shim 可结束自己的协议连接，让宿主进入断线恢复。下次 `sync.open` 仍无法补齐指定范围时返回 `GAP`，不发送 `sync.ready`。对直播可用但未验证完整补读的实现声明 `replay=false`。恢复前由用户检查外部会话。如果原游标仍缺失，先核实在途投递，再结束旧委托并从一个已核对的新基线发起。`sync.open` 的成功响应应在宿主请求预算内返回，补读过久可返回 `NOT_READY` 待宿主重试。确认无法补齐再报 `GAP`。避免频繁重建 dws 订阅，遵守上游 `retry_after_seconds` 和失败重试预算。[dws 订阅运维](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-event/references/event-im-operations.md)

### 本人手动发言

个人事件的 self-loop 过滤意味着仅监听不足以检测接管。若目标组织的历史能可靠区分双方，在补查和发送前读取同一私聊最近增量，按已验证的 `senderId` 与本人身份匹配。已记录的真实消息 ID 或稳定键匹配代发时输出 `self_echo`。确认为本人手动发送时输出 `self_manual`。如果只知道来自本账号，来源无法区分，输出 `self_unknown`，Ginno 会暂停本次委托。`messageAiSendFlag` 只能作辅助线索，同文同时间不能标记为代发回声。

首版在确认档联调，使用 Ginno 界面的接管按钮作为明确停止入口。`self_events=false` 只是能力声明，Ginno v1 不会因此自动切换发送模式。启用无人值守之前，明确确认本组织的授权规则，并实测发送前发现本人发言或新来信时能拦住旧稿。dws 的历史读取和发送是两次操作，无法据此承诺覆盖上游尚未可见的瞬时输入。[官方 IM 边界](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-event/references/event-im.md) · [消息结果字段](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-chat/references/contracts.md)

## 4. 发送一条经确认的文字

开发时先验证 leaf 及 dry-run。`--body-stdin` 的 `--text` 值必须为 `-`。下例 `TEST_TEXT` 用测试消息，`SEND_KEY` 用本次 Ginno 接收的固定键或其持久映射。生产使用子进程参数数组和独立 stdin 写入正文。

```sh
"$DWS" schema --cli-path 'chat +messages-send' --compact --format json
printf '%s' "$TEST_TEXT" | "$DWS" --profile "$PROFILE" chat +messages-send \
  --as user --open-dingtalk-id "$PEER_OPEN_ID" --msg-type text \
  --text - --body-stdin --idempotency-key "$SEND_KEY" --dry-run --format json
```

v1.0.71 离线预检返回 `actions[0].arguments`，其中 `receiverOpenDingTalkId`、`uuid`、`msgType` 和 JSON 字符串 `content` 可核对。解析 `content` 后逐字比较其 `content` 字段。实测正文内换行、开头的 `@proof.txt` 或 `- ` 都可保持字面量。实测 `  @proof.txt\n下一行  \n` 在发送计划中变成 `@proof.txt\n下一行`。遇到 dws 计划与审过的正文不同，返回 `failed_before_accept / TEXT_CHANGED`，让用户看到修正后的稿件再确认。发送前拒绝空文本、超出 dws stdin 或 Ginno 256 KiB JSONL 帧限制的正文。保持 dws 的默认发送标记。发送计划能看到客户端侧标记，收件人界面是否显示以及怎样显示由真实账号联调确认。[个人发送实现](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/internal/shortcut/chat/unified_send.go) · [正文 stdin 与回执参数](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/internal/shortcut/chat/delivery.go)

**确认之后才执行有副作用的调用。** 实际发送使用同一 argv，移除 `--dry-run`。dws leaf 声明 `confirmation=user_required`。只有能核对用户已确认该账号、收件人与正文，并符合所在组织授权规则时，才使用 `--yes`。在 Ginno v1 中，`send.submit` 带 `binding_ref`、`send_key` 和正文，没有确认方式字段。若组织要求逐条确认，部署需确保该 shim 只收到逐条获批的请求。可在 shim 增加本地确认，或由宿主接线强制该绑定使用确认档，不能从同一帧猜出自动档已获许可。开发与首次上线使用确认档。[发送身份及幂等矩阵](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-chat/references/contracts.md)

### 推荐发送过程

1. 收到 `send.submit`，用受控绑定查出固定 profile 和接收者。保存 `send_key`、精确正文、正文摘要、绑定和计划状态，再进入发送。相同键携带不同正文或收件人返回 `KEY_CONFLICT`。同一键的并发请求只认领一次。调用前做一次已验证的最新入站、本人发言和上线状态检查，发现有新消息已入 shim 台账却还没送进 Ginno 时，先交付事件并以 `failed_before_accept` 拒绝旧稿。Ginno 可基于新消息重新拟稿。
2. 首次实际执行使用默认发送结果模式，先省略 `--wait-delivery`，优先保存返回的 `sendReceipt.openTaskId` 或 `sendReceipt.messageRef`。`--wait-delivery` 有短回执查询预算，找不到消息 ID 可能只报 `delivery_unknown`，失去立即保存原任务 ID 的机会。首次发送的进程已经启动但结果缺失时，按 `unknown` 记账。确认进程尚未执行写动作的本地校验失败，可用 `failed_before_accept`。超时、断线与退出码非零需要结合阶段证据。
3. `openTaskId` 已保存时，用同一 profile 执行下方只读查询。关联 `im.message-send-status.v1`、原任务 ID、真实 `messageRef.openMessageId`、`messageRef.openConversationId` 和该组织已实测的成功状态。只拿到任务、处理中、无完整关联或查询失败时继续保持 `unknown`。`remote_id` 填真实开放消息 ID。`ok=true` 表示 shim 已处理这次请求。投递结果读 `result.state`。
4. 同步预算内可返回已知结果。查询未完成时先返回 `unknown`，自己随后按原任务 ID 查询。核实后将 `send.receipt` 和状态在同一事务落盘，再按绑定游标推送。`send.lookup` 先查本地结果，必要时查已经保存的 `openTaskId`。既无 `openTaskId` 也没有可验证的消息引用时保留未知，供原会话人工核实。`send.lookup` 没有发送副作用。

```sh
"$DWS" --profile "$PROFILE" chat +messages-query-send-status \
  --open-task-id "$SAVED_TASK_ID" --format json
```

```jsonl
{"type":"response","id":"send-01","ok":true,"result":{"state":"unknown"}}
{"type":"event","name":"send.receipt","binding_ref":"dws:binding-01","cursor":13,"event_id":"dws:ack:send-key-01:accepted","data":{"send_key":"send-key-01","state":"accepted","remote_id":"test-open-message-id"}}
```

dws 的 JSON 输出按所用版本和输出模式取顶层结果或统一载体的 `data`，用实测样本钉住字段。`openTaskId` 表示任务，不能填 `remote_id`。Ginno 对发送请求超时采用 `unknown`，宿主默认单次请求预算为 10 秒。较慢的回执核对使用异步事件。任何已确定的结果都不会被较晚的 `unknown` 覆盖。[发送回执字段](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/internal/shortcut/chatmsg/send_status.go) · [状态查询实现](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/internal/shortcut/chat/chat_message.go#L1574) · [等待回执的实现](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/internal/helpers/chat_delivery.go)

**幂等要验远端。** dws 源码把个人发送的 `--idempotency-key` 传给下游 `uuid`。shim 从第一笔调用就使用同一键。保守实现同键只查询已有结果。上游已写、shim 进程在保存任务 ID 前中断时，SQLite 不能证明对方没收到。只在确定该组织、该发送路线和允许的保留期限内，同键重复提交确实只有一条远端消息时，才声明 `send_idempotency=true`。丢失证据或超过可证明的期限时，停在人工核实。

## 5. shim 实现结构与配置

推荐使用一份本地 SQLite 加两个子进程入口。首期可从 [标准库 mock shim](https://github.com/robscc/ginno/blob/bfd211fc3bd0e6b1e71a2a46e8b8261aa36e5e53/integrations/delegated-chat/mock_shim.py) 抽取 JSONL 的请求与帧分发模式，另写 dws 适配与持久交付逻辑。

| 模块 | 维护内容 |
|---|---|
| `protocol` | `hello`、`bindings.list`、`sync.*`、`send.*`。请求 ID 与业务发送键分离。stdout 只写 UTF-8 JSONL，单一 writer 队列。检查每帧含换行的字节数不超过 256 KiB。 |
| `dws_client` | 固定二进制和版本、profile 校验、受控 argv。一次性命令有截止时间。长驻 listener 双管道排空、ready 与重连监控。避免把正文、账号凭证或原始日志转入 Ginno。 |
| `binding`、`inbox` | 已核实的账号/单聊映射，消息主键，本地游标，原来源 ID，连续窗口与已确认水位。以确认水位和可证明的保留期限压缩记录，旧水位无法服务时明确报 `GAP`。 |
| `outbox` | 唯一 `send_key`、固定正文、`dispatching/unknown/accepted/failed_before_accept`、真实 `openTaskId` 和 `openMessageId`、状态时间与脱敏错误码。写动作前记账，进程重启后原键对账。 |

`hello` 只声明该实例实际支持的能力。初期直播型实例的握手可以采用以下值。实现 `send.lookup` 并跑通原键到真实任务 ID 的查询后再设 `send_lookup=true`。本地重放仍要实现 `sync.*`。两个管道和回执查询分开处理。stdout 中成功 `sync.open` 的响应先于该绑定的其它事件。写入失败以宿主断线恢复处理。

```jsonl
{"type":"request","id":"hello-01","method":"hello","params":{"versions":[1]}}
{"type":"response","id":"hello-01","ok":true,"result":{"version":1,"capabilities":{"typing":false,"replay":false,"send_lookup":false,"send_idempotency":false,"self_events":false}}}
```

将以下内容保存为 `$GINNO_HOME/delegated-chat-shims.json`，默认目录为 `~/.ginno/`。示例中的 Python、程序、二进制和绑定配置均替换成本机绝对路径。`--dws`、`--config` 和 `--db` 是 shim 自己提供的参数。完成配置后重启 Ginno，从普通会话点「委托代聊」。

```json
{
  "instances": [
    {
      "instance_id": "dingtalk-test-profile",
      "command": "/absolute/path/to/python3",
      "args": [
        "/absolute/path/to/dws_shim.py",
        "--dws", "/absolute/path/to/dws",
        "--config", "/absolute/path/to/bindings.json",
        "--db", "/absolute/path/to/dws-shim.sqlite3"
      ]
    }
  ]
}
```

建议把协议错误码、监听 ready 状态、绑定引用的脱敏标识、检测到的缺口和各阶段耗时写到独立日志。Ginno 宿主会丢弃 shim stderr。认证过期返回 `AUTH_REQUIRED`，身份错配返回 `UNKNOWN_BINDING`，历史断档返回 `GAP`。写请求若已进入不确定阶段，始终保留原发送键供核对。[Ginno 宿主校验与启动方式](https://github.com/robscc/ginno/blob/bfd211fc3bd0e6b1e71a2a46e8b8261aa36e5e53/packages/runtime/src/ginno_runtime/delegated_chat/shim.py)

## 6. 联调验收

| 级别 | 钉住的行为 |
|---|---|
| 本地夹具 | 用官方 Schema 和脱敏 JSON 样例验解析。模拟两个同文不同 ID 的来信及一次重放，宿主恰收到两个消息帧。用含 `@`、换行、首尾空白的正文对比 dry-run 计划和审稿版本。 |
| 双账号身份 | A 授权、B 作为固定收件人。B 的真实单聊消息进入 A 的绑定，旁路会话和其他账号均为 0 条。一次经确认的测试发送在 B 端验证正文、发送身份、目标会话和平台标记。切换 dws 默认 profile 后结果仍归原绑定。 |
| 三句来信 | B 连发三句，其中含更正。shim 发出三个唯一游标的 `peer` 事件。Ginno 只在完成本地处理和审稿后提交一条综合回复。台账中旧稿提交数为 0。 |
| 本人接管 | 用 A 的钉钉客户端手动发送。记录实时订阅的 self-loop 行为，再核对历史是否可见本人及可关联回声。手动发言被发现后，使用同一绑定的过时草稿提交数为 0。 |
| 断线与掉回执 | 在已确认水位后断线并发送新消息。能对账的边界内只有一份原消息，补不齐时明确 `GAP`。模拟上游已写、回复丢失，核对后远端只有 1 条。拿不到确定回执时保持 `unknown`，由 Ginno 展示人工核实。 |
| 能力升级 | 用远端账本验证同键重复、进程重启和键保留期限。只有验证通过的能力才在 `hello` 打开。记录 dws 版本、profile 类型、组织权限与可复现的脱敏结果。 |

**交付顺序**　先做固定绑定、接收和一次经确认的个人发送。再接按键查回执和断线补读。最后根据双账号结果决定是否上线自动档、本人发言检测和远端幂等重试。
