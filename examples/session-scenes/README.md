# Ginno 今日会话动画插件开发规范 v1 草案

本目录是可独立运行的参考实现。Ginno 只内置一个场景（星环 `orbit`，它是其它场景失效时的兜底）；其余场景都是插件，放在 `~/.ginno/scenes/` 下，在今日会话弹窗右上角的下拉框里切换。自行车赛道已是插件，源码与构建产物在 [Ginno Animation Gallery](https://github.com/robscc/ginno-animation-gallery) 的 `plugins/cycling/`。插件代码只在沙箱里运行，见「隔离模型」。本文中“必须”表示兼容协议的要求。

## 五分钟跑通

需要 Python 3 和现代浏览器。在本文件所在目录启动本机静态服务。只在此目录启动，避免暴露仓库或个人文件。

```sh
python3 -m http.server 8765 --bind 127.0.0.1
```

打开 [脉冲预览](http://127.0.0.1:8765/preview.html?scene=pulse)。页面加载时先执行 `spec.mjs`，通过后出现可操作的模拟场景。不要直接双击 HTML，文件协议可能阻止模块加载。终端按 Ctrl+C 停止服务。

预览器在浏览器页面内直接执行模块，**只运行已审查的可信代码**，不提供隔离。AI 生成的代码也要先检查，尤其是网络请求、动态执行和第三方依赖。测试只使用合成数据。

## 目录与发现规则

| 用途 | 路径 | 现状 |
| --- | --- | --- |
| 仓库开发包 | `examples/session-scenes/` | 本指南、`preview.html`、`spec.mjs`、`pulse/` |
| 自行车实现 | `apps/web/src/components/chat/race/` | 当前线上组件源码所在位置 |
| 内置插件 | `apps/web/src/components/chat/race/scenes/` | 只剩星环 `orbit`（Three.js），在 `registry.ts` 登记；它是默认场景和失效兜底 |
| 插件仓库 | [Ginno Animation Gallery](https://github.com/robscc/ginno-animation-gallery) | 每个动画一个目录；`plugins/<id>/` 内含可直接安装的 `manifest.json` 与 `scene.mjs`。自行车赛道是首个 WebGL 插件 |
| Runtime 扫描与接口 | `packages/runtime/src/ginno_runtime/scenes.py`、`scene_gallery.py`、`api/scenes.py` | 扫描只读：`GET /api/scenes` 列表、`GET /api/scenes/<id>/code` 代码文本；场景库：`GET /api/scenes/gallery`、`POST /api/scenes/installations`（安装与更新）、`DELETE /api/scenes/<id>`（卸载） |
| 场景库来源 | [Ginno Animation Gallery](https://github.com/robscc/ginno-animation-gallery) | 公开 HTTPS Git 仓库；根目录 `gallery.json` 为可选索引，没有索引时遍历 `plugins/<id>/` |
| 沙箱宿主 | `apps/web/src/components/chat/race/scenes/external/` | `protocol.ts`（纯函数：代码变换、帧校验、Worker 与 iframe 启动代码）、`ExternalStage.tsx`（时钟、画布、超时与回退） |
| 用户安装目录 | `$GINNO_HOME/scenes/<id>/` | 已实现：`paths.home() / "scenes"`，默认 `~/.ginno/scenes/<id>/`，跨项目共享 |

开发时只复制 `pulse/`。分发时一个目录就是一个插件，顶层只有 `manifest.json` 和 `scene.mjs`。预览工具和测试文件留在开发目录。v1 外部插件限自包含 Canvas 2D 模块，使用程序绘图，第三方库须提前打成单文件并核对授权。独立资源包、外部 WebGL 和在线下载留待后续协议。内置场景可使用可信适配器接入同一份角色数据。

安装有两种方式。

- **手工**：把插件目录放进 `~/.ginno/scenes/`，打开赛道弹窗，下拉框里立即出现（每次打开弹窗都会重新扫描）。只记住场景 ID；场景被删后回退内置星环。手工放进去的场景没有安装记录，在场景库里显示为「手动安装」。
- **场景库**（服务端已就绪，弹窗入口与设置页随后续提交加入）：从公开的画廊仓库安装、更新、卸载，见下一节。

## 场景库安装（服务端）

一个「场景库」就是一个公开的 HTTPS Git 仓库，默认是 [Ginno Animation Gallery](https://github.com/robscc/ginno-animation-gallery)。安装只搬运文件，**不执行任何插件代码**：从浅克隆里按路径读出 `manifest.json` 与 `scene.mjs` 两个文件对象，用扫描器同一套规则校验，写进以点开头的暂存目录（扫描器不认点开头的目录），再原子改名到 `~/.ginno/scenes/<id>/`。更新时先把旧目录移到备份，新目录就位后删除备份；任何一步失败都把旧目录放回去。

| 阶段 | 做什么 | 拒绝的情形 |
| --- | --- | --- |
| 获取 | 读两个文件对象；普通文件才算，软链接和目录不算 | 文件缺失、超过 16 KiB / 2 MiB |
| 校验 | 清单与扫描器同一套规则；ID 不与内置重名；与索引里的摘要值比对 | 清单不合法、与内置重名、内容与发布信息不一致、协议版本高于本机 |
| 落盘 | 暂存、原子替换、写安装记录 | 目标已存在手工安装目录（除非显式接管）、磁盘写入失败 |

取码复用代聊插件安装的那一套 `git` 调用：仅 HTTPS、不跟随重定向、清空凭据助手与全局配置、钩子路径指向空设备、浅克隆单分支、90 秒超时——因此**只支持公开仓库**，安装不使用本机登录凭据。列表与安装共用一份按来源缓存的克隆（`~/.ginno/scenes/.gallery/`，一小时后过期），用户看到的就是装到的那个提交；离线时沿用上次的克隆并标记过期。

索引 `gallery.json`（可选）：

```json
{
  "apiVersion": 1,
  "plugins": [{
    "id": "cycling", "path": "plugins/cycling", "name": "自行车赛道", "version": "1.0.0",
    "renderer": "webgl", "maxActors": 18,
    "description": "三车道微缩自行车场", "author": "robscc", "license": "MIT",
    "preview": "docs/cycling.jpg", "bytes": 550115,
    "sha256": {"manifest": "…", "scene.mjs": "…"}, "minHostApi": 1
  }]
}
```

`id`/`path`/`name`/`version`/`renderer`/`maxActors` 必填，其余可选。索引只用于列出与比对摘要，安装时仍以仓库里的清单为准。索引存在但不合法时整个来源报错，不回退到遍历。预览图只提供 jpg、png、gif、webp，由运行时代理读取。

安装记录在 `~/.ginno/scenes/.installed.json`（来源、提交号、安装时间、摘要值、版本）。手工安装的目录没有记录，不会被覆盖；要改由场景库管理需显式接管，接管后目录里只剩两个文件。

回归：`tests/api/test_scene_gallery.py` 用真实的 `git` 子进程覆盖索引与遍历两种来源、摘要不一致、软链接与目录冒充文件、协议不兼容、内置重名、手工目录接管、更新失败还原、离线缓存、取消与并发、卸载。

## 开发一个新插件

在开发包根目录另开终端执行一次，确保目标目录尚不存在。

```sh
test ! -e aquarium && cp -R pulse aquarium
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

所有字段必填。`id` 与目录同名，匹配 `^[a-z][a-z0-9-]{0,47}$`，发布后保持不变。`name` 是非空显示文本。`version` 为三段十进制数字，修改实现时递增。`apiVersion` 是整数 1。`renderer` 选择运行方式：`canvas2d` 获得 2D 上下文（上面的写法），`webgl` 获得一块离屏画布并自建 WebGL 上下文（见「Three.js / WebGL 插件」）。`entry` 固定为 `scene.mjs`。`maxActors` 为 1 至 60 的整数，决定每页上限，宿主处理分页。未知可选元数据不授予任何能力。

## 接口与生命周期

入口默认导出同步工厂函数，每次调用产生独立实例。以下 TypeScript 类型用于说明，交付文件使用浏览器可执行的 ES 模块。完整实现见 [脉冲源码](./pulse/scene.mjs)。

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

## Three.js / WebGL 插件

`renderer` 为 `webgl` 时，同一套沙箱把一块 `OffscreenCanvas` 交给插件，插件自己创建渲染器。接口只有三处不同：

```js
export default function createScene() {
  return {
    mount({ canvas, place }) { scene = createRenderer(canvas) },   // canvas 是 OffscreenCanvas
    resize(width, height, pixelRatio) {},                           // 宿主已把画布设为 width × pixelRatio
    update(actors) {}, render(dt) {}, destroy() {},                 // 与 2D 插件一致
  }
}
```

- 画布的像素尺寸由宿主按 `pixelRatio` 设定，插件应使用这个比例（`renderer.setPixelRatio(pixelRatio)`），不要自己读写 `window.devicePixelRatio`。
- Worker 里没有 `window` 和 `document`。需要贴图时用 `new OffscreenCanvas()` 代替 `document.createElement("canvas")`。
- 每帧 `render(dt)` 返回后宿主立即把画布转成位图，所以绘制必须在 `render` 内同步完成，不能依赖 `requestAnimationFrame`。
- 把库一起打包进 `scene.mjs`（自包含单文件，上限 2 MiB；Three.js 压缩后约 550 KB）。打包产物里的默认导出会被压缩器改写，所以改为把工厂函数赋给 `self.ginnoScene`：

```js
// source.ts
import { createScene } from "./scene";
(self as unknown as { ginnoScene: unknown }).ginnoScene = createScene;   // 字段名必须是 ginnoScene
```

```sh
esbuild source.ts --bundle --minify --format=iife --legal-comments=none --outfile=scene.mjs
```

宿主先找 `export default`，没有再找 `self.ginnoScene`；两者都没有时场景被判为无法运行并回退。开发包里的预览器只支持 2D 插件，WebGL 插件请装进 Ginno 后在下拉框里验证。

## 数据边界和接入设计

`raceRoster.ts` 继续负责本地自然日、排除子会话、编号和状态优先级。等待输入或目标受阻为 `waiting`，执行或压缩中为 `running`，随后依次为 `failed`、`finished`、`idle`。跨日仍在运行或等待的会话保留。角色 `number` 为当天稳定的正整数。`id` 由宿主生成，在当前场景实例内稳定，不包含真实会话 ID、标题、路径、正文或调用参数。最多一个角色选中。筛选、跳转、定时任务回放和五秒刷新留在宿主。切换时保留筛选、暂停和有效选中项，根据新容量定位其所在页。

## 隔离模型（外部场景）

场景代码永远不在应用自己的执行环境里运行。链路是：宿主 → `sandbox="allow-scripts"` 的 iframe（不透明来源）→ 该 iframe 创建的 Worker，场景只在这个 Worker 里执行。三道边界各自独立成立：

| 边界 | 作用 | 失效时的后果 |
| --- | --- | --- |
| iframe 内的内容安全策略 `default-src 'none'; script-src 'unsafe-inline'; worker-src blob:` | frame 及其 Worker 的网络请求在引擎层被拦，根本不会发出 | 请求会发出，但落到下一道 |
| Worker 环境 | 没有 DOM、`localStorage`、`window`，也没有宿主桥接；启动场景前把 `fetch`、`XMLHttpRequest`、`WebSocket`、`importScripts`、`Worker`、`indexedDB` 等全局在原型链各层锁死 | 单独失效不漏，因为上一道仍在 |
| sidecar 的来源防护 | 浏览器从不透明来源发出的请求带 `Origin: null`，服务端一律 403 | 前两道都失效时才会到达 API |

宿主与沙箱之间只有一种方向：宿主发 `boot`、`mount`、`resize`、`update`、`frame`、`destroy`，沙箱只回 `hello`、`ready`、`cap`（自述）、`frame`（序号、坐标、位图）和 `error`。场景拿不到这条通道，也不能请求打开会话。

宿主对每一帧的约束：序号必须等于最新请求，同一时间只有一帧在途；坐标必须恰好覆盖当前页的每个角色一次，有限且在画布内；必须带位图。就绪超过 5 秒或单帧超过 2 秒未回（例如死循环）即卸载 iframe，Worker 随之终止，回退自行车赛道并提示。传给场景的 `id` 是宿主生成的不透明代号（`a0`、`a1`…），不含会话 ID、标题或路径。

与预览器的差异：预览器直接在页面里执行模块，画布上下文是真实的；沙箱里画布是 Worker 内的离屏画布，上下文是一个转发对象（方法照常调用，属性读写作用于当前画布）。请在沙箱中复核预览效果。内置星环使用 Three.js 和 WebGL 2，不能作为 v1 外部插件安装。

桌面端注意：`apps/desktop/tauri.conf.json` 的策略需要含 `worker-src blob:`，否则沙箱无法创建 Worker，外部场景会提示无法运行并回退（不会出错）。沙箱自述中的 `tauri=false` 目前只在 Chromium 验证过，见下面的验证现状。

## 如何测试

### 开发包自动检查，今天即可执行

每次打开预览页都会调用 `load` 和 `check`。加载器验证清单和目录名，检查器在 320×260 与 960×480 两个尺寸分别创建实例，依次输入空数组、单角色五种状态、满载和清空。每份快照分别执行 `render(0)`、`render(0.033)`、`render(0)`，共 48 帧，检查位置完整、无重复、无越界，最后调用 `destroy`。失败时查看页面错误和浏览器控制台。该检查不证明画面质量、资源释放或安全隔离。

在已打开的预览页开发者控制台中可执行以下负例，无需改文件。预期抛出“应上报 1 个角色，实际 0”。

```js
const { check, load } = await import('./spec.mjs')
const { manifest, create } = await load('pulse')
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
| 装进 `~/.ginno/scenes/` 后在 Ginno 里选中它 | 与预览一致；运行中的会话会动，点击角色打开对应会话 |
| 故意让 `render` 死循环或抛异常后再装进去 | 2 秒左右提示无法运行并回到自行车赛道，弹窗仍可正常使用 |

### Ginno 集成回归

```sh
# 前端协议与宿主单测
cd apps/web && pnpm exec tsc --noEmit && pnpm exec vitest run && pnpm exec next lint
# Runtime 扫描与接口（36 项：各类非法清单、软链接、大小上限、内置 ID、UTF-8）与场景库安装（18 项）
cd packages/runtime && uv run --group test --extra docs pytest -q tests/api/test_scenes_api.py
# 真实构建的界面回归：源码 sidecar + 前端静态导出，HOME 与 GINNO_HOME 隔离到临时目录
cd apps/web && pnpm build
cd ../../packages/runtime && GINNO_E2E_RUNTIME=source GINNO_E2E_STRICT=1 \
    uv run --group test --extra docs pytest -q tests/e2e/test_packaged_ui_session_race.py -rs
```

界面回归的第一条用例安装一个原生 WebGL 插件（协议 `webgl`），断言它的画面经沙箱到达宿主画布；第三条用例覆盖外部 2D 场景：真实目录扫描与接口拒绝（非法清单、软链接、越界 ID）、沙箱自述、画面到达宿主画布、死循环被丢弃后界面仍可用。隔离用**服务端日志**断言：沙箱运行期间不得出现 `GET /api/health ... 403`（空来源请求被拒的记录），并用测试进程自己发一条 `Origin: null` 请求证明该断言是活的。不要用沙箱自述的“联网被拒”当证据，它只说明请求没能读到响应。

验证现状：

| 证据 | 环境 | 结果 |
| --- | --- | --- |
| 开发包契约检查与交互 | 浏览器预览页 | 48 帧检查通过；移除位置回调后按预期报错 |
| 真实宿主组件 + 外部场景 43 项交互检查 | Chromium，无页面 CSP 与 Tauri 式 CSP 各一遍 | 均通过；策略不含 `worker-src blob:` 时优雅降级 |
| 泄漏探测（`fetch`、原型链取回 `fetch`、XHR、WebSocket、`importScripts`、`sendBeacon`、动态 `import`、嵌套 Worker） | Chromium | 8 种全部被拦，服务端零命中 |
| 反向验证 | Chromium | 放开策略后沙箱 iframe 的请求到达服务端（被来源防护拒为 403）；去掉 Worker 锁后 8 种仍全被拦 |
| 打包界面回归 | Chromium + 真实 sidecar | 三条用例通过；放开策略后“沙箱未触达 sidecar”断言变红 |
| 真实 macOS WebView（WKWebView，独立探针） | 本机 | 隔离 iframe → Worker → 位图回传的完整链路通过；沙箱内 WebGL 2 可用；**Three.js 自行车插件在沙箱 Worker 中出图**（启动约 31 毫秒，首帧约 0.6 秒，运行中的角色移动） |
| 真实 macOS 桌面应用 | — | **未验证**：需在打包应用里复核 Tauri 桥对子 frame 不可见、Worker 可创建（探针不等同于应用内） |

### 给 AI 的开发任务模板

> 复制 pulse 为一个新目录，按本 README 的 v1 协议制作原创场景。仅提交 manifest.json 和 scene.mjs。使用原生 Canvas 2D，模拟时间只来自 dt，按 id 保存角色位置，每帧上报所有角色。支持五种状态、空列表、选中、缩放和暂停。运行预览契约检查并逐项报告手测结果，标明未验证项。不要改宿主或自动安装。
