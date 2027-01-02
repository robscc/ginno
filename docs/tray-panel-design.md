# 菜单栏富面板（Rune tray panel）· 设计

macOS 托盘左键打开原生富面板。**唯一实现是 Rune helper 进程**（2026-12-20 起）：
`crates/tray-panel-helper` 用 Rune 渲染，`apps/desktop/src/rune_panel/` 负责生命周期与
数据。进程内 objc2/AppKit 面板（`apps/desktop/src/tray_panel/`，2026-12-19 方案）已整体
删除，`objc2` / `objc2-foundation` 直接依赖随之移除；`objc2-app-kit` 只保留
`voice_shortcut.rs` 的 `NSEvent` 面。右键菜单不变（悬浮窗开关仍是第一项）。

- 历史方案与测试方案（objc2 时期，40 条编号用例）：Obsidian
  `Ginno/Raw/2026-12-19-菜单栏富面板-objc2-AppKit-技术方案与测试方案` 及补充一（像素皮肤）。
  其中皮肤 token（暗 / 亮 / 像素）已移植到 helper 的 `Kit`。
- 本文记录**落地决策与实证**，改这个模块前先读 §2。

## 1. 范围与分期

| 阶段 | 内容 | 状态 |
|---|---|---|
| P0 | helper 成为唯一入口；objc2 面板删除；运行页签（运行会话 / 后台任务 / 待决策）、真实数据摘要（`/api/tray/running`、`/api/tray/sessions`、`/api/usage/overview`）；主题（暗 / 亮 / 像素）；中英文 | 已落地 |
| P1 | 会话页签：最近会话（标题 / 模型 / agent）、点行打开；停止运行中的会话 / 任务 | 已落地 |
| P2 | 用量页签：今日 KPI（输入 / 输出 / 请求 / 缓存命中）、最近 7 天柱条、模型分布（路由） | 已落地 |
| P3 | 打包：helper 进 `bundle.resources`（`make app` → `tray-panel-helper-bundle` 打 release 版 → `apps/desktop/resources/ginno-tray-panel-helper`，经 `--config tauri.package.conf.json` 叠加进 `bundle.resources`（基础配置不列它，避免新 checkout 的 `cargo check` 因资源缺失失败））；辅助功能审计；减少动效 | 打包已落地；审计与动效未开始 |

## 2. 关键决策（都有实证）

