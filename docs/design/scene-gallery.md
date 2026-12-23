# 场景库安装（Scene Gallery）设计

状态：P0 服务端已落地（2026-12-15）；弹窗入口与设置页界面另提。产品方案见
`2026-12-14-Ginno场景画廊安装产品方案`（Obsidian Raw），插件契约与隔离模型见
`examples/session-scenes/README.md`。

## 目标

把「克隆仓库、手工拷目录」变成一次点击：从公开的画廊仓库安装、更新、卸载今日会话的
动画场景。安装只是搬运两个文件，**不执行任何插件代码**；运行时的沙箱边界与之前完全相同。

非目标：账号与付费、评分评论、后台静默更新、带凭据的私有源、本地压缩包导入、执行任何
安装脚本或安装依赖。

## 来源模型

一个场景库 = 一个公开 HTTPS Git 仓库。根目录 `gallery.json` 是可选索引；没有索引时遍历
`plugins/<id>/` 并逐个读清单。索引只用于列出与比对摘要，安装时以仓库里的清单为准；索引
存在但不合法时整个来源报错（`INVALID_INDEX`），不回退到遍历——用户应当知道发布方出了问题，
而不是悄悄装到不一致的东西。

列表与安装共用一份按来源缓存的克隆（`$GINNO_HOME/scenes/.gallery/<sha>/repository.git`，
一小时后过期）。安装用的提交就是列表时看到的提交；离线时沿用上次的克隆并标记 `stale`。

**过期与刷新走 stale-while-revalidate**（2026-12-23，修「获取最新场景卡住」）：慢链路下
克隆 1.7 MB 的官方画廊实测 5–100 秒，远超界面等待的观感。只要磁盘上有克隆，`?refresh=true`
或 TTL 过期都**立刻**用现有克隆作答并在响应里带 `refreshing: true`，克隆在后台进行（每个
来源同一时间只有一个）；克隆完成或失败后，下一次读取看到新提交或 `stale: true` + 错误码。
只有**首次还没有任何克隆**时才同步等待 git（90 秒上限）。前端在 `refreshing` 期间每 1.2 秒
重读一次，列表原地更新，按钮显示「刷新中…」而不是把面板卡在加载态。

## 安装流程

```
POST /api/scenes/installations {id, source?, takeover?}
  fetch     读 plugins/<id>/manifest.json 与 scene.mjs 两个文件对象（普通文件才算）
  validate  扫描器同一套清单规则 · ID 不与内置重名 · 与索引 sha256 比对
  activate  暂存目录（点开头，扫描器忽略）→ 原子替换 → 写安装记录
```

- 新装：目标目录不存在才落位；已存在手工目录返回 `ID_CONFLICT`，`takeover: true` 才替换。
- 更新：旧目录先移到 `.backup-<job>`，新目录就位后删除备份；任何一步失败把旧目录放回去。
- 取消：获取与校验阶段可取消；文件正在搬动时不可中断，任务如实报告落盘结果。
- 单飞：同一场景同一时间只允许一个任务（`INSTALL_IN_PROGRESS`）。
- 每个来源的克隆串行化；任务保留最近 20 个、一小时过期。

## 安全模型

| 环节 | 做法 |
| --- | --- |
| 取码 | 复用 `delegated_chat/connector_git.py`：仅 HTTPS、地址里不允许带账号或令牌、不跟随重定向、清空凭据助手与全局配置、钩子路径指向空设备、浅克隆单分支无标签、90 秒超时。**只支持公开仓库，不使用本机登录凭据** |
| 读取 | 只读两个指定路径的文件对象，带大小上限；软链接（mode 120000）与目录被拒绝 |
| 校验 | 与 `scenes.parse_manifest` 同一套规则；协议版本、渲染方式、大小、UTF-8；内置 ID 保留 |
| 落盘 | 两个文件权限 0400；暂存目录 0700；`os.replace` 原子替换；安装记录 0600 |
| 预览图 | 只提供 jpg/png/gif/webp，上限 1 MiB，由运行时代理（桌面 CSP 不允许前端直连外网） |
| 运行时 | 不变：iframe → Worker → 服务端拒绝 `Origin: null`，三道边界照旧 |

场景没有任何权限（沙箱里没有网络、页面与宿主通道），因此安装不需要权限弹窗。

## 接口

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/scenes` | 原形状不变；由场景库托管的条目多出 `managed`/`source`/`installedAt` |
| `GET /api/scenes/gallery?source=&refresh=` | 索引项 + 本地状态（`installable`/`installed`/`update`/`incompatible`/`conflict`） |
| `GET /api/scenes/gallery/{id}/preview?source=` | 预览图 |
| `POST /api/scenes/installations` | 202 + 任务；`{id, source?, takeover?}` |
| `GET /api/scenes/installations/{job}` | 任务状态与各阶段 |
| `DELETE /api/scenes/installations/{job}` | 取消 |
| `DELETE /api/scenes/{id}` | 卸载（内置 ID 400；不存在 404） |

拿不到来源的克隆时只有两种码：本机没有 `git` 是 `GIT_UNAVAILABLE`（提示安装命令行工具），
其余原因（克隆失败、超时、源过大）统一是 `SOURCE_UNREACHABLE`；读已缓存的对象失败才是
`SOURCE_UNREADABLE`。画廊条目带 `installedAt`（仅场景库托管的场景有）。

错误体沿用项目的结构化风格：`{"code": "...", "message": "..."}`，`code` 为机器码
（`INVALID_GIT_URL`、`GIT_UNAVAILABLE`、`SOURCE_UNREACHABLE`、`SOURCE_UNREADABLE`、
`SOURCE_TOO_LARGE`、`INVALID_INDEX`、`NOT_FOUND_IN_SOURCE`、
`UNSUPPORTED_API`、`ID_CONFLICT`、`DIGEST_MISMATCH`、`INVALID_MANIFEST`、
`INVALID_SOURCE_FILES`、`TOO_LARGE`、`INSTALL_IN_PROGRESS`、`WRITE_FAILED`、
`BUILT_IN_SCENE`、`SCENE_NOT_FOUND`、`JOB_NOT_FOUND`、`CANCELLED`）。契约基线：
`tests/api/openapi_snapshots/scenes.json`。

## 安装记录

`$GINNO_HOME/scenes/.installed.json`：每个托管场景一条（来源、提交号、安装时间、摘要值、版本）。
用于显示来源、判断可更新（版本或摘要变化）、区分手工安装。没有记录的目录视为手工安装，
永不静默覆盖。

## 测试

`tests/api/test_scene_gallery.py`（18 项）用真实的 `git` 子进程，只在克隆那一步把来源换成本地
仓库：索引与遍历两种来源、非法索引、离线缓存、地址规则、预览图类型、两文件原子落盘、摘要不一致、
软链接/目录冒充文件/非 UTF-8、内置重名与协议不兼容、更新成功与失败还原、手工目录接管、默认来源、
单飞与取消、卸载。

## 未做与待验证

- 界面：弹窗下拉框入口、场景库面板、设置页「场景」页签（随后续提交）。
- 真实打包的桌面应用里外部场景尚未验证（README「验证现状」表），安装界面上线前必须先验。
- 画廊仓库当前为私有且 `main` 分支尚无 `plugins/`；匿名取码要求仓库公开。
- P1：自定义公开源、更新角标；P2：带凭据的私有源、本地文件导入、作者提交入口。
