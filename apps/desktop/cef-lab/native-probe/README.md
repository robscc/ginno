# 同窗 Chromium 原生回归

在仓库根目录执行以下命令。需要 Apple Silicon Mac、Xcode 命令行工具和 Python 3。

```bash
bash apps/desktop/cef-lab/run.sh --native-test
```

首次执行时，`scripts/package_browser.py prepare` 会下载并校验项目固定版本的 CEF SDK。离线时可以把 `GINNO_CEF_ARCHIVE` 指向同一版本的本地归档。SDK 缓存在 `apps/desktop/target/ginno-cef/`。入口在前端构建和 Cargo 调用之前分流，无需启动 Ginno、Runtime 或外部浏览器。

脚本在临时目录编译并签名 `PaneLab.app`，复用项目的 Helper，使用临时 Chromium 目录和非持久化 WebKit 存储。窗口保持隐藏，只加载内存中的 HTML。退出时清理临时目录。测试不接受网址或用户输入。

## 通过条件

1. WKWebView 和 CEF Alloy 子视图同时挂在同一个隐藏的 NSWindow 上。
2. 初始左右区域分别命中 WebKit 和 Chromium。隐藏右栏后同一位置命中 WebKit，重新显示后恢复分区。
3. Chromium 页面报告的视口从 580×760 变为 450×690。页面内随机标记保持一致，说明缩放时没有重新加载。
4. 关闭 Chromium 后收到 `on_before_close`。WebKit 仍挂载在原窗口，能继续加载第二个页面。最后 `cef_shutdown` 正常返回。

成功时退出码为 0，最后一行包含 `shutdown complete, PASS`。失败时按首条 `FAIL` 定位。单个回调最多等待 10 秒，探针进程整体超时为 50 秒，超时退出码为 124。若关闭超时，先检查是否还有对象持有 Chromium 视图的强引用。

## 适用范围

此探针用 AppKit 直接承载两个视图。它可用于排查 macOS 或 CEF 升级后的窗口层级、尺寸、事件命中和销毁问题。`hitTest` 验证视图命中关系，不发送真实鼠标事件。实际窗口合成、中文输入、Tauri 事件循环、登录和智能体交接仍需用[集成回归](../../../../docs/browser-cef-window-validation.md#隔离回归)或实际桌面窗口验证。
