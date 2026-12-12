# Ginno 今日会话动画插件开发规范 v1 草案

本目录是可独立运行的参考实现。当前桌面版只加载内置场景（自行车赛道、星环），可在赛道弹窗右上角切换。外部目录发现、隔离加载、切换和回退属于待实现的宿主功能。本文中“必须”表示兼容 v1 的要求。

## 五分钟跑通

需要 Python 3 和现代浏览器。在本文件所在目录启动本机静态服务。只在此目录启动，避免暴露仓库或个人文件。

```sh
python3 -m http.server 8765 --bind 127.0.0.1
```

打开 [星环预览](http://127.0.0.1:8765/preview.html?scene=orbit)。页面加载时先执行 `spec.mjs`，通过后出现可操作的模拟场景。不要直接双击 HTML，文件协议可能阻止模块加载。终端按 Ctrl+C 停止服务。

预览器在浏览器页面内直接执行模块，**只运行已审查的可信代码**，不提供隔离。AI 生成的代码也要先检查，尤其是网络请求、动态执行和第三方依赖。测试只使用合成数据。

## 目录与发现规则

| 用途 | 路径 | 现状 |
| --- | --- | --- |
| 仓库开发包 | `examples/session-scenes/` | 本指南、`preview.html`、`spec.mjs`、`orbit/` |
| 自行车实现 | `apps/web/src/components/chat/race/` | 当前线上组件源码所在位置 |
| 内置插件 | `apps/web/src/components/chat/race/scenes/` | 已接入：`registry.ts` 登记场景（舞台组件、单页容量、状态颜色、缩略图），现有自行车赛道与星环 `orbit` 为前两个；新增内置场景只需在此登记一项 |
| 用户安装目录 | `$GINNO_HOME/scenes/<id>/` | 计划由 Runtime 使用 `paths.home() / "scenes"`，默认 `~/.ginno/scenes/<id>/`，跨项目共享 |

开发时只复制 `orbit/`。分发时一个目录就是一个插件，顶层只有 `manifest.json` 和 `scene.mjs`。预览工具和测试文件留在开发目录。v1 外部插件限自包含 Canvas 2D 模块，使用程序绘图，第三方库须提前打成单文件并核对授权。独立资源包、外部 WebGL 和在线下载留待后续协议。内置场景可使用可信适配器接入同一份角色数据。

计划在启动和用户点击刷新时扫描一级子目录。禁止软链接、路径跳转、覆盖内置 ID 和重复 ID，读取前验证真实路径、普通文件及大小上限（清单 16 KiB，模块 2 MiB）。一项无效仅跳过该项，显示原因。安装先在临时目录校验，成功后才切换，保留上一份可用版本。按清单和模块的内容摘要记录用户启用决定，更新后重新确认。只记住场景 ID，找不到时回退内置自行车。当前将文件放进安装目录不会生效。

## 开发一个新插件

在开发包根目录另开终端执行一次，确保目标目录尚不存在。

```sh
test ! -e aquarium && cp -R orbit aquarium
```

将 `aquarium/manifest.json` 改为下列内容，再改 `aquarium/scene.mjs` 的绘图逻辑。打开 [新插件预览](http://127.0.0.1:8765/preview.html?scene=aquarium)，保存后刷新页面即可。

```json
{
  "apiVersion": 1,
  "id": "aquarium",
  "name": "生态鱼缸",
  "version": "1.0.0",
  "renderer": "canvas2d",
  "entry": "scene.mjs",
  "maxActors": 18
}
```

所有字段必填。`id` 与目录同名，匹配 `^[a-z][a-z0-9-]{0,47}$`，发布后保持不变。`name` 是非空显示文本。`version` 为三段十进制数字，修改实现时递增。`apiVersion` 是整数，宿主拒绝不支持的主版本。`renderer` 和 `entry` 固定如上。`maxActors` 为 1 至 60 的整数，决定每页上限，宿主处理分页。未知可选元数据不授予任何能力。

## 接口与生命周期

入口默认导出同步工厂函数，每次调用产生独立实例。以下 TypeScript 类型用于说明，交付文件使用浏览器可执行的 ES 模块。完整实现见 [星环源码](./orbit/scene.mjs)。

```ts
type Actor = Readonly<{
  id: string
  number: number
  state: 'running' | 'waiting' | 'failed' | 'finished' | 'idle'
  selected: boolean
}>
interface Scene {
  mount(context: {
    ctx: CanvasRenderingContext2D
    place(id: string, x: number, y: number): void
  }): void
  resize(width: number, height: number): void
  update(actors: readonly Actor[]): void
  render(dt: number): void
  destroy(): void
}
declare function createScene(): Scene
export default createScene
```

1. `mount` 每实例一次。宿主提供画布上下文，插件不改画布尺寸、不创建 DOM、不绑定输入事件、不自行启动定时器或动画帧。
2. `resize` 首帧之前调用，之后尺寸或像素密度变化时再调。宽高均为正数，单位 CSS 像素，宿主已设置像素密度变换。尺寸改变会重置画笔状态。每帧完整重绘，局部变换用 `save()` 和 `restore()` 配对。
3. `update` 首帧之前及名单、选择或状态变化时传入只读全量快照，允许空数组。按 `id` 保留运动状态，清理已消失的角色。不要依赖数组顺序、连续编号或每次都选中某个角色。
4. `render(dt)` 使用秒，范围 0 到 0.1。首帧、缩略图、暂停期间的数据变化和缩放用 0，不能推进模拟时间。每帧每个可见角色恰好调用一次 `place`，以左上角为原点，坐标有限且位于画布内。不要上报已消失的角色。宿主绘制可键盘操作的编号按钮、状态文字和选中反馈，点击只改变选中项，由宿主执行打开会话。
5. `destroy` 卸载时一次，释放所有引用及资源。不得跨实例共享可变状态。宿主先停帧，再销毁，销毁后不再调用实例。方法均同步返回，异常导致实例退出。

宿主按约 30 帧每秒调度。页面隐藏、用户暂停或没有运行角色时停止连续帧。遵循系统减少动态效果偏好，恢复首帧 `dt=0`。缩略图使用独立实例绘制静态帧。状态需有文字或形状辅助区分，不能只靠颜色。

## 数据边界和接入设计

`raceRoster.ts` 继续负责本地自然日、排除子会话、编号和状态优先级。等待输入或目标受阻为 `waiting`，执行或压缩中为 `running`，随后依次为 `failed`、`finished`、`idle`。跨日仍在运行或等待的会话保留。角色 `number` 为当天稳定的正整数。`id` 由宿主生成，在当前场景实例内稳定，不包含真实会话 ID、标题、路径、正文或调用参数。最多一个角色选中。筛选、跳转、定时任务回放和五秒刷新留在宿主。切换时保留筛选、暂停和有效选中项，根据新容量定位其所在页。

外部插件接入前必须验证隔离。建议使用隔离执行环境和受限消息通道，画布与 `place` 在隔离侧构建，禁止将可调用的应用对象传入。每实例独立通道，宿主发送初始化、尺寸、快照、帧和销毁消息，隔离侧只回传就绪、每帧坐标数组和错误。每帧带实例代号和递增帧号，最多一个未完成帧，校验来源、数量、ID 集合、坐标及次序，丢弃过期回复。禁止插件请求打开会话。异常或超时终止执行环境，恢复内置场景并保留会话列表。

当前 Tauri 的 `apps/desktop/tauri.conf.json` 允许宿主访问本地 sidecar。外部代码不得继承此权限。需要在目标 WebView 验证网络、导航、存储、文件、Tauri IPC 和本地 API 均不可用，并验证死循环可终止。仅有 iframe sandbox 或清单校验不足以证明这些条件。未通过前保持外部加载关闭。

## 如何测试

### 开发包自动检查，今天即可执行

每次打开预览页都会调用 `load` 和 `check`。加载器验证清单和目录名，检查器在 320×260 与 960×480 两个尺寸分别创建实例，依次输入空数组、单角色五种状态、满载和清空。每份快照分别执行 `render(0)`、`render(0.033)`、`render(0)`，共 48 帧，检查位置完整、无重复、无越界，最后调用 `destroy`。失败时查看页面错误和浏览器控制台。该检查不证明画面质量、资源释放或安全隔离。

在已打开的预览页开发者控制台中可执行以下负例，无需改文件。预期抛出“应上报 1 个角色，实际 0”。

```js
const { check, load } = await import('./spec.mjs')
const { manifest, create } = await load('orbit')
check(manifest, () => ({ ...create(), render() {} }))
```

### 每个插件交付前手测

| 操作 | 预期 |
| --- | --- |
| 将数量改为 0、1、上限、上限加一 | 空场景无残留，按钮数与容量一致，超限截到上限 |
| 点击编号或键盘 Tab 后按 Enter，连续切换状态五次 | 选中编号保持，状态回到起点，其他角色状态不变 |
| 暂停后改变尺寸、切换状态再播放 | 暂停时仍可重绘，时间不前进，恢复无跳帧追赶 |
| 开启系统减少动态效果后刷新 | 默认静止，可手动播放 |
| 缩到窄窗并满载 | 角色与按钮对齐，选中仍可辨认，重叠时降低清单容量或调整布局 |

### Ginno 集成后必须补齐的回归

- `apps/web` 下运行 `pnpm exec tsc --noEmit` 和 `pnpm exec vitest run`。保留 `sessionRace.test.ts`，新增宿主测试，断言切换十次只有一个活动时钟，旧实例各销毁一次，不新增会话刷新请求，失效 ID 不触发跳转。
- 在仓库根执行 `make runtime`，再到 `packages/runtime` 执行 `uv run --group test --extra docs pytest -q tests/e2e/test_packaged_ui_session_race.py -rs`。确认用例真实执行。扩展现有用例覆盖切换前后打开同一会话、定时回放、缩略图、分页和窄窗。现有用例只覆盖原赛道。
- 用临时 `HOME` 和 `GINNO_HOME` 在隔离环境验证目录扫描、软链接、重复 ID、坏版本、异常、超时、旧帧和回退，再在打包的 macOS WebView 复核隔离。Chromium 结果不能代替桌面验证。

### 给 AI 的开发任务模板

> 复制 orbit 为一个新目录，按本 README 的 v1 协议制作原创场景。仅提交 manifest.json 和 scene.mjs。使用原生 Canvas 2D，模拟时间只来自 dt，按 id 保存角色位置，每帧上报所有角色。支持五种状态、空列表、选中、缩放和暂停。运行预览契约检查并逐项报告手测结果，标明未验证项。不要改宿主或自动安装。
