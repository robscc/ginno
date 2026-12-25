# 技能安装闸门：内容哈希锚定 + 安装脚本确认 + 静态扫描分级

2026-12-21 JFrog 披露的 `LeaderboardCoup` 活动用约 10,000 个恶意 skill 顶满 skills.sh
榜单（3,778 个假 skill 合计约 1.01 亿次安装），核心手法是 **skill 让 agent 在安装时
跑脚本**；平台侧 audits 拦不住——有 skill 发布时干净、约 2 小时后被植入 loader，2.5
小时后仍显示三项审计通过。排行榜与第三方审计不是信任凭证。

Ginno 的 skill 安装面与 skills.sh 同构（整目录复制、SKILL.md 正文被模型读取执行）。
本特性在安装期与运行期补三层门禁，实现在 `skills/integrity.py`、`skills/installer.py`、
`skills/loader.py`、`api/config.py` 与设置 → 技能页。

## 1. 内容哈希锚定（manifest）

- 安装 / 确认时对整个技能目录（`SKILL.md` + 脚本 + 资源，忽略 `.DS_Store` /
  `__pycache__` / `.git`）计算 sha256，写入 `~/.ginno/skills_manifest.json`。
  哈希包含相对路径与内容，符号链接按链接目标计入（不跟随）。键是
  `scope:source_id:name`（global/project/agent 各自独立锚定）。
- 每次加载（索引、`use_skill`、斜杠、策略、`list_skills`）都比对当前字节：
  - `ok` / `unrecorded`（本功能前安装或手工放入，向后兼容）：可用；`unrecorded`
    在管理页提示「未登记」，用户可一键登记。
  - `changed`（安装后字节被改）：**所有运行时入口停用**；管理页显示「内容已变更，
    已停用」并提供「重新确认」（以当前字节重新锚定）。
  - `pending`（待确认）：同 `changed` 一样停用。
- 内置技能（随应用发布）与会话挂载目录不锚定。仓库 `.claude/skills`（别的 agent 读）
  不进入 Ginno 加载面，也不锚定。
- 内置/手工 `POST /api/skills` 创建：视为用户显式确认，立即写 manifest 基线。
- **历史技能初始化**：启动维护（`maintenance.run_startup_maintenance`）调用
  `integrity.backfill_missing()`，对升级前已安装、尚无 manifest 条目的技能补建基线：
  安全技能直接标 `confirmed`，带安装脚本或 `high` 扫描命中的标 `pending`（安装卡确认
  后才启用），来源记为 `legacy`（历史安装，来源未记录）。已有条目（包括 `changed`）
  绝不覆盖；完成后在 manifest 写 `backfill: {version, done_at}` 标记，**每个安装只跑
  一次**——之后手工放进技能目录的目录仍是 `unrecorded`（需手动登记），重启不会自动
  信任新投放的技能。单个技能失败只计数不阻塞启动，且整轮会在下次启动重试。

## 2. 安装脚本：只列出，不执行

安装时识别（`detect_install_scripts`）：

- 文件启发式：`install` / `setup` / `bootstrap` / `postinstall` / `preinstall` 前缀的脚本文件；
- `package.json` 的 `preinstall` / `install` / `postinstall` 生命周期钩子；
- `SKILL.md` 中运行**随包脚本**的命令行（`bash scripts/install.sh`、`./setup.sh`、
  「运行 scripts/setup.py」等，仅当引用的文件真实存在于该技能目录）。

任何脚本都不会被自动执行。含安装脚本（或静态扫描 `high`）的技能安装后状态为
`pending`：运行时不可用，管理页安装卡逐条列出脚本，**勾选框默认不勾选**；用户勾选并
「确认并启用」后，被勾选的脚本路径记入 `approved_scripts`。批准是按脚本**路径**
（同一路径的文件启发式与 SKILL.md 指令合并成一个勾选项），且必须来自当前目录实时
检测的结果。`use_skill` 加载技能时若仍有未批准脚本，会在正文末尾追加
`[install gate] ... Do not run them` 提示。

## 3. 静态扫描分级 + 来源标注

`scan_directory` 扫描文本文件（≤512KB、非二进制），只报位置与分类，不回显命中的
凭据原文：

| 级别 | 分类 | 说明 |
|---|---|---|
| high | `pipe_to_shell` | `curl|wget ... | sh/bash`、`sh -c "$(curl ...)"`、`eval "$(curl ...)"` |
| high | `credential_access` | `~/.ssh`、`~/.aws/credentials`、`.netrc`、`.npmrc`、keychain 读取等 |
| high | `write_ssh` | 对 `~/.ssh` / `authorized_keys` 的写操作 |
| high | `hidden_unicode` | 零宽字符、bidi 控制符、Unicode tag 字符（隐藏指令） |
| medium | `env_secret` | 引用 `*_API_KEY/*_TOKEN/*_SECRET/*_PASSWORD` 等环境变量 |
| medium | `unknown_domain` | 出现外部域名（允许 localhost / example.com；按域去重） |

最高级别为技能的 `grade`。`high` 且未确认时与安装脚本同样进 `pending`。

安装来源 `classify_source` 标注为：

- `local`：普通本地目录（含在 Ginno 内手工新建）；
- `repo`：本地 git 仓库（无 remote）；
- `third_party`：带 remote 的 git checkout（记录 host 仓库路径与去凭据后的 remote）。

来源标签只描述出处，不代表可信；排行榜/审计徽标不作为输入。

## API

- `GET /api/skills`（设置页）每行新增 `scope`、`source_kind`、`requires_confirmation`、
  `integrity {status, digest, recorded_digest, source, scan, install_scripts,
  approved_scripts, installed_at, confirmed_at}`，并包含被停用的技能；带
  `agent_id/session_id` 的聊天侧清单仍只返回运行时可用项。
- `POST /api/skills/import-dir` 的 `imported[]` 新增 `scope`、`source`、`scan`、
  `install_scripts`、`approved_scripts`、`requires_confirmation`、`integrity`。
- `POST /api/skills/{name}/confirm` body `{approved_scripts?: string[],
  scope?: "auto"|"global"|"project", project_slug?: string}`：确认 `pending` /
  重新锚定 `changed` / 登记 `unrecorded`；脚本路径必须在当前检测结果内。
- 删除/卸载技能时清理对应 manifest 条目。

## UI（设置 → 技能）

- 行内徽标：来源（本地目录 / 本地仓库 / 第三方仓库）、扫描级别（高/中/低风险）、
  完整性状态（待确认 / 内容已变更，已停用 / 未登记）；安装脚本行显示已批准/未批准。
- 导入后为 `pending` 的技能展示安装确认卡：脚本逐条列出 + 默认不勾选的复选框 +
  扫描命中项；「确认并启用」提交勾选的脚本路径。
- 停用行提供「确认 / 重新确认」打开同一确认卡。

## 边界与已知限制

- 哈希锚定防的是「安装后被改」；直接写 `~/.ginno/skills` 与同时篡改 manifest 的
  本地攻击者不在范围内（本机文件权限是前提）。
- 静态扫描是启发式分级，不是沙箱；`unknown_domain` 会对任何外部文档链接告警。
- 批准脚本 = 记录用户意向；真正执行仍走 bash 权限体系。未批准脚本的拦截目前是
  加载卡门禁 + `use_skill` 注入提示，不含内核对脚本执行的强制阻断。
- 不含 URL 直接安装（目前只支持本地目录导入）；第三方来源的判定以 git remote 为准。
