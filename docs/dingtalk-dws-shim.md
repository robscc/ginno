# 钉钉代聊接入

钉钉 dws 适配器在 [ginno-dws-shim](https://github.com/robscc/ginno-dws-shim) 独立维护。该仓库包含安装方式、个人 OAuth 账号和单聊绑定配置、只读预检及独立测试。

Ginno 从 `$GINNO_HOME/delegated-chat-shims.json` 启动已配置的本地适配器。钉钉 shim 声明 `requires_confirmation=true`，Ginno 使用逐条确认模式，并在外发请求中传递审批时的收件游标。双方启用联系人发现后，可以在「委托代聊」里点「最近单聊」，也可以按姓名或工号搜索并选择。通用帧和配置格式见 [代聊 shim v1 手册](delegated-chat-shim.md)。