| 决策 | 依据 |
|---|---|
| 两个进程、两个事件循环：Rune 的 AppKit loop 在 helper，壳保留 tao/Tauri 的 loop | 一个进程只有一个主线程；Rune `App` 与 Tauri 不能同进程共存 |
| 面板 = `App::overlay(OverlaySpec)` + `KeyPolicy::OnDemand` + `El::on_escape` | `KeyPolicy::OnDemand`：点击面板内才拿键盘，显示本身不抢焦点；`Shell::Close`（`tx.close_window()`）对 overlay 即隐藏（`any_host.rs`），`keep_running` 保住进程 |
| helper 自己隐藏（Escape）时回传 `helper: action dismiss` | 协议没有「查询可见性」；壳的 visible 镜像若不同步，下一次点击会误发 `close`，用户需点两次 |
| 外点关闭：helper 自己装全局鼠标按下监听（复用 Rune 的 `rune_host::platform::macos::MouseMonitors`，不手写 ObjC） | `overlay/init.rs::deliver_outside_press` 带 `cfg(all(unix, not(macos…)))`，当前 Rune revision 在 macOS 不投递 `on_outside_press`。全局监听只收到「发给别的进程」的事件（面板内点击是本地事件，根本不进全局回调），所以任何报告都是面板外点击；菜单栏区域留给托盘点击（见下），其它一律隐藏并向 stderr 发 `helper: action dismiss`，壳的可见性镜像随之更新（与 Escape 同一条路）。监听由 helper 进程持有，壳侧零代码、零 ObjC |
| 外点关闭必须豁免菜单栏区域 | 托盘图标属于壳进程，点它的鼠标按下同时会触发壳的 toggle（`tray.rs` 的 Left Down）。若 helper 也把它当外点隐藏并先回 `dismiss`，壳读到的镜像已是 hidden，toggle 会发 `open` 把面板又打开（点击托盘变成关不掉）。按屏幕 `NSScreen.visibleFrame` 顶边（自动隐藏菜单栏时取屏幕顶部 40pt）判定菜单栏带，落在带内的按下不处理；托盘点击只走壳的 toggle。判定逻辑是纯函数（`src/outside.rs`），有单测 |
| 组件只用 `rune-kit`（`TabStrip` / `ListRow` / `Button` / `IconButton` / `Badge`），token 只用 `rune_theme_opencode::kit(dark)` | OpenCode Desktop 的做法：组件读语义 token，主题 crate 供值；不自绘控件、不写裸颜色 |
| 列表行 `.key("<prefix>-<id>")`，不用下标 | Rune retained tree 以 key 为兄弟间身份；按下标 key 会在数据刷新时错位（hover / focus / scroll anchor 漂移） |
| 像素皮肤 = OpenCode 亮色 metrics + Ginno 纸墨色 | `Kit::from_palette` 的字号/控件尺寸与 OpenCode 不同，会导致布局随皮肤变；复用亮色 Kit 再覆盖 `c.*` 与 `radius`，三套皮肤 a11y 树逐字节一致（测试钉住） |
| TabStrip 必须显式 `viewport_width` | 视图内拿不到父宽，默认每个 tab 占 224pt 上限并横向滚动（a11y 树 bounds 实测 3×224 > 316） |
| 运行页和菜单栏使用同一计数口径 | `/api/tray/running` 按会话 ID 去重，加上仍在运行的后台任务（含 detached）。主回合和侧问并行只计一次，子代理独立计数。暂停等答的会话单列“待处理”，不计入“运行中”。旧运行时返回 404 时回退 `/api/running`，退出确认逻辑不变 |
| 面板内完整展示运行列表 | 顶部统计全部运行行。待处理优先，其次是主会话、后台任务、子代理。每行显示类型和短 ID，同名也可区分。超出可见区在列表内滚动，页签和底部入口固定。侧问单独运行时从会话内控制，面板不提供会误停主回合的操作 |
| 面板可见时持续核对状态 | 会话数或任务数变化即刷新，即使总数不变。每轮结束 5 秒后主动刷新，隐藏后停刷。隐藏期间数量变化则清除过期行及其停止操作，重开时重新加载 |
| sidecar 不可达 = `failed`（Offline） | 没有成功记录时显示“运行时未响应”。部分请求失败时保留对应分区的上次结果并提示“数据过期”，首次失败 1 秒后再试，持续失败回到 5 秒间隔 |
| 摘要不含会话正文 | 协议只有 id / 标题 / 模型 / agent / 计数；`data.rs` 的 DTO 是端点的严格子集 |
| 左键的 helper 不可用 → 打开主窗口并写 shell.log | 旧行为（objc2 回退）已不存在；「点击无反应」最差。30s 冷却内不再重复付启动预算（`RETRY_COOLDOWN`） |
| 主题三项上报：偏好 + 系统明暗（命令名沿用 `tray_panel_shell_set_theme`） | 偏好存在 webview localStorage（壳读不到）；像素皮肤恒为浅色底，只传明暗会把它压成浅色。前端按此名调用，改名无收益 |
| 面板定位 = `OverlayPlacement::AtPointer((-SIZE.0 / 2, 18))` + `DisplayTarget::UnderPointer` | 旧配置 Edge/Top + `End` + `inset 12` + `margin 16` 把面板钉在屏幕右上角：位于托盘图标右侧且顶边压进菜单栏（用户实测「不在 trayicon 下面」）。托盘左键点击时指针就在图标上，macOS 的 `AtPointer` 用 `NSEvent::mouse_location` 折算到指针所在屏幕的局部逻辑点，横向居中、纵向压在菜单栏下（实测：指针 (1475,14)，面板 bounds x=1305 y=32 w=340 h=380，菜单栏底 30） |
| 页签用 `TabItem::icon` 给每个页签配 leading icon | `TabStrip` 即使没给 icon 也保留 16pt lead 槽并画一个空圆角占位框——用户看到「运行/会话/用量左边方框没有 icon」即此；补 `TERMINAL` / `COMMENT` / `WINDOW_ANALYTICS` 后占位换成真图标 |
| CJK 回退显式注册 `script_fallback(*b"Hani"\|*b"Hans", "PingFang SC")`；小字号上调（`ty.small` / `small_medium` 11→12，去 0.05 tracking） | 不注册时 Rune 的 OS 回退在本机选中隐藏字体 `.PingFang UI SC`（headless `--tree` 的 `textStyle.family` 实证），与主窗口的 `PingFang SC` 不一致、字重观感发重；11pt 中文在 1x 屏（1080p）上发挤。显式注册后中文走可见 PingFang SC，Latin 仍是主题 Inter，行标题 / 说明 / 按钮标签统一 12pt |

