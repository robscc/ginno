# 跨设备会话同步 · P0（macOS / Linux）

> 状态：P0 已实现（2026-12-12）｜总设计见 Obsidian「Ginno跨设备会话同步与模型切换技术方案」
> 代码：`packages/runtime/src/ginno_runtime/session_sync/`｜联调：`tests/e2e/test_session_sync.py`

## 1. P0 交付了什么

一条命令把本机的某个会话**作为独立副本**发到另一台机器，对方接受后得到一个新会话，
带着完整上下文继续对话。设备之间通过 Tailscale 直连，没有中心服务器。

| 能力 | 命令 |
|---|---|
| 检查环境与身份 | `ginno sync doctor` |
| 配对 | `ginno sync pair invite` / `ginno sync pair join` |
| 已配对设备 | `ginno sync devices` / `ginno sync unpair <名称>` |
| 运行同步监听 | `ginno sync serve` |
| 发送副本 | `ginno sync send --session <id> --to <设备>` |
| 拉取并导入 | `ginno sync pull --peer <设备> --session <id>` |
| 收件箱 | `ginno sync inbox` / `accept <编号>` / `reject <编号>` |
| 导出文件（不联网） | `ginno sync export --session <id> --out 会话.json` |
| 从文件导入 | `ginno sync import 会话.json` |

**没有做的**（后续阶段）：自动增量同步与只读镜像、在原设备远程继续、执行权交接与接回、
工作区映射、附件与工具输出文件、图形界面、`ginno node --sync-only`。

## 2. 两分钟上手

两台机器都装好 Ginno 与 Tailscale，并且都在 Tailnet 内。

```bash
# 机器 A（发起方）
ginno sync doctor                     # 应能看到 Tailscale 地址
ginno sync serve                      # 前台运行；Linux 可做成 systemd 服务
ginno sync pair invite                # 打印一行邀请码，5 分钟内有效，然后等待

# 机器 B（加入方）—— 另开一个终端运行监听，再在第三个终端加入
ginno sync serve
ginno sync pair join                  # 粘贴 A 的邀请码后回车

# A 把会话发给 B（会话编号见 ginno sync sessions）
ginno sync sessions
ginno sync send --session <编号> --to <B 的设备名>

# B 接受
ginno sync inbox
ginno sync accept <编号前 12 位>
```

接受之后，B 的会话列表里多出一个新会话，直接继续对话即可。

## 3. 模型怎么处理

**每台设备用自己的模型连接和额度；会话只带着"这段对话用的是哪个模型"过去。**

导入时按下面的顺序在本机找模型，找不到就明确告诉用户，绝不静默替换：

1. 这段对话**最初**用的模型（副本转了一圈回到原设备时，恢复原样）。
2. 发送方**最后**用的模型。
3. 都没有：用本机默认连接，并提示「对端用的 X 在本机不可用，改用 Y」。

"同一个模型"的判定是：连接 ID 相同、连接已启用、并且该连接的模型列表里仍有它。
连接换了账号或模型列表变了，不算同一个模型。

```text
$ ginno sync accept 1f2a3b4c5d6e
已导入为会话 3c9…：326 条消息
模型：对端用的 exec/glm-5.4 在本机不可用，改用本机默认 custom/claude-sonnet
```

接受结果里 `model.matched / via / source / local_default` 是机器可读的同一份信息（`--json`）。

## 4. 同步的是什么

快照（`ginno-session-v1`）是一个带校验和的 JSON：

| 字段 | 内容 |
|---|---|
| `session` | 标题、Agent、思考强度 |
| `messages` | 当前有效的模型消息：用户、助手、工具调用与结果。只保留文本，图片等非文本块会被丢弃并在 `dropped` 里计数 |
| `turns` | 每回合的耗时与 token 统计（已对齐到新消息编号） |
| `model` / `origin_model` | 发送方最后的模型 / 这段对话最初的模型 |
| `source` | 来源设备、来源会话、导出时间 |

**不同步**：原始 checkpoint 日志、运行中的任务、待审批状态、终端与 REPL、API 密钥、
系统提示词、记忆库、项目文件。消息上的附加字段一律不带——对端发来的
`additional_kwargs` 可能夹带审批或执行标记。

