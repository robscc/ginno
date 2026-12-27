# 顺丰钉钉文档内嵌实测

2026-12-27 · Ginno 0.8.0 源码 · macOS · Chromium 151.0.7922.34 / 系统 WKWebView

**结论**　`https://sf-alidocs.dingtalk.com/` 未登录首页可以作为独立的 WKWebView 子视图渲染。建议用宿主管理的独立原生视图做下一阶段验证。当前 MCP App 的 `allow-scripts` 沙箱无法提供正常的网页存储环境。尚未证明真实文档能在生产 Ginno 内完成登录和双端协同。

[交互原型](../dingdocs.html) · [详细方案](../../docs/design/dingdocs-dws-mcp-app.md)

## 实测矩阵

| 场景 | 观察 | 结论边界 |
|---|---|---|
| 首页 HTTP GET | 200，未发现 X-Frame-Options 或 CSP frame-ancestors | 只适用于该次首页响应，登录域及文档节点可能不同 |
| Chromium 普通 iframe | 页面 200，检测到可见登录控件，源为顺丰域名，localStorage 类型为 object | 可显示未登录首页。控制台有 CSP 相关消息，未测试第三方 Cookie、登录和协同 |
| Chromium 模拟 `McpAppFrame` → 内层 iframe | 200，仍可看到登录控件，实际源为 null，读取 localStorage 属性抛 SecurityError，控制台含 cookie、sandbox 和网络错误 | 能显示部分页面，不能据此承诺完整功能。未读取存储内容 |
| Chromium 在相同模型上额外施加 `tauri.conf.json` 中的 CSP | 未向目标站发出文档请求，出现 CSP 拦截，内层为浏览器错误页 | 配置模拟。当前 8787 根路径 GET 未见 CSP 响应头，运行版是否采用该策略仍需在实际壳中确认 |
| 后台 Swift WKWebView，独立网页作为 NSView 子视图 | 200，readyState=complete，正文长度 1465，检测到可见尺寸的登录按钮，localStorage 类型为 object | WebKit 引擎能渲染，未创建用户可见窗口，未测 Tauri 集成、点击和布局 |
| WKWebView 加载沙箱外层 | 目标子框架响应 200，外层 iframe 计数 1 | 未检查跨域内层 DOM，外层文字长度不能用来判断内层是否空白 |

## 复现

在仓库根目录运行以下只读探针，需要已安装 Chromium、Playwright 及 macOS Swift 工具链。使用隔离浏览器上下文与非持久化 WebKit 数据存储，不复用用户账号，不写入文档。Python 探针启动临时 loopback HTTP 服务并模拟 Ginno 沙箱属性。Swift 探针在后台创建 Cocoa 视图。记录仅包含域名、状态码、可见性、错误类别和长度等诊断信息。

```sh
packages/runtime/.venv/bin/python design-mocks/dingdocs-probe/check.py
swift design-mocks/dingdocs-probe/main.swift
```

## 集成建议与下阶段验收

- `apps/web/src/components/chat/mcpApps/McpAppFrame.tsx` 继续保留 `sandbox="allow-scripts"`。禁止向所有 MCP Apps 全局放宽沙箱或全局开放远程网页权限。
- `apps/desktop/Cargo.toml` 当前未直接声明 Tauri `unstable`。本机 Tauri 2.12.0 的 `Window::add_child` 有该 feature 门槛。需先在隔离分支验证这一接口及 macOS 多 WebView 布局，或单独评估原生 WKWebView 容器。保持跨域网页与应用 IPC 隔离。
- 新增 `sf-alidocs.dingtalk.com` 精确域名支持，保留企业域名，禁止把租户链接自动改写成公有域名。未知 SSO 跳转需逐个验证。仅用户本人登录，不注入现有浏览器 Cookie。
- 下一步用有权限的测试节点验证登录回跳、刷新登录态、切换标签、文档权限、弹窗层级和第二客户端连续修改。首页探针不能取代这些验收。失败时切换 DWS 快照并显示读取时间。
- 原型的「原网页验证」页只在主动点击试载后请求真实站点。支持首页和规范化的 `/i/nodes/` 加 32 位字母数字测试路径。实际企业链接格式需另行核实。文件预览器也可能额外限制网络请求，复现请用浏览器直接打开 HTML。其余页面均使用内存示例，刷新即重置。