## 3. 模块

```
crates/tray-panel-helper/          独立 crate（不入 workspace，toolchain 1.99.1 = Rune revision）
├── src/protocol.rs                行协议解析（纯函数）+ Action 的 stderr 行格式
├── src/panel.rs                   retained state（Panel）+ view；scene() 供 headless
├── src/outside.rs                 外点关闭的纯判定（屏幕 rect → 是否菜单栏带）+ 单测
├── src/main.rs                    App（字体 = 主题字体）、overlay、stdin/socket 读取线程、全局鼠标监听
├── scripts/press.json             headless --script：tabs → 行 → 停止 → 三按钮 → Escape
└── tests/headless_panel.rs        Rune headless Runtime 驱动的集成测试（25 例）
apps/desktop/src/rune_panel/
├── mod.rs                         toggle / 回退 / 数据拼装（build_data 纯函数）/ 动作桥
├── helper.rs                      子进程 + Unix socket 生命周期（/bin/sh 替身单测）
├── protocol.rs                    编码半边（字节级单测）+ stderr 动作解析
└── data.rs                        sidecar DTO（全字段 default）+ 拉取（900ms）+ stop POST
```

纪律：壳里**没有** UI 代码；三个摘要请求在刷新线程内共用一轮连接，完成后释放，避免下次打开时复用已失效的连接。一条
`data` 行完整重发（helper 整体替换状态）。

## 4. 协议

一行一个 JSON 对象（UTF-8，`\n` 结尾），socket 每连接一行、回 `ok` / `err …`：

```text
{"cmd":"open"} | {"cmd":"close"}
{"cmd":"theme","theme":"dark"|"light"|"pixel-desktop"}
{"cmd":"lang","lang":"en"|"zh"}
{"cmd":"data","status":"idle|running|waiting|failed","session":"…",
 "tokens":{"input":…,"output":…,"calls":…,"cache_hit_ratio":…,"daily":[{"date":"YYYY-MM-DD",…}]},
 "sessions":[{"id","title","status","model","agent","updated"}],
 "running":[{"id","title","kind":"session|subagent|side_question|task","status":"running|waiting"}],
 "models":[{"provider","model","input","output","calls"}]}
```

helper → 壳（stderr）：`helper: action tasks | main-window | quit | dismiss |
open-session <id> | stop-session <id> | open-schedule-run <id> | open-task <id> | stop-task <id>`。壳对 id 做白名单校验（ASCII 词字符 + `-_.`，≤128），
其它 stderr 行只是诊断。wire 上没有 `quit`：退出由壳 SIGKILL。

运行页签按行类型分流。点会话回原会话，点计划执行记录进入相应回放，点后台任务进入 `/tasks?task_id=<id>` 并展开日志。停止按钮只调用对应对象的停止接口，保持面板打开。底部“任务中心”继续打开运行总览。

## 5. 测试

- helper：`cd crates/tray-panel-helper && cargo test`（需 1.99.1）——协议单测 + headless
  Runtime 集成：场景 空/运行/等待/失败、三个页签、三套主题树一致、中英文、三按钮、
  停止 vs 打开不串、Escape → `Shell::Close`、行 key 跨刷新/重排稳定、7 天柱条与模型分布。
- helper headless 产物：`GINNO_TRAY_PANEL_SCENE=<scene> cargo run -- --window panel --snap x.png
  --tree x.json`、`--script scripts/press.json --frames 70`（stderr 出 6 行 action）。
- 壳：`cargo test --lib rune_panel`（编码字节、`parse_action` 拒绝清单、`build_data` 四条
  降级路径、helper 生命周期：启动超时 / 冷却 / 崩溃重启 / dismiss 镜像）。
- 壳的 `cargo fmt --check` / `cargo check` 在 CI rust job。
- **真实 GUI 未验证**：以上全部是 headless（无 GPU 窗口）。真机矩阵（主题 × 显示器 ×
  菜单栏位置、Escape 实际收键、helper 冷启动耗时）待人工验收。
