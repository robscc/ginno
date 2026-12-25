# tray-panel-helper — Rune 托盘面板

用 [Rune](https://github.com/anomalyco/rune)（固定 revision
`c0c6c65f1516458136389c8c93b66e73a67eea2a`）渲染的 Ginno 菜单栏面板（macOS 左键），
由桌面壳（`apps/desktop/src/rune_panel/`）以独立进程启动、经 Unix socket 驱动。
设计文档：`docs/tray-panel-design.md`。

- 组件全部来自 `rune-kit`（`TabStrip` / `ListRow` / `Button` / `IconButton` / `Badge`），
  token 来自 `rune-theme-opencode`（暗 / 亮）+ 纸墨色像素 Kit——不手绘控件、不写 ObjC。
- 340×380 pt：固定单屏，无内部滚动；标题 + 状态徽标（空闲 / 运行中 / 待决策 / 离线）；三个页签
  **运行**（运行会话 / 后台任务 / 待决策，每行可停止、点行打开会话）、
  **会话**（最近 4 条，点行打开）、**用量**（今日 KPI / 最近 7 天 / 模型分布）；
  底栏 任务中心 / 主窗口。中英文随壳的 `lang` 命令。
- retained state（`Panel`）+ `El::on_press`；行以 `running-<id>` / `session-<id>` 为 key，
  数据刷新 / 重排不丢节点身份。
- overlay：`App::overlay` + `KeyPolicy::OnDemand` + `El::on_escape`——点进面板后 Escape
  关闭；外点关闭由 helper 自己装的全局鼠标按下监听完成（复用 Rune 的
  `MouseMonitors`，不手写 ObjC；菜单栏区域留给托盘点击，见 `src/outside.rs` 与设计文档 §2）。

## 协议

一行一个 JSON 对象（UTF-8，`\n` 结尾），stdin 与 Unix socket 同格式：

```text
{"cmd":"open"} | {"cmd":"close"}
{"cmd":"theme","theme":"dark"}          // dark | light | pixel-desktop
{"cmd":"lang","lang":"en"}              // en | zh
{"cmd":"data","status":"running","session":"sess-42",
 "tokens":{"input":12400,"output":3910,"calls":27,"cache_hit_ratio":0.62,
           "daily":[{"date":"2026-12-20","input":1,"output":2,"calls":3}]},
 "sessions":[{"id":"s1","title":"…","status":"chat","model":"…","agent":"…","updated":1734691200}],
 "running":[{"id":"s1","title":"…","kind":"session","status":"running"}],
 "models":[{"provider":"openai","model":"gpt","input":10,"output":5,"calls":2}]}
```

- `status`：`idle` | `running` | `waiting` | `failed`（缺省 idle；`failed` = 壳读不到 sidecar）
- `tokens` 所有字段可缺省；缺 `cache_hit_ratio` 时卡片显示 `—`；`daily` 缺省为空
- `data` 只是摘要（id / 标题 / 计数），**不含会话正文**；每次整包重发，helper 整体替换
- 坏行只打 `helper: …` 到 stderr，不会杀进程（旧/新 Ginno 发未知字段时安全）
- **退出不由该面板提供**：宿主仍可通过系统生命周期自行 SIGTERM
- 按钮动作回传 stderr：`helper: action tasks | main-window | quit | dismiss |
  open-session <id> | stop-session <id>`（`dismiss` = Escape 自隐藏，壳据此同步可见性镜像）

socket 模式：`--socket <path>`，每条连接读一行、回一行 `ok` 或 `err …`。

## 构建与运行

```sh
make tray-panel-helper          # dev 调试：= cd crates/tray-panel-helper && cargo build（target/debug）
make tray-panel-helper-bundle   # 打包用：cargo build --release + 拷到 apps/desktop/resources/
cd crates/tray-panel-helper && cargo run -- --socket <GINNO_HOME>/run/tray-panel.sock
```

`make app` 会跑 `tray-panel-helper-bundle`，并通过 `--config tauri.package.conf.json`
叠加 `bundle.resources`
把 release 版收进 `Ginno.app/Contents/Resources/resources/ginno-tray-panel-helper`，
桌面壳的发现梯子第一跳（resource_dir/resources）即命中；dev 模式下壳直接找本目录
`target/debug`（`make tray-panel-helper` 后重启 Ginno 即可，无需打 release）。

⚠️ 必须在 `crates/tray-panel-helper/` 目录下跑 cargo：该目录的 `rust-toolchain.toml`
钉 1.99.1（与 Rune 该 revision 一致）。stable 1.97 解析不了 Rune 的
`crates/rune/Cargo.toml`，而 cargo 会把它误报成 `no matching package named rune`。
rustup 按 cwd 找 toolchain 文件，从仓库根用 `--manifest-path` 会绕过它。

`rune-kit` / `rune-theme-opencode` 是 Rune 仓库的 workspace 成员，以**同一 git URL +
同一 rev** 引用（cargo 共用一个 checkout，三者不可能漂移）。`rune-kit` 关默认特性：
190 种语言的语法高亮和 studio 控件对一个 340pt 面板是死重量。

## Headless 验证（不开窗、确定性）

Debug 构建自带 Rune headless CLI；headless 运行不读 stdin / 不建 socket。

```sh
cd crates/tray-panel-helper
cargo test                                   # 单测 + headless Runtime 集成测试（25 例）
export GINNO_TRAY_PANEL_SCENE=running     # idle | running | waiting | failed | sessions | usage | light | pixel | zh
cargo run -- --window panel --snap target/panel.png
cargo run -- --window panel --tree target/tree.json
cargo run -- --window panel --script scripts/press.json --frames 70
```

- `--window panel` 选中 overlay（key `panel`）。`--tree` 带的是输出文件路径。
- 场景用环境变量而不是 Rune 的 `--scene`：overlay 自己持有 state，`--scene` 只作用于宿主
  窗口的 state，对 overlay 无效（`main.rs` 的 `SCENES` 也登记了一份，供 `--list-scenes`）。
- `--script` 依次：会话页签 → 点会话行 → 用量页签 → 运行页签 → 停止任务 → 任务中心 →
  主窗口 → Escape；stderr 出 5 行 `helper: action …`；末事件在 t=0.9s，
  `--frames` 要 >54。`--script` 的 key 名用 DOM 名（`"name": "Escape"`）。

## 布局

```
crates/tray-panel-helper/
├── Cargo.toml              # 独立 crate（同 mod-broker，不入任何 workspace）；rune / rune-kit / rune-theme-opencode 同 rev
├── rust-toolchain.toml     # 1.99.1，与 Rune 一致
├── src/protocol.rs         # 行协议：纯函数解析 + 单测
├── src/panel.rs            # Panel state + view（key 稳定，供 headless 定位）；scene()
├── src/main.rs             # windowless+accessory App、overlay、stdin/socket 读取线程、场景 env
├── scripts/press.json      # headless --script
└── tests/headless_panel.rs # Runtime 驱动的集成测试
```

元素 key（`--tree` / 测试用）：`panel` `header` `title` `status` `session`（仅壳给了会话时）
`tabs` `t-running` `t-sessions` `t-usage`（TabStrip 的 `t-<id>`）`card-running`
`running-<id>` `stop-<id>` `offline` `empty` `card-sessions` `session-<id>` `card-usage`
`stat-input` `stat-output` `stat-calls` `stat-cache` `week` `bar-<date>` `wd-<date>`
`model-<n>` `actions` `btn-tasks` `btn-main-window`。
