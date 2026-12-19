# 全自动记忆验收

## 复现

从仓库根目录运行 `FORCE_RUNTIME=1 make runtime`，然后在 `packages/runtime` 下运行以下命令。仅用隔离数据和本地 HTTP 模型网关，禁止将证据目录设为用户数据目录。

```bash
export GINNO_HOME=$(mktemp -d) GINNO_E2E_RUNTIME=packaged GINNO_E2E_STRICT=1
export GINNO_EXPECT_BUILD=$(git rev-parse --short HEAD)
export GINNO_AUTO_ARTIFACTS="$PWD/dist/automatic" GINNO_P1_SHOTS_DIR="$PWD/dist/memory-review"
uv run --locked --group test --extra docs pytest -q tests/e2e/test_memory_p1_chat.py tests/e2e/test_packaged_ui_{agent_memory,memory_p1_panel,memory_p1_acceptance,memory_auto_controls,memory_automatic}.py --junitxml=dist/automatic.xml --timeout=240
```

## 验收范围

- 在中英文窄屏各启用一次自动记忆。之后仅发送聊天消息。网关验证一次自动提炼，界面显示通知，无手动采集或手动提炼请求。
- 同智能体新会话收到已生效事实，另一智能体的模型请求不包含该事实。
- 重复输入不生成第二条。可靠纠正保留旧版本，撤销恢复原文和来源。
- 合批窗口内退出测试服务，重启后只处理有明确自动采集授权的输入。
- 旧的空闲与归档用例显式使用先审策略，验证待审与自动保存的差异。旧的 33 条记忆用例与新增 5 条开关用例和 4 条全自动用例一起运行。

## 初测结果

`99d55a26` 上新增 4 项通过，既有 33 项中 29 项通过。三条用例假设新用户默认先审，一条依赖样本保留到空闲任务，现已分别核验新默认及显式先审。另有深色测试在事件生效前取色，已改为等待实际主题变化，并验证切回浅色。原始网关输入、截图及本地日志只留在本机。
