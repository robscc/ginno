<div align="center">

# Ginno

**把你自己电脑变成 AI Agent 工作台的本地优先桌面应用。**

*Claude Code 的形态 × 全文件存档（无数据库 · 无账号 · 无云同步）× 可视化 Workflow Studio。*

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![CI](https://github.com/robscc/ginno/actions/workflows/ci.yml/badge.svg)](https://github.com/robscc/ginno/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/robscc/ginno/graph/badge.svg)](https://codecov.io/gh/robscc/ginno)
![Platform](https://img.shields.io/badge/platform-macOS%20(Apple%20Silicon)-black.svg)
![No cloud](https://img.shields.io/badge/cloud-none-brightgreen.svg)

[English](README.md) · [简体中文](README.zh-CN.md)

![Ginno 聊天工作台](docs/smoke/ui-workspace.png)

</div>

---

## 它是什么

Ginno 把"AI Agent 该有的能力"做成一个**完整的桌面应用**，而不是散落在终端和十几个浏览器标签里。

- 🧠 **多 Agent 对话与编排** —— 会话内可切换 Agent（历史共享、每 Agent 独立记忆）；
  派生带依赖图的子代理、跑 Agent 团队、把长活委托给后台 worker 会话并从任意对话订阅进展
- 🙋 **代答转达（Ask-relay）** —— 后台 worker 卡在提问时，你的 agent 会把它转述成问题卡
  问你、再把答案带回去（一次性 qid 凭证、幂等防错答）
- 📊 **运行中任务面板** —— 在途 turn / 调度任务 / 子代理 / workflow run / goal 一屏总览，
  每项可单独停止
- 🛠️ **工具 · 权限 · 技能 · MCP · Hooks** —— 对齐 Claude Code 的形态，全套内置
- 🔀 **可视化 Workflow Studio** —— 版本化 DSL 编译成 LangGraph 状态图，带实时运行观察台
- 📚 **本地知识库** —— 直接索引你的 Obsidian Vault，回答带引用溯源
- 🎯 **Goal 长程推进 + TODO 同步** —— 让 Agent 盯着一个长期目标持续跑
- 🌐 **内置浏览器 + 网页搜索** —— 带来源标注的检索，不瞎编

> 完整功能见 [`docs/user-guide.md`](docs/user-guide.md)。

| Workflow Studio | 本地知识库 |
|---|---|
| ![Workflow Studio](docs/smoke/ui-workflow-tab.png) | ![知识库](docs/smoke/kb-overview.png) |

---

## 为什么是"本地优先"

一条设计原则：**你的数据不该离开你的电脑。**

| | Ginno |
|---|---|
| 数据库 | ❌ 无 —— 所有状态就是 `~/.ginno/` 下的 JSON / JSONL / Markdown |
| 账号体系 | ❌ 无 —— 打开就能用 |
| 云同步 | ❌ 无 —— 全部本机 |
| 可迁移 | ✅ 拷走目录即可搬家；可读、可手改、可 git 管理 |

模型调用由你自己配置（OpenAI / Anthropic / DeepSeek，或任意兼容端点）。
**Ginno 只做客户端，不接管你的 Key，也不接触你的数据。**

---

## 安装

**方式 A —— 下载安装包（macOS，Apple Silicon）：** 到 [Releases](https://github.com/robscc/ginno/releases)
下载最新 `.dmg`（由发布流水线自动构建）。当前 **ad-hoc 签名、未公证**，首次打开请用
**右键 → 打开** 放行 Gatekeeper；跨版本升级见[升级指南](docs/upgrade-guide.md)。

**方式 B —— 从源码构建：**

```bash
git clone https://github.com/robscc/ginno
cd ginno

pnpm install                       # 前端 + 桌面壳
cd packages/runtime && uv sync     # Python 运行时
cd ../..

pnpm dev                           # 一键起 web + runtime + 桌面壳
```

需要：Node ≥ 20 · pnpm ≥ 9 · Python ≥ 3.11（用 `uv`）· Rust（Tauri）。

**打包成 `.app`：** `make app` → `apps/desktop/target/release/bundle/dmg/Ginno_*.dmg`
（详见 [`docs/p3-packaging-notes.md`](docs/p3-packaging-notes.md)）。

---

## 技术栈

| 层 | 选型 |
|---|---|
| 壳 | Tauri 2（Rust）—— 仅进程管理 + webview |
| UI | Next.js 14（静态导出）+ React 18 + Tailwind |
| 运行时 | Python + FastAPI + LangGraph（sidecar，PyInstaller 打包） |
| 存储 | 纯文件（无 DB）；可选 LanceDB 做语义检索向量缓存 |

> 架构与子系统设计见 [`docs/architecture.md`](docs/architecture.md)。

---

## 文档

| | |
|---|---|
| [产品使用说明](docs/user-guide.md) | 全功能走查 |
| [界面设计规范](docs/design/ui-style.md) | 桌面布局、排版、控件与无障碍验收 |
| [常见问题](docs/faq.md) · [故障排查](docs/troubleshooting.md) | 高频问答 · 已知故障与修复 |
| [升级指南](docs/upgrade-guide.md) | 版本间升级——`~/.ginno` 数据不受影响 |
| [同类产品对比](docs/comparison.md) | vs Claude Code / Cline / Open WebUI / LangGraph Studio |
| [ROADMAP](ROADMAP.md) · [CHANGELOG](CHANGELOG.md) | 路线图 · 变更日志 |
| [贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md) | 开发环境、测试、发版流程 · 漏洞披露 |

---

## 状态

- 每次 push 跑**三栈 CI**——web（lint/typecheck/vitest/build）、Rust（fmt/check）、runtime（4500+ 测试带覆盖率）——[全绿](https://github.com/robscc/ginno/actions)。
- 一个**个人项目**，日常使用中（dogfooding），高频迭代 —— 约 4 个月、900+ commits。
- 尚早、不成熟，API 与界面仍在变动。
- 欢迎 Issue / PR / 想法，中英文都可以（见[贡献指南](CONTRIBUTING.md)）。

## License

[MIT](LICENSE) © 2026 ChuanchuanSong