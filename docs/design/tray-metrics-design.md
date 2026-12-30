# 托盘多指标（menubar 两行标签）设计

日期：2026-12-26

## 目标

把顶栏托盘（macOS menubar）从单一 `▶N`（运行中 turn 数）升级为多指标两行显示：

```
┌─────────────────────┐
│ 🦆  🏃‍♀️2 ✨1        │  ← 第一行：运行中会话数 + 后台任务数
│     🔥1.2k/s        │  ← 第二行：token 总吞吐（in+out tok/s）
└─────────────────────┘
```

分层不变：Dock badge = `needs`（要你处理）；托盘 = busy/运行态（不打扰）。

## 为什么是位图而不是标题

Tauri `TrayIcon::set_title` 在 macOS 上最终是 `NSStatusItem.button.setTitle(NSString)`（见
`tray-icon 0.27 platform_impl/macos/mod.rs`），只能单行纯文本，无法换行/分栏/多色。
因此两行版把整块内容（duck + 两行文字）用 CoreText 渲成 2x 位图，交给
`tray.set_icon(Image::new_owned(rgba, w, h))`。tray-icon 会把 NSImage 高度限制在 22pt，
44px 高的 2x 位图正好 1:1 落到 Retina 像素上。

## 指标口径（2026-12-26 用户拍板）

| 段 | 含义 | 来源 |
|---|---|---|
| `🏃‍♀️N` | 运行中**去重会话数**（主回合/侧问/子代理同属一个 sid 只算一个；含占着发送闸门的 `_TURN_TASKS`；parked 等应答沿用 badge 既有语义） | `badge.running_session_ids()`（`live_running_turns` 活性验证读 + `_TURN_TASKS` + `side_question._ACTIVE`） |
| `✨N` | 后台任务数（`bg_run` registry `status=running`，**含 detached**） | `badge._running_tasks()`（registry 异常兜底 0） |
| `🔥N/s` | **in + out 总 token 吞吐**：最近 10s 窗口内的真实模型调用 token 总量 / 10s。每个样本按调用实际墙钟区间 `[ts-耗时, ts]` 均匀摊开（耗时取 `timing.total_ms`，缺省 `latency_ms`），只累计与窗口重叠的部分，**并发的多个会话自然叠加**；跳过合成行（`context_baseline`） | 新模块 `token_rate.py`（内存滚动窗口，`usage_store.record` 喂样本） |

- 空闲**保留 0**：显示 `🏃‍♀️0 ✨0` / `🔥0/s`（不是隐藏数字）。
- 仅在模型请求结束后获得用量。窗口中的速率是按耗时分摊的估算值，长请求完成前不计入。
- 计数 ≥100 封顶 `99+`；速率 <1000 取整、<10000 一位小数 `k`、≥10000 整数 `k`；无样本 10s 后归 0。
- `/api/badge` 新增 `running_sessions` / `running_tasks` / `tok_s`；新壳对老 sidecar 用
  `#[serde(default)]` → 0；老壳忽略新字段。

## 外观与刷新

- **颜色和字号**（2026-12-27 二次调整，对齐 iStat Menus 观感 + 数字再大一点）
  保留彩色 emoji（🏃‍♀️ / ✨ / 🔥），数字与符号采用 SF Pro **等宽数字**
  `NSFont.monospacedDigitSystemFontOfSize:weight:` Semibold（0.3）**12.5pt**；
  `/s` 单位用小号后缀字体 7.5pt（大号斜杠的上下伸出会顶破 22pt 两行高度）；
  emoji 收到 7pt 与数字视觉平衡。菜单栏固定 22pt（44px@2x）：两行墨迹各 21px +
  2px 行距，13pt 起两行会贴在一起，12.5pt 为当前上限。双行位图的数字和单位固定为白色，
  以一物理像素的深色轮廓增强对比。同一行内按字符分 run（`font_run`）：数字 / `+` / `.` / `k` / 空格
  → 数字字体；`/` / `s` → 单位后缀字体；其余（emoji / 变体选择符 / ZWJ）→ emoji
  字体；三套字体共享基线。应用外观 `NSApp.effectiveAppearance` 仅决定轮廓深浅，
  不再用它推断菜单栏背景。
- **主题切换**：每次轮询 tick 都重新检查轮廓深浅并重绘（内容 key 不变则跳过 AppKit 更新）；
  轮询节奏：活跃（有运行会话/任务或 tok_s>0）1s，空闲 2s → 主题切换最迟 2s（活跃时 1s）内生效。
- **对齐与自适应宽度**（2026-12-27）：两行按真实栅格墨迹框对齐——左边缘都落在同一
  列（duck 槽 + 间距 = 24pt），两行整块在 22pt 内垂直居中、行间 1pt；图标总宽度按
  当前两行文案的 advance 宽度自适应（右留白 2pt），空闲态不会留大片空白，数字变多
  再变宽；列宽用 advance 而非墨迹宽度，等宽数字下不随 0/1/2 的字形抖动。
  彩色 emoji（含 ZWJ 序列 `🏃‍♀️`）的侧边距/高度与普通字形不同，CoreText 的
  typographic/glyph-path bounds 测不准，所以对齐用的是临时位图 rasterize 后的像素框。
- 仅渲染结果变化才调用 `set_icon`，避免闪烁。
- 轮询保持在 badge 线程；所有 AppKit 调用经 `run_on_main_thread`。

## 彩虹描边动画去向

原 `tray_anim` 每 170ms `set_icon` 换帧表达「running」，会覆盖两行标签位图。
两行标签接管图标后：进入标签模式时 `tray_anim::cancel()`（世代 +1，不恢复默认图标）
终止描边线程；仅当位图渲染失败走单行 title 回退时才继续用 `tray_anim::start/stop`。
运行态由 `🏃‍♀️N` / `✨N` 数字本身表达（后续如需「呼吸点」再在 `tray_label` 里加慢帧）。

## 回退

- 位图渲染失败 / `default_window_icon` 缺失 / 非 macOS：退回单行 title
  `🏃‍♀️N ✨N 🔥N/s`（仍保留 0），并恢复原 `tray_anim` 描边逻辑。
- 老 sidecar 缺新字段：新指标按 0 显示，不报错（`needs`/`running` 仍严格校验）。

## 代码落点

- runtime：`token_rate.py`、`usage_store.record` 挂钩、`api/badge.py` 新字段；
  测试 `tests/unit/test_token_rate.py`、`tests/api/test_badge_api.py`。
- desktop：`tray_label.rs`（格式化纯函数 + CoreText 位图渲染 + 外观检测）、
  `badge.rs`（解析新字段、自适应轮询、`apply_tray_metrics`、回退 title）、
  `tray_anim.rs`（`cancel()`）。
