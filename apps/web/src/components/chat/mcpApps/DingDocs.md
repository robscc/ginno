# DingDocs 原网页接入

在 MCP 配置中使用精确服务名 `dingdocs`。为 `open_document` 声明 MCP App UI 资源，例如 `ui://dingdocs/app.html`。工作台和文档工具共用资源时，允许在工作台内调用 `open_document`。运行时将工具名映射为 `mcp_dingdocs_open_document`。成功结果示例使用虚构节点。

```json
{
  "content": [{"type":"text", "text":"可以打开示例文档"}],
  "structuredContent": {
    "kind":"adoc", "view":"document", "nodeId":"12345678901234567890123456789012",
    "host":"sf-alidocs.dingtalk.com", "title":"示例文档", "documentRef":"doc_example"
  },
  "_meta": {"io.ginno/previewInstanceId":"example-instance"}
}
```

- 聊天卡片进入会话标签或工作台返回工具结果后，`SessionAppPanel` 在 iframe 外展示目标和「打开原文」。在会话标签中直接调用时，新的实例 ID 仅用于当前面板的临时选择，不覆盖工作台实例。工具返回、iframe 消息、标签恢复均不触发网页加载。
- 宿主通过 `readMcpAppResult` 记录结果对象来源。传递原始 `result` 引用，避免复制或自行组装。不要把登录参数、正文或 Cookie 放入展示结果。无需添加 iframe 权限或 IPC 命令。
- macOS 主窗口中点击「打开原文」后，宿主仅发送域名和节点 ID。用户在独立网页中手动登录。网页版和 DWS 登录相互独立。限定两个文档域名，顺丰节点在首次提交文档前允许 `sf-login.dingtalk.com` 认证，回跳必须仍是原节点。其他域名、下载及弹窗会被拒绝。
- 默认只尝试隐藏唯一主区域旁的语义导航。未识别时保留原页。点击「恢复原网页」撤销样式。协作和文档权限由网页呈现。返回应用、切换标签或会话时释放临时网页数据，下次打开可能需要重新登录。遮挡及短时失去心跳会隐藏视图，超过 8 秒未收到心跳则销毁。
- 其他平台保留 MCP App 并提示快照不实时。由 MCP 服务在应用中提供快照与读取时间，本模块不读取文档内容。

## 本地验证

在工作树根目录运行以下命令。无打包资源的测试环境仅在此次 Rust 测试中覆盖资源清单。

```sh
TAURI_CONFIG='{"bundle":{"resources":[]}}' cargo +1.99.1 test --offline --manifest-path apps/desktop/Cargo.toml --lib dingdocs
clang -Wall -fobjc-arc -fblocks -framework WebKit -framework Cocoa apps/desktop/tests/dingdocs.m -o apps/desktop/target/dd-test
apps/desktop/target/dd-test
pnpm --dir apps/web exec vitest run src/components/chat/mcpApps src/lib/mcpApps.test.ts src/lib/api/mcpApps.test.ts src/lib/mcpAppBridge.test.ts
pnpm --dir apps/web exec tsc --noEmit --incremental false
```

离屏用例使用合成 HTML。实机验收还需在测试租户下核实扫码、回跳、文档权限、实际正文容器和双端连续编辑。分别检查 1280×820、900×600 与窄面板下工具栏可达性、遮挡恢复、缩放、切会话、退出和断网重连。
