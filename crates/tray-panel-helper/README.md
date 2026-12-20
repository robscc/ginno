# tray-panel-helper — Rune 托盘面板原型

用 [Rune](https://github.com/anomalyco/rune)（固定 revision
`c0c6c65f1516458136389c8c93b66e73a67eea2a`）渲染的 Ginno 深色托盘面板：

- 标题 + 运行状态（Idle / Running / Waiting 圆点与文字）、当前 session
- Tabs：`Usage` / `Tasks`
- Token 卡片：Input / Output / Calls / Cache 命中率
- 三个按钮（Rune `El::on_press`）：任务中心 / 主窗口 / 退出

**原型边界**：只做协议和 UI，**不接 Ginno 壳**。按钮按下只记录动作并打到
stderr（`helper: action tasks|main-window|quit`），不真的开窗/退出。无 WebView、无 objc2。

## 协议

一行一个 JSON 对象（UTF-8，`\n` 结尾），stdin 与 Unix socket 同格式：

```text
{"cmd":"open"}
{"cmd":"close"}
{"cmd":"theme","theme":"dark"}          // dark | light
{"cmd":"data","status":"running","session":"sess-42",
 "tokens":{"input":12400,"output":3910,"calls":27,"cache_hit_ratio":0.62}}
```

- `status`：`idle` | `running` | `waiting`（缺省 idle）
- `tokens` 所有字段可缺省；缺 `cache_hit_ratio` 时卡片显示 `—`
- 坏行只打 `helper: …` 到 stderr，不会杀进程（旧/新 Ginno 发未知字段时安全）
- **wire 上没有 `quit`**：退出只走面板按钮（宿主自己 SIGTERM 即可）

socket 模式：`--socket <path>`，每条连接读一行、回一行 `ok` 或 `err …`。

## 构建与运行

```sh
make tray-panel-helper          # = cd crates/tray-panel-helper && cargo build
cd crates/tray-panel-helper && cargo run -- --socket ~/.ginno/run/tray-panel.sock
```

⚠️ 必须在 `crates/tray-panel-helper/` 目录下跑 cargo：该目录的 `rust-toolchain.toml`
钉 1.99.1（与 Rune 该 revision 一致）。stable 1.97 解析不了 Rune 的
`crates/rune/Cargo.toml`，而 cargo 会把它误报成 `no matching package named rune`。
rustup 按 cwd 找 toolchain 文件，从仓库根用 `--manifest-path` 会绕过它。

## Headless 验证（不开窗、确定性）

Debug 构建自带 Rune headless CLI；headless 运行不读 stdin / 不建 socket。

```sh
cd crates/tray-panel-helper
cargo test                                   # 单测 + headless Runtime 集成测试
export GINNO_TRAY_PANEL_SCENE=running     # idle(默认) | running | light | tasks
cargo run -- --window panel --snap target/panel.png
cargo run -- --window panel --tree target/tree.json
cargo run -- --window panel --script scripts/press.json --frames 40
```

- `--window panel` 选中 overlay（key `panel`）。`--tree` 带的是输出文件路径。
- 场景用环境变量而不是 Rune 的 `--scene`：overlay 自己持有 state，`--scene` 只作用于宿主
  窗口的 state，对 overlay 无效。
- `--script` 依次 tap 两个 tab、点三个按钮，stderr 出现三行
  `helper: action tasks|main-window|quit`；末事件在 t=0.5s，`--frames` 要 >30。

## 布局

```
crates/tray-panel-helper/
├── Cargo.toml              # 独立 crate（同 mod-broker，不入任何 workspace）；rune 固定 rev
├── rust-toolchain.toml     # 1.99.1，与 Rune 一致
├── src/protocol.rs         # 行协议：纯函数解析 + 单测
├── src/panel.rs            # Panel state + view（key 稳定，供 headless 定位）
├── src/main.rs             # windowless+accessory App、overlay、stdin/socket 读取线程、场景 env
├── scripts/press.json      # headless --script
└── tests/headless_panel.rs # Runtime 驱动的集成测试
```

元素 key（`--tree` / 测试用）：`panel` `header` `title` `status` `status-dot` `status-label`
`session` `tabs` `tab-usage` `tab-tasks` `card-tokens` `card-title` `stat-input` `stat-output`
`stat-calls` `stat-cache` `card-tasks` `actions` `btn-tasks` `btn-main-window` `btn-quit`。

## 下一步（接壳时）

1. Ginno 壳以子进程启动 helper，注入 `--socket`；tray 点击 → `{"cmd":"open"}`。
2. 按钮动作回传：helper 把 `action` 写到 stdout（当前只 stderr），壳订阅后执行开窗/退出。
3. `data` 由壳从 `/api/usage/overview` 拉取后转发；面板本身不发 HTTP。
