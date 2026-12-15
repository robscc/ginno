# ginno exec — headless 合约（Multica runtime / benchmark harness 接入）

`ginno exec` 是 Ginno 的对外 headless 一次性入口：外部 harness（Multica
daemon、workbuddy-bench）以子进程拉起它，在指定工作目录完成一个任务
turn，从 stdout 解析 claude-code stream-json 兼容的 JSONL。

实现位于 `packages/runtime/src/ginno_runtime/cli.py`，可复用本机 Runtime，也可在独立进程中执行。SOPFlow 通过专用参数启用目录授权、幂等回执和预检。调用格式见 [SOPFlow 接入契约](sopflow-headless.md)。

## 独立安装

不需要桌面 app。仓库根目录：

```bash
# pipx
pipx install packages/runtime
# 或 uv 等价命令
uv tool install packages/runtime
```

装完 PATH 上有 `ginno` 命令：

```bash
ginno --version     # → ginno x.y.z
```

## 用法

```bash
ginno exec [--cwd DIR] [--home DIR] [--prompt-stdin] [-- <instruction>]
```

| flag | 说明 |
|---|---|
| `--cwd DIR` | 工作目录（默认 `$PWD`）；注册为 context folder 并设为 primary，工具的相对路径与 bash cwd 都解析到这里 |
| `--home DIR` | GINNO_HOME 覆盖（默认每次一个临时目录，见下文隔离性） |
| `--prompt-stdin` | 从 stdin 完整读取任务指令；**与 `-- <instruction>` 互斥**（同时给出 → usage 错误 exit 2）；两者都没有 → usage 错误 exit 2。长任务描述必用此模式——Windows 单条 argv 上限约 32K 字符 |
| `--max-turns N` | 递归步数上限（→ `GINNO_RECURSION_LIMIT`） |
| `--memory-mode native\|hindsight\|off` | 选择会话记忆。默认 `native`。见[对照步骤](#会话记忆对照)。 |
| `--no-world-state` | 关掉规则/记忆等 world-state 注入层 |
| `--no-attach` | 绝不探活/连接本地 Ginno app，强制进程内隔离模式 |
| `--settle-timeout S` | 主 turn 结束后等 subagent 树/wake turn 静默的最长秒数（默认 1800） |

## 会话记忆对照

桌面入口在会话输入框的「上下文管理 → 会话记忆」。也可以创建会话时在 `POST /api/sessions` 传 `memory_mode`，或在空闲时 `PATCH /api/sessions/{id}` 传 `{"memory_mode":"off"}`。运行中切换返回 409。设置持久化，从下一轮生效。切换不会擦除对话或已读到的内容，做对照请使用不同的新会话。

| 模式 | 原生全局及角色记忆注入 | 原生记忆工具与回合采集 | 本机 Hindsight |
|---|---|---|---|
| `native` | 按现有配置 | 按现有配置 | 关闭 |
| `hindsight` | 关闭 | 关闭 | `memory_recall` 查询，`hindsight_retain` 直接写入 |
| `off` | 关闭 | 关闭 | 关闭 |

开关只控制上述记忆通路。Obsidian、团队上下文、会话历史、项目规则和独立配置的 MCP 仍按原配置工作。无需在 MCP 设置里重复添加 Hindsight。Hindsight 只在调用工具时连接，服务不可用会返回错误。写入走工具权限，直接进入 Hindsight，跳过 Ginno 记忆草稿审核。headless 独立模式允许工具执行，请只用可信输入。服务端若配置外部模型，写入的内容可能发给该服务商。

### Hindsight 地址与项目库

使用默认数据目录的桌面端读取 `~/.config/ginno/hindsight.json`。指定独立数据目录时读取该目录的 `hindsight.json`，不继承桌面端的项目库映射。附连运行中的 sidecar 时以该进程的配置为准。

```json
{
  "url": "http://127.0.0.1:8889",
  "ui_url": "http://127.0.0.1:9990",
  "banks": {"default": "ginno-main"}
}
```

每次调用记忆工具时，依次使用文件中的 `url`、进程环境变量 `GINNO_HINDSIGHT_URL`、默认地址 `http://127.0.0.1:8888`。空白值视为未设置。仅允许 HTTP 或 HTTPS 本机回环地址（`127.0.0.1`、`localhost`、`[::1]`），不填凭据、路径或查询参数。Ginno 自动追加 `/mcp/<bank>/`。配置无效会拒绝调用，连接失败也不会改投其他实例。

在「设置 → 智能体 → 记忆」中，Hindsight 卡片按需读取默认项目的库统计。记忆条数统计 world 和 experience，观察记录单列。最近写入使用服务返回的时间。打开管理界面时，Ginno 使用 `ui_url` 或 `GINNO_HINDSIGHT_UI_URL` 指定的本机地址（须含端口），自动追加 `/dashboard`。未配置时仅显示配置提示。网页管理端与 API 可使用不同端口，服务连接状态指统计 API。

`banks` 可省略。键为项目标识，值为 1 至 128 个英文字母、数字、下划线或短横线组成的库名。未映射的项目继续按数据目录与项目标识生成独立库名。显式映射同时作用于读取和写入，多个项目指向同一库会共享记忆。修改配置不会迁移已有数据。请勿对真实库运行写入型基准测试。

### 本机测试实例

以下命令用于没有运行实例的机器，镜像固定到验证过的摘要。以原文存储并使用本地嵌入和重排，不需要模型密钥。此配置仅供对照实验，不提供生成式事实提炼或 Reflect。只在本机回环地址监听，未配置认证，其他本机进程也可能访问。容器未挂载数据卷，删除容器会丢失测试数据。

```bash
docker run -d --name ginno-hindsight-ab -p 127.0.0.1:8888:8888 \
  -e HINDSIGHT_API_LLM_PROVIDER=mock -e HINDSIGHT_API_RETAIN_EXTRACTION_MODE=verbatim \
  -e HINDSIGHT_API_ENABLE_OBSERVATIONS=false -e HINDSIGHT_API_MCP_ENABLED_TOOLS=sync_retain,recall \
  images.hindsight.ai/hindsight@sha256:ca6b4698ea4ce9f1df45cd539fa3f558939ac4a6e6917af0f4c5c0603ec94272
```

使用 `docker stop ginno-hindsight-ab` 暂停，`docker start ginno-hindsight-ab` 恢复。单库 MCP 端点为 `http://127.0.0.1:8888/mcp/<bank>/`。未映射的库名由 Ginno 数据目录的绝对路径和项目标识共同散列，相同数据目录与项目共享记忆。路径变更后会选中另一个库。库名用于隔离实验数据，不提供鉴权。

### 对照运行

```bash
cd packages/runtime
uv run --locked python scripts/hindsight_bench.py
```

脚本使用临时 HOME 和 GINNO_HOME，将 6 条相同合成资料放入原生记忆文件与独立 Hindsight 测试库，查询两轮。输出前 3 项命中数、重复查询排名一致数、检索耗时中位数和返回正文 token 中位数。后者不含工具包装、模型输入或生成费用。测试库会保留在 Hindsight 端，脚本打印库名以供识别。此测试无法判断长期记忆质量。

按下文配置独立模式的模型环境变量后，可用同一模型对比三组任务。`--no-attach` 保证使用指定的 `--home`，省略 `--home` 每次创建临时目录。复用运行中的桌面端时，以桌面端的数据目录为准。`system/init` 帧的 `memory_mode` 可用于记录实际分组。SOPFlow 专用执行入口暂不接受非默认记忆模式。

```bash
bench=${BENCH_ROOT:?请设置已预置测试数据的目录}
for mode in native hindsight off; do
  ginno exec --no-attach --home "$bench/$mode" --memory-mode "$mode" -- "查询之前保存的测试机编号。找不到就说未知。"
done
```

对照前请在两组记忆里分别预置相同事实，空库只适合检查未命中行为。独立实验目录请放在仓库外。

## 环境变量

| env | 必填 | 说明 |
|---|---|---|
| `GINNO_EXEC_BASE_URL` | 进程内模式是 | OpenAI 兼容端点（等价 claude 的 ANTHROPIC_BASE_URL） |
| `GINNO_EXEC_API_KEY` | 进程内模式是 | API key |
| `GINNO_EXEC_MODEL` | 进程内模式是 | 模型 id；同时钉死内部一切模型路由（agent 绑定/摘要/分类器都解析到它） |
| `GINNO_EXEC_MAX_OUTPUT_TOKENS` | 否 | 输出预算；默认 0 = 不传 max_tokens，由端点自决 |
| `GINNO_EXEC_TIMEOUT_S` | 否 | （provider 层超时；流级看门狗另有 `GINNO_CHUNK_TIMEOUT_S`，exec 已默认抬到 1200s） |
| `GINNO_EXEC_NO_ATTACH` | 否 | `=1` 时绝不探活 `127.0.0.1:8787`（测试断言覆盖：`tests/unit/test_cli_exec_contract.py::test_no_attach_never_probes_sidecar`） |
| `GINNO_EXEC_HOME` | 否 | 等价 `--home`；`--home` 优先 |

`GINNO_FAKE_LLM=1`（+ `GINNO_FAKE_LLM_SCRIPTS=<json>`）切换到脚本化假模型，
整条链路零网络——全部测试都跑在这条缝上。

## 两种运行模式（自动选择）

- **远端（attach）**：本地有 Ginno app 在跑（`127.0.0.1:8787` 探活成功）就连它，
  走 REST + WS——用 app 现成的 provider/会话状态（含个人记忆）。此模式下
  `GINNO_EXEC_*` 三件套可缺省。
- **进程内（隔离）**：探不到 sidecar（或 `--no-attach` / `GINNO_EXEC_NO_ATTACH=1`）
  时的默认。隔离 home、env 合成 provider、无个人记忆。benchmark / Multica
  runtime 走这条路，env 三件套必填（缺失 → exit 2）。

## stdout 帧目录（claude-code stream-json 兼容 JSONL）

一行一帧，立即 flush：

| type | subtype | 何时出现 |
|---|---|---|
| `system` | `init` | 会话就绪；带 `session_id` / `model` / `cwd`（远端模式另有 `attached` / `port`） |
| `assistant` | — | 每个 turn 一条：`message.content` = text 块 + tool_use 块（**input 是真实参数**）+ 本 turn usage |
| `user` | — | assistant 帧之后（仅有工具调用的 turn）：`message.content` = `tool_result` 块，按 `tool_use_id` 对应 |
| `system` | `subagent_spawned` | 内部 spawn 事件；带 `session_id` / `goal` |
| `system` | `subagent_status` | 子代理状态迁移；带 `session_id` / `status` / `title` |
| `system` | `error` | 引擎级 turn 错误（engine `error` 事件直译） |
| `system` | `settle_timeout` / `remote_timeout` / `remote_error` | 收尾阶段的部分状态，附诊断字段 |
| `result` | `success` / `error_deterministic` | **终帧，必有**。字段：`is_error` / `duration_ms` / `duration_api_ms` / `num_turns` / `session_id` / `text` / `preview`（200 字符）/ `error` / `usage`（全 subagent 树汇总） |

tool_result 的 `content` 是引擎 WS 帧里的工具输出文本，超过 4000 字符会被
引擎截断（`TOOL_OUTPUT_WS_LIMIT`，截断尾巴标注总长度）。未跑完/被 permission
拒绝的工具调用没有带 id 的 tool.end，转录层**不虚构**对应 tool_result。

崩溃安全：`_run` / `_run_remote` 抛出的任何未捕获异常也 emit 一条
`{"type":"result","subtype":"error_deterministic","is_error":true,"error":...}`
终帧再以非零码退出——harness 永远拿得到终态，不必靠超时兜底。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | turn 成功（`result.is_error=false`） |
| 1 | turn 失败：引擎报错（session `last_error`）、未捕获异常崩溃、Ctrl-C（130：KeyboardInterrupt） |
| 2 | usage/配置错误：缺 `GINNO_EXEC_*` 三件套（进程内模式）、`--prompt-stdin` 与 `--` 冲突、缺任务指令、argparse 用法错误 |

## 隔离性与 `--home` 持久化

默认每次 exec 取一个**临时 GINNO_HOME**——个人记忆/桌面状态天然不加载，
benchmark 的 diff 捕获不会把 home 当改动。显式 `--home DIR`（或
`GINNO_EXEC_HOME`）时全部状态落在该目录：

- `settings.json` — 合成 settings（唯一 exec provider）
- `projects/<slug>/sessions/<session_id>.jsonl` — LangGraph checkpointer（追加式日志；
  旧版 `.json` 仍可读）
- `usage/requests-YYYY-MM-DD.jsonl` — token 账本

同一 `--home` 二次 exec 后，上一会话仍可按 `session_id` 从 meta 索引找回
（v2 `--resume` 的地基）。测试：`tests/e2e/test_cli_exec.py::test_exec_home_persistence`。

`--cwd` 注册进 context folder 库按 resolved path 幂等：重复 exec 同一目录
不膨胀 folder 库（这一点与 home 隔离无关，保持既有行为）。

## 安全现状（headless 语义）

- **`bypass_permissions=True`**：headless 无人值守，permission park 没人应答，
  必须放行所有工具调用——即 exec 模式下**所有工具都不经确认直接执行**。
  只能把 `--cwd` 指向可信目录；不要在多租户/不受信工作区上跑。
- **`external_agents_enabled=False`**：不委托外部 CLI（claude-code/codex），
  只跑 Ginno 内置 subagent——headless 度量的是 Ginno 自己，也避免把任务
  二次转发给本机其它 agent。
- **`ask_user` 关闭**：set_interactive(False)，模型必须自决，不会挂起等输入。

## v2 预留（本期未实现）

- `--resume <session_id>`：从 `--home` 加载既有会话线程继续执行；帧格式不变，
  `result.session_id` 保持不变（Multica 对任务的追加评论传这个）。
- `ginno exec --list-models`：查配置端点 `/v1/models`，打印 JSON 数组。
- ACP（Agent Client Protocol）stdio adapter：仅在需要交互式多轮时再做。

## 跨设备会话同步（`ginno sync`，实验）

两台机器通过 Tailscale 配对后，可把会话作为独立副本发到对方并继续对话，
macOS 与无桌面 Linux 通用。用法、安全边界与当前限制见
[docs/design/session-sync-p0.md](design/session-sync-p0.md)。快速开始：

```bash
ginno sync doctor && ginno sync serve            # 两端都运行
ginno sync pair invite        # A：打印邀请码并等待
ginno sync pair join          # B：粘贴邀请码
ginno sync send --session <id> --to <设备名>   # A 发送
ginno sync inbox && ginno sync accept <编号>    # B 接受
```

源会话之后又聊了几轮，想让对方的副本跟上（不新建会话）：

```bash
ginno sync send --session <id> --follow --to <设备名>
```

只想让对方看、由这台设备继续推进——对方那份是只读的，要接手就自己 `/fork`：

```bash
ginno sync send --session <id> --mirror --to <设备名>
```

不想每聊完一轮手动发一次：

```bash
ginno sync send --session <id> --mirror --auto --to <设备名>   # 之后每回合结束自动同步
ginno sync auto-send --session <id> --off                      # 关闭
```

对方需要开启自动接收（`ginno sync auto-accept on`），否则会停在它的收件箱里。

要换一台设备接着做（比如出门前把 Mac 上的会话交给 Linux 机器）：

```bash
ginno sync send --session <id> --handoff --to <设备名>   # 对方接受后由对方执行，这边变为只读
ginno sync send --session <id> --handoff --to <原设备>   # 在对方机器上执行：交回，落回原会话
ginno sync reclaim --session <id>                       # 对方联系不上时单方面接回（对方下次通信时自动让出）
```

要连同用户上传的附件一起带过去（只带 `uploads/`，单个 ≤10 MB，总量 ≤50 MB；默认不带）：

```bash
ginno sync send --session <id> --follow --files --to <设备名>
```

人回到了这台设备、但想让对方继续执行（文件都在那边）：

```bash
ginno sync run --session <id> --prompt "继续把测试补完"      # 在这里打字，由持有方执行；这里的副本跟进到最新
```


装了桌面版的机器直接用 **设置 › 数据 › 设备与同步**；命令行检测到桌面版在管理同一个数据目录时
会自动改为通过它操作。无桌面 Linux 常驻：`ginno node --sync-only`（systemd 示例见上面的设计文档）。
