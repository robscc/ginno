# 菜单栏富面板（tray_panel）· 设计

> **状态（2026-12-20）：已下线。** 本文描述的 objc2/AppKit 进程内富面板
> （`apps/desktop/src/tray_panel/`）已从桌面壳删除：完整控件树在渲染阶段会终止
> 桌面壳（9f9cc4ca），且与 Rune helper 面板重复。macOS 左键现在只走 Rune
> helper（`apps/desktop/src/rune_panel/` → `crates/tray-panel-helper/`），helper
> 缺失 / 启动失败 / 死亡时回退托盘原生 NSMenu。本文仅作历史方案与探针记录保留；
> 数据层 DTO（`UsageOverview` / `Fetch`）已迁入 `rune_panel/data.rs`。

macOS 托盘左键从一个原生 `NSMenu` 换成原生富面板：Rust + AppKit（objc2），进程内，
不走 Tauri webview。右键菜单不变（悬浮窗开关仍是第一项）。

- 产品方案与测试方案（完整版，含 40 条编号用例）：见 Obsidian
  `Ginno/Raw/2026-12-19-菜单栏富面板-objc2-AppKit-技术方案与测试方案` 及补充一（像素皮肤）。
- 本文只记录**落地决策与实证**，改这个模块前先读 §2。

## 1. 范围与分期

| 阶段 | 内容 | 状态 |
|---|---|---|
| P0 | 非激活 NSPanel 开合 / 定位 / 外点关闭；三套皮肤；一张真数据 KPI 卡；底栏三个动作；主题上报 | 已落地 |
| P1 | 「运行」页签：运行会话卡、待决策标记、停止 | 未开始 |
| P2 | 「用量」「路由」页签：筛选、KPI、堆叠图、明细 | 未开始 |
| P3 | 「会话」页签：搜索、置顶 / 最近；图标路径解析；无障碍；减少动效 | 未开始 |

## 2. 关键决策（都有实证）

| 决策 | 依据 |
|---|---|
| 弹窗用**非激活 NSPanel**，不用 NSPopover | 探针（objc2 0.6 / app-kit 0.3 同版本）：NSPopover 显示后 `NSApp.isActive` 无点击即变 `true`（抢焦点）；NSPanel 显示后 `isActive=false`、`isKeyWindow=false` |
| 面板内首次点击可被视图接收 | 同上探针：`mouseDown` 在未激活状态下直达内容视图 |
| 外点关闭用 `addGlobalMonitorForEventsMatchingMask`（鼠标） | 探针：真实外点触发监听；鼠标监听**不需要**辅助功能权限（键盘才需要） |
| 本应用其它窗口被点击 → 本地监听里比对 `window != panel` 收起 | 全局监听收不到本应用自己的事件 |
| `TrayIcon::rect()` = 物理像素、左上角原点 | tray-icon 0.25.1 `get_tray_rect`：逻辑点 × 窗口缩放，y 按**主屏像素高**翻转；往返换算探针 Δ=0.00 |
| `styleMask` / `level` 等用裸数值 | `0x80` NonactivatingPanel、`0x80\|0` Borderless、backing 2、level 101、collectionBehavior `1\|256`；均经探针实测 |
| 主题三项上报：偏好 + 系统明暗 | 偏好存在 webview localStorage（壳读不到）；像素皮肤恒为浅色底，只传明暗会把它压成浅色 |
| 主按钮底色 `accent_btn` ≠ `accent`（暗色） | 白字对暗色 `accent #8b5cf6` 仅 **4.23:1**（单测抓到）；降一档 `#7c3aed` → 5.70:1 |
| 像素皮肤运行绿只作图形 | `#227f62` 对像素纸色底 **4.43:1** < 文字门槛，≥ 图形门槛 3:1 |

## 3. 模块

```
apps/desktop/src/tray_panel/
├── mod.rs      入口导出；ThemePreference
├── geom.rs     纯几何：托盘矩形换算 + place()（单测钉住坐标口径）
├── fmt.rs      fmt_tokens（与前端 lib/format.ts 逐值一致）/ 千分位 / 百分比
├── palette.rs  三套皮肤（暗 / 亮 / 像素，token 原样移植）+ WCAG 对比度
├── state.rs    状态机（Hidden/Showing/Shown + generation + 150ms 去抖）
├── data.rs     sidecar DTO（全字段 default）+ 拉取（900ms 超时）
└── panel.rs    唯一碰 AppKit 的文件
```

纪律：AppKit 只在 `panel.rs`；主线程函数都带 `_on_main` 或经 `run_on_main_thread`；
HTTP 在后台线程，回主线程才碰 NSView；`Retained` 不跨线程。

## 4. 皮肤

| | 暗 | 亮 | 像素 |
|---|---|---|---|
| 外观模式 `Chrome` | `Blurred` | `Blurred` | `Flat` |
| 背景 | `NSVisualEffectView`（material 5 = Menu）+ 12pt 圆角 + 1pt 线 | 同左 | 纯色实底 + 1pt 框 + 2pt 圆角 + 右下 2pt 硬阴影 |
| 标题字体 | 系统 | 系统 | 等宽（与 web 品牌行范围一致） |
| appearance | 强制 DarkAqua / Aqua | | — |

未上报主题前按 `NSApp.effectiveAppearance`（名字含 `Dark` 判暗）取暗 / 亮，不会回退到像素。

验收用强制皮肤：以 `GINNO_TRAY_PANEL_SKIN=dark|light|pixel` 启动可强制面板皮肤
（优先级最高，仅影响本面板），用于真机矩阵逐套截图。

## 5. 前端接口

`invoke("tray_panel_shell_set_theme", { preference, systemIsLight })`，由
`apps/web/src/lib/themeInit.ts` 在主题应用时同步调用；失败吞掉（旧壳不认该 command）。

## 6. 测试

- 纯 Rust 单测（`cargo test --lib tray_panel`，编号 L1 对应产品方案的用例号）：
  几何 9、格式化 4、调色板 7、状态机 7、DTO 5、布局 2。
- 前端：`themeInit.test.ts`「shell theme report」2 例（断言包含，不断言最后一次调用：
  上报是同步发起，但前一个用例的调用会留在 mock 记录里）。
- 真机验收矩阵见产品方案 §5.5（主题 6 格 × 显示器 × 菜单栏 × …）。P0 的运行时行为由
  独立探针程序验证（`/Volumes/ext2/ginno-probe`，本地，未入库）。