每条消息换新编号（检查点增量按编号比较，复用会静默丢写）。源会话仍在执行时，
副本尾部未应答的工具调用补一条「(interrupted)」结果，否则对方第一个请求就会 400。

## 5. 安全边界

| 面 | 做法 |
|---|---|
| 监听地址 | 只绑本机 Tailscale 地址；`0.0.0.0` 一律拒绝，环回地址须显式 `GINNO_SYNC_ALLOW_LOOPBACK=1`（仅供本机测试） |
| 与本地 API 隔离 | 同步是独立监听（默认 18789），远端拿不到 8787 上的工具执行、设置、文件接口 |
| 设备身份 | 每台设备一把 EC P-256 密钥 + 自签证书；设备 ID 是公钥的 SHA-256 |
| 配对 | 一次性邀请（5 分钟、256 位秘密）。加入方先核对对方证书指纹，再提交秘密并用私钥签名；秘密只能用一次 |
| 传输 | 双向 TLS，只信任已配对设备的证书；客户端固定对端证书，不走环境变量代理，不跟随重定向 |
| 请求 | 每个请求带设备签名（方法、路径、时间、正文哈希），拒绝重放；配对设备不能冒充另一台 |
| 接收 | 发来的内容先进收件箱，**接受后才导入**。校验和、消息类型白名单在落库前检查 |
| 撤销 | `unpair` 后对端连 TLS 握手都过不了；对方已保存的数据无法收回 |

配对入口只校验服务器证书，秘密在这条连接上发送。它的安全性依赖 Tailnet 本身的端到端加密。

## 6. 运行模型

```text
ginno sync serve（每台机器一个进程，独占自己的数据目录）
 ├─ mTLS 监听  <tailscale-ip>:18789   /sync/v1/device|sessions|…/snapshot|offers
 └─ 本机控制   Unix socket 0600        /control/status|inbox|import|export
```

`ginno sync` 的本机操作（接受、导入、导出）在有监听运行时经控制接口执行，
保证只有监听进程写数据目录；没有监听则就地执行。

**不要让桌面版和独立的 `ginno sync serve` 同时写同一个数据目录。** 桌面版内置监听与界面在下一阶段；
现在在装了桌面版的机器上，请先退出桌面版再用命令行，或者只用命令行 `export` / 文件导入。

配对会改写信任列表，监听检测到变化后重载（约 1 秒，期间连接会被拒绝，客户端自动重试）。

## 7. 已知限制

- 副本是独立的：之后两边的对话不会合并。
- 已经被压缩掉、源端没有保留的原文无法还原；逐步回滚历史不随副本走。
- 附件、工具输出落盘文件、产物不同步；会话里引用它们的地方显示为缺失。
- 一台机器上所有同名设备需要用设备 ID 区分（`ginno sync devices` 可见）。
- 撤销配对后，重新配对同一台换了密钥的设备需要先 `unpair`。

## 8. 测试

- `tests/e2e/test_session_sync.py`：两个独立数据目录、两个真实 `serve` 子进程、真实 TLS。
  覆盖配对 → 发送 → 接受 → 无界面继续对话（断言模型的第一个请求里带导入的历史）→ 发回原设备并恢复原模型；
  拉取与篡改/夹带消息被拒；模型回退与恢复；未配对证书、冒名签名、重放、绑定全地址被拒。
- `tests/unit/test_session_sync.py`：快照校验与类型白名单、稳定内容编号、模型解析顺序、
  尾部工具调用修补、邀请往返与过期、状态库幂等与换钥匙。
- `tests/e2e/test_session_sync_cli.py`：在本进程里跑真实会话，逐个子命令走一遍（导出文件 → 导入 → 继续、
  篡改文件被拒、未配对时发送失败、绑定全地址被拒），同时让覆盖率统计覆盖到命令行。
- 测试里的假模型新增 `GINNO_FAKE_LLM_LOG=<文件>`：按行记录每次模型请求的消息，供子进程测试断言"模型看到了什么"。
