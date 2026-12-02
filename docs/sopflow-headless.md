# SOPFlow 调用 Ginno

SOPFlow 客户端可以通过 `ginno exec` 向同一 macOS 用户下运行的 Ginno Runtime 交办任务。CLI 复用 Runtime 的模型、会话和工具权限。桌面窗口可以关闭。若应用已完全退出，可单独启动 `ginno-runtime` 服务，沿用同一个 `GINNO_HOME` 和 `GINNO_RUNTIME_PORT`。Runtime 未运行时，预检返回 `runtime_unavailable`。

## 领单前预检

从本机已配对的 Runner 取得设备 ID、PA ID 和本机授权目录。路径使用绝对路径。这个命令可在拿到派发 ID 前执行，无须提供任务正文。

```bash
ginno exec --preflight \
  --sopflow-runner "$device_id" --sopflow-agent "$pa_id" \
  --cwd "$approved_directory" --access ro
```

Runtime 读取 `~/Library/Application Support/SOPFlow/Runner/<device-id>.json` 的 `directories[PA_ID]`，核对本机文件 URL 与请求目录的规范路径。目录和授权文件须归当前用户持有，授权文件拒绝符号链接和组或其他用户可写的模式。既有 SOPFlow 目录记录按 `ro` 处理。需读写时，SOPFlow 应在本机用户明确授权后将该 PA 的级别持久化为 `directoryAccess[PA_ID] = "rw"`，同时保留 `directories`。现有客户端若重新保存配置会丢掉未知字段，应在适配版本中增加该字段的读写。服务端任务正文、`--cwd` 与 `--access` 参数只提出请求。

预检读取 Runtime 配置和本机授权，核对目录的可访问性。返回 `ready` 时可领单。预检不建立会话、不执行模型、不写交办账本，也不发起模型供应商联网探测。CLI 与 Runtime 需要使用同一个 Runtime 数据目录。非默认实例使用 `GINNO_RUNTIME_PORT` 与 `GINNO_HOME`，或在 CLI 侧用 `--home` 指定该实例的数据目录。Runtime 启动时创建仅本机用户可读的令牌，CLI 自行读取。

## 执行与续接

```bash
ginno exec --prompt-stdin \
  --sopflow-runner "$device_id" --sopflow-agent "$pa_id" \
  --cwd "$approved_directory" --access ro \
  --dispatch-id "$job_id" --title "$job_title" < "$prompt_file"
```

Swift 用 `Process` 的参数数组和标准输入管道传参。可用 PATH 上的 `ginno`，也可直接使用桌面包里的 `Ginno.app/Contents/Resources/resources/runtime/ginno-runtime`，两者均保留首个 `exec` 参数。任务正文上限为 1 MiB UTF‑8，标准输入用完即关闭写端。每次新任务使用 SOPFlow 原始交办 ID。一项任务的重试须保留 ID、目录、PA、权限级别和原任务正文。收到 `init` 后可以先记录 `session_id`，用同一个 ID 和正文重试时也可以带回这个 `session_id`。

对已有交办会话发起**新一轮**工作时，使用新的 `--dispatch-id` 并追加 `--resume "$session_id"`。Runtime 校验该会话由同一 Runner、PA、规范目录、目录身份和权限级别创建。目录重建、PA 变更以及普通桌面对话都需要新建交办会话。会话专属目录不会写入 Ginno 全局目录库。

只读档提供文件读取、搜索及现有人工提问能力，写入调用返回权限错误。读写档支持内置写入和 shell，沿用正在运行的 Runtime 的工具权限设置。内置文件工具限定在授权目录内，shell 从授权目录启动并具有本机进程权限。应仅将 `rw` 交付给允许本地执行命令的 PA。

扔掉回包、CLI 退出或再次启动 CLI 都使用原交办 ID。Runtime 在发出首个回执前持久化任务归属，运行中查询同一任务，完成后重放同一个终帧。若 Runtime 崩溃且无法确认任务是否产生副作用，返回 `execution_unknown`，由 SOPFlow 将其标为待核对。不要自动换一个 ID 重做。同一个 Runtime 数据目录须由一个运行实例管理。

## JSONL 回执

每行是独立 JSON。客户端用 `type` 区分帧。`result.text` 是完整助手最终正文，`preview` 仅供显示。示例省略与消费无关的字段。

```jsonl
{"type":"system","subtype":"init","attached":true,"dispatch_id":"job-42","session_id":"0123456789abcdef0123456789abcdef","turn_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
{"type":"result","protocol_version":1,"status":"success","is_error":false,"dispatch_id":"job-42","session_id":"0123456789abcdef0123456789abcdef","turn_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","text":"{\"output\":{\"verified\":true}}","error_code":null}
```

```jsonl
{"type":"result","protocol_version":1,"status":"failed","is_error":true,"session_id":null,"text":"","error_code":"directory_unavailable","error":"The requested directory is missing or unreadable."}
{"type":"result","protocol_version":1,"status":"awaiting_input","is_error":true,"dispatch_id":"job-43","session_id":"0123456789abcdef0123456789abcdef","turn_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","text":"","error_code":"approval_required","approval_kind":"permission_request"}
```

| exit | 状态或错误码 | SOPFlow 处理 |
|---|---|---|
| `0` | `ready` / `success` | 可领单或用完整正文交付 |
| `1` | `runtime_unavailable` / `directory_unavailable` / `permission_denied` | 显示缺失的运行条件并停止自动领单 |
| `1` | `session_unavailable` / `session_mismatch` / `session_busy` | 核对已有会话，忙碌时用原交办 ID 重试 |
| `1` | `dispatch_conflict` | 核对 ID 与正文、目录和执行身份 |
| `1` | `turn_failed` / `turn_stopped` / `incomplete_result` | 查看该会话的实际终态 |
| `1` | `execution_unknown` | 保留 ID，核对本机会话后决定如何处理 |
| `2` | `invalid_request` 或 CLI 参数错误 | 修正适配器的命令参数 |
| `3` | `approval_required` / `input_required` | 让用户在 Ginno 会话中处理，再用同一个交办 ID 读回执 |

`--settle-timeout` 在此模式下表示 CLI 最长等待时间。进程退出时 Runtime 可以继续处理原交办。旧版基准测试和 Multica 调用只传原有参数，继续使用 [原有 headless 契约](headless.md)。SOPFlow 适配器以 `--preflight` 和 `protocol_version: 1` 检测支持。旧桌面版本回报 `runtime_unavailable` 时需要更新 Runtime。
