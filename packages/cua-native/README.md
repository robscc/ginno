# GinnoAX 私有窗口会话

macOS 14.2+。Python 默认关闭，仅供可信、已打包的本机宿主调用。每个授权会话独占一个子进程。禁止将 `NativeClient`、选择、授权或回调本身暴露给模型。操作系统权限和本机用户授权分别检查。

## 构建

在仓库根目录执行。第一条只生成临时签名 app，运行纯 Foundation 合成测试并正反校验标识符，不启动 helper。第二条使用已有签名身份单独构建。最后一条在 Ginno 退出后执行完整桌面构建，需要本仓库常规桌面构建依赖。

```sh
bash packages/cua-native/tests/check.sh "$PWD/target/ax-check"
GINNO_AX_SIGN='Ginno Local Code Signing' bash packages/cua-native/build.sh "$PWD/target/ax-signed"
GINNO_AX_SIGN='Ginno Local Code Signing' make app
```

完整构建将 `GinnoAX.app` 放入 `Ginno.app/Contents/Resources/resources/runtime/`，与 `ginno-runtime` 同级。仅 `make runtime` 不含 helper。独立标识符 `io.ginno.desktop.ax`，运行时要求 helper 与 `io.ginno.desktop` 的叶证书相同。CI 默认临时签名，仅验证打包，不能用来运行原生会话。更换宿主签名时同步设置 `GINNO_AX_SIGN`。当前脚本按构建机架构编译。TCC 实际归属由系统决定，本模块不申请权限。

## 产品限制

当前可信目标限定系统 TextEdit，选择阶段在 helper 内保存标题用于复核。观察不输出 label，滚动区可带归一化 `position` 和表示派发前后同一控件的 `sameArea`。产品仅开放 `observe` 与 `scroll_down`，完整调用步骤和签名诊断见 [产品契约](../../docs/dsh-cua.md)。下表是底层私有协议能力。

## 宿主示例

`pid` 和 `choose` 来自本机受信选择器，`allowed` 必须同步校验当前会话、窗口完整身份、授权代次和全部 scope。授权失效即关闭客户端，后续批准重新选择。`prepare` 用于快速否决，人工审批应在开始动作前完成。回调禁止重入同一客户端。

```python
from ginno_runtime.cua_native import NativeClient

async def invoke(pid, choose, allowed, choose_button, prepare):
    async with NativeClient(enabled=True) as client:
        permissions = await client.preflight()
        if not permissions['ax']:
            raise PermissionError('AX_DENIED')
        window = await choose(await client.select(pid))
        await client.authorize(window, frozenset({'observe', 'act'}), allowed=allowed)
        tree = await client.observe()
        ref = await choose_button(tree['nodes'])
        return await client.act('invoke', ref, prepare=prepare)
```

## 协议与拒绝条件

私有 stdin/stdout，每行一个 UTF-8 JSON 对象。请求包含 UUID `id`、`method` 及平铺参数。响应回显 `id` 和 helper `pid`，只带 `result` 或 `error`。请求上限 8192 字节，响应上限 2 MiB。启动校验限时 30 秒，单次读写限时 5 秒。进程路径从当前冻结运行时推导，无环境变量、自定义路径或网络入口。任何原生错误或传输异常均关闭连接。

| 方法 | 约束与返回 |
|---|---|
| `preflight` | `ax`、`screen` 布尔值。不会请求 TCC。 |
| `select(pid)` | 指定 PID 的标准窗口，最多 64 个。返回 bundle、证书 SHA-256、CDHash、PID、启动时间、窗口代次和几何。无标题或树。 |
| `authorize` | 使用选择器给出的 `generation` 和 `scopes`，必须含 `observe`。原生保留窗口 AX 对象。身份、几何、标题、最小化状态和权限变化时拒绝。 |
| `observe` | 使用已授权代次。最多 256 节点，深度 16，敏感子树跳过，不返回字段值。`ref` 仅在当前快照有效，重读或派发会失效。 |
| `capture` | 单独 `capture` scope 和录屏预检。按 PID、标题、几何唯一匹配并固定 SCWindow ID。前后复核，遇敏感子树拒绝。仅单窗 PNG，最长边 1280，最多 1500000 字节，返回 `png` base64 和宽高。 |
| `prepare` | `generation` 与 `action`，含 `op`、`ref` 和可选 `text`。`act` 允许 click/invoke 走 AXPress，up/down 仅支持声明相应翻页动作的滚动区域。`fill` 独立授权，仅可写、未聚焦、空的普通或搜索文本框，最多 512 UTF-8 字节，禁控制字符。最近一秒有用户活动则拒绝。 |
| `dispatch` | `generation` 和一次性 `ticket`，无新动作参数。Python 的 `prepare(Prepare)` 回调须在 1.8 秒内返回 True。原生票据 2 秒有效，派发前重复检查。同进程其他客户端竞争写入返回 `INPUT_BUSY`。 |
| `cancel` / `release` | 回调返回 False 自动取消。`await client.release()` 清空授权与引用。外部中止用 `await client.close()` 或取消任务，子进程会被回收。 |

`Receipt.status` 仅表示 `dispatched`、`cancelled` 或 `unknown`。原生派发前拒绝抛 `Denied`。断线、超时或 AX 调用失败可能已产生副作用。派发中取消任务会传播 `CancelledError`，按未知处理。未知状态严禁自动重试。不要记录输入文本、树或截图。

## 限制

AX 与 ScreenCaptureKit 之间没有公开的通用原子绑定，匹配有歧义直接拒绝。AX 元数据由目标应用提供，不能识别所有自绘或错误标注的敏感内容。应用白名单、敏感数据判定、会话授权存储和撤权通知由宿主负责。公开 AX 的检查与写入存在时间差。覆盖层仅提示准备时的几何位置，不激活目标或跟随移动。进程内动作互斥不覆盖其他独立宿主实例。
