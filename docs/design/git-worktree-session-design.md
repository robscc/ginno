# Git worktree 会话工作区设计（v0.1）

- 状态：**设计稿（2026-12-27 用户拍板 7 条假设）**——只定方案，未开工实现。
- 推翻决策：`project-workspace-redesign.md` §9.4「暂不做：worktree 隔离」（当时判断
  「聊天为主场景」）——2026-12-27 决策改为**每个会话可选一个 Git worktree 作为工作区**。
- 关联：`context_folders.py`（目录库）、`tools/path_policy.py`（路径策略）、
  `tools/session_scope.py`（会话授权快照）、`api/sessions/relations.py`（挂载/fork）、
  `commands/session_cmds.py`（`fork_session_core`）。

## 1. 目标与边界

**目标**：给会话一个隔离的代码工作目录——从用户目录库中的某个 git 仓库切出独立
worktree，会话内的 bash cwd、文件工具、代码面板都落在该 worktree 上；结束时显式
收尾（合并 / 丢弃 / 保留），不污染用户的原检出。

**非目标（P1 明确不做）**：
- 不允许「current ↔ worktree」在已有会话上即时切换（要换就新建会话或 fork）；
- 不做自动回收/自动清理 worktree（尤其「幽灵 runtime」来源未证前不做任何回收逻辑）；
- 不做独立 worktree 的子代理/团队（P3 预留字段）；
- 不做冲突自动解决（冲突交用户）。

## 2. 已拍板的 7 条决策

| # | 决策 | 落地含义 |
|---|---|---|
| ① | **锚点 = 目录库 git 仓库条目默认 + 全局兜底** | 会话挂载的目录库条目里是 git 仓库的条目作为锚点（优先 `primary_folder`）；没有挂载时走全局兜底链（见 §3.1），仍找不到就不给建 worktree（按钮置灰+原因） |
| ② | **存放 = `~/.ginno/worktrees/<repo>/<session>/`** | 会话 worktree 落在 runtime home 内的专用目录，必须配路径豁免与 `session_scope` 改造（见 §4） |
| ③ | **收尾 = 仅显式「结束工作区」按钮 + 归档/删除守卫** | 不设 turn 结束弹窗；归档/删除会话时若 worktree 仍 active 必须拦截并给出选项 |
| ④ | **合并 = 仅无冲突自动合并；冲突交用户；未提交改动先确认自动 commit** | 结束前先 `git status --porcelain`，dirty 弹确认 → `commit`；合并预检走 `git merge-tree`，无冲突才落合并，冲突保留现场交用户 |
| ⑤ | **fork 默认新建 worktree，并修 fork 丢挂载** | `fork_session_core` 现只传 `workspace=""` 且不复制 `context_folders`/`primary_folder`（`commands/session_cmds.py:368-379`）；fork 改为复制挂载 + 从源会话 HEAD 新建 worktree |
| ⑥ | **子代理/团队/委托共享父会话 worktree** | 这些派生会话不新建 worktree，沿用父会话 worktree 路径作为 primary；独立 worktree 留 P3 |
| ⑦ | **P1 不允许 current ↔ worktree 切换** | 会话创建后 `worktree` 字段不可变更；切换只能新建会话或 fork |

## 3. 数据模型

### 3.1 锚点解析（决策 ①）

目录库条目新增**探测字段**（由 `context_folders.probe` / `add_folder` 写入，不要求用户
手填）：

```jsonc
// ~/.ginno/folders.json 的 folders[i]
{
  "id": "f_ab12cd34", "path": "/abs/repo", "access": "rw",
  "vcs": { "kind": "git", "repo_root": "/abs/repo", "default_branch": "main",
           "has_remote": true, "probed_at": "2026-12-27T17:00:00+0800" }
}
```

锚点解析顺序（`resolve_worktree_anchor(session, library)`）：

1. 会话 `worktree.repo_folder_id`（已建 worktree 时固定）；
2. 会话 `primary_folder` 对应条目 `vcs.kind == "git"` → 用它；
3. 会话 `context_folders` 中 `vcs.kind == "git"` 的条目：若唯一 → 用它；多个 → 让用户选（UI 下拉），不猜；
4. **兜底**：对 `primary_folder`（或唯一挂载目录）执行
   `git -C <path> rev-parse --show-toplevel`：命中仓库根且该根不在目录库里时，按
   `repo_root` 创建一个目录库条目（`auto_added: true`, `access: "rw"`）并回写 `vcs`；
   若挂载目录本身是仓库子目录，则 `repo_root` 取 toplevel（worktree 永远从仓库根切）；
5. 仍无 → 不可创建（`no_git_anchor`），不隐式初始化仓库（不替用户 `git init`）。

> 全局兜底不含「硬编码默认仓库」；`settings.json` 可留 `workspace.default_git_repo`
> 作为可选覆盖（P2 再做 UI，P1 只读配置）。解析结果写进会话 meta 的
> `worktree.repo_folder_id` + `repo_path`，创建后不再漂移。

### 3.2 目录布局

```
~/.ginno/worktrees/<repo>/<session_id>/
```

- `<repo>` = 仓库目录名做 slug（`[A-Za-z0-9._-]`，其他字符换 `-`），撞名时追加
  `-<sha1(repo_root)[:8]>`（`folders.json` 里同名仓库并存时用带 hash 的稳定名）；
- `<session_id>` 用完整会话 id（与 `~/.ginno/projects/<slug>/sessions/<id>/` 对齐，便于排查）；
- 该目录是 **git 工作树**，不是会话文件目录（会话文件/上传物仍在
  `sessions/<id>/`）。两者都在 home 内，权限策略必须区分。

分支命名：`ginno/<session_id[:8]>`（冲突时追加 `-2`），`--from` 取基分支当前 HEAD sha。

### 3.3 会话 meta 新增字段

```jsonc
// session meta（runtime 侧，随会话持久化）
"worktree": {
  "state": "active",            // 状态机见 §7
  "repo_folder_id": "f_ab12cd34",
  "repo_path": "/abs/repo",
  "path": "/Users/x/.ginno/worktrees/repo/3f9a...",
  "branch": "ginno/3f9a2c1d",
  "base_branch": "main",
  "base_sha": "15c5abe4...",
  "head_sha": "",               // 每次结束/状态查询时刷新
  "created_at": "2026-12-27T17:10:00+0800",
  "ended_at": "",
  "end_mode": "",               // merged | discarded | kept
  "dirty": false,
  "ahead": 0, "behind": 0,
  "conflict": null,             // { files: [...], detected_at } 冲突时填
  "error": ""                   // 失败态原因（见 §8）
}
```

兼容性：旧会话没有 `worktree` 键 = 无 worktree，行为逐字节不变。`workspace_mode`
不单独设字段——统一由 `worktree.state == "active"` 判定，避免双字段漂移。

## 4. 运行时路径与权限改造（决策 ②，核心改造）

现状事实（实现前必须知道）：

| 事实 | 位置 |
|---|---|
| 会话 primary 路径 = `resolve_session_dirs(folder_ids, primary_id)` 返回的 `primary_path`，无 primary 时 cwd 是会话文件目录 | `context_folders.py:338-372` |
| `primary_path` 驱动 bash cwd、`<workspace>` 注入、代码面板根、tasks cwd、skills 根 | `graph.py:430`、`tools/builtin.py`、`tools/skill_tools.py`、`tools/tasks.py:49,61`、`graph_agent.py:147`、`world_state_sections.py:64` |
| 路径策略：`always_deny` 先判 → 挂载根豁免 → home 内路径只有 `base_dir` / `own_ws` / skill 树豁免 | `tools/path_policy.py:119-200` |
| `~/.ginno` 下路径视为特权路径，挂载时强制 `ro` | `context_folders.py:50-62` |
| 会话授权快照（mid-turn 撤销、`LIB_REVISION`、持久撤销） | `tools/session_scope.py` |
| fork 只带 `workspace=""`，不复制 `context_folders`/`primary_folder` | `commands/session_cmds.py:368-379` |

改造点：

1. **effective primary**：`api/sessions/crud.py:242-248`、`relations.py:277` 两处
   `resolve_session_dirs(...)` 之后统一过 `effective_primary(session, ctx)`：若
   `worktree.state == "active"` 且 `worktree.path` 存在 → 返回 `worktree.path`；
   否则返回原 `primary_path`。**不改** `context_folders.resolve_session_dirs` 的语义
   （挂载集合仍来自目录库）。
   `context_dirs` 仍包含原仓库挂载条目（access 按目录库），让用户可同时读仓库原检出；
   primary 指向 worktree 后，写操作默认落 worktree。
2. **path_policy 豁免**：`_DenyPolicy` 增加 `worktree_real`（缓存键同步），
   `_path_denied(p, base_dir, extra_roots, own_ws, worktree=None)`；判定顺序在
   `always_deny` 之后、`base_real` 之前：`real` 在 `worktree_real` 下 → 放行（可读写）。
   约束：`worktree_real` 必须是 `<home>/worktrees/` 的真子目录（防 `worktree=home` 越权），
   与 `own_ws` 同样的防线；`~/.ginno` 其余内容仍 denied。
3. **`is_runtime_home_path` 豁免**：目录库条目若指向 `~/.ginno/worktrees/...`（用户把
   worktree 加回目录库的场景）仍强制 `ro` 不合适——但 worktree 本身不经目录库挂载，
   走 `session.worktree.path`；保持 `is_runtime_home_path` 对 worktrees 返回 true 作为
   **forbidden**（禁止把 worktree 加进目录库，返回明确错误），权限只从会话字段来，
   避免两个入口打架。
4. **session_scope**：`record_session_auth` / `_LATEST` 的元组扩为
   `(version, context_dirs, primary_path, worktree_path)`；`SessionScope` 捕获
   build 时的 `worktree_path`，`check()` 在 `worktree` 下放行（与 mounts 的 most-specific
   规则同序：revoked 根优先于 worktree）。`forget_session` 清掉。持久撤销
   `revoked_context_folders` 语义不变（按真实路径，不会误伤 worktree，因为 worktree 是新路径）。
5. **不泄露**：`~/.ginno/worktrees/` 下内容不进记忆/知识库扫描、不进会话附件清单、
   备份/同步跳过；`code_fs` 列目录与 `glob/grep` 仍受上述 denied 规则约束，worktree 内
   正常可见。
6. **并发**：同一 repo 同时创建 worktree 用 `git worktree add` 自带锁 + runtime 侧
   按 `repo_path` 串行化（进程内 `asyncio.Lock`/文件锁）。

## 5. 流程

### 5.1 创建（新建会话 / fork）

```
POST /api/sessions  body: workspace_mode="worktree"（新字段，可选）
  或 POST /api/sessions/{id}/fork body: {"worktree": true}（默认 true）
```

顺序（两阶段，失败可清理）：

1. `resolve_worktree_anchor` → 得到 `repo_path`、`base_branch`（默认 `main` 或
   `vcs.default_branch`，当前分支作为备选）；
2. 预检：`git rev-parse --is-inside-work-tree`、`git status --porcelain`（只读，不要求干净：
   worktree 从 base HEAD 切出，不吃用户未提交改动）、`git worktree list` 查重名；
3. `git -C <repo> worktree add -b ginno/<sid8> <home>/worktrees/<repo>/<sid> <base_sha>`
   （`base_sha` 在步骤 2 读到的 `base_branch` HEAD）；
4. 写会话 meta（含 `worktree{state:"active",...}`），随后 `effective_primary` 指向 worktree；
5. 若有步骤 4 失败 → `git worktree remove --force` + `git branch -D` 回滚，不留半成品。

窗口期：`state="creating"` 时禁止进入该会话（新建即阻塞直到完成，UI 显示创建中；失败转 `error`）。

### 5.2 结束工作区（显式按钮，决策 ③④）

`POST /api/sessions/{id}/worktree/end` body: `{"action": "merge" | "discard" | "keep", "commit_dirty": true|false}`

- 未指定 `action`：服务端先返回 `GET /api/sessions/{id}/worktree/status`
  （dirty/ahead/behind/conflict）给 UI 弹确认。
- 顺序：
  1. dirty 检查：有未提交改动（含未跟踪文件，排除 worktree 内 `.git` 文件）→
     若 `commit_dirty` 未确认 → 返回 409 `dirty_worktree`（UI 弹「先自动 commit」确认，
     确认后重发 `commit_dirty=true`）；确认则
     `git add -A && git commit -m "ginno: session <sid8> workspace snapshot"`；
  2. `merge`：见 §6 合并语义；
  3. 成功后 `git worktree remove <path>`（`discard` 用 `--force`，`merge`/`keep` 正常 remove；
     `keep` 保留目录与分支、仅标记 state）；
  4. 写 `ended_at` / `end_mode` / `head_sha`，`worktree.state` 进入终态；
     会话 meta 不再把 `effective_primary` 指向已删除路径（回退到原 primary/会话目录）。
- **归档/删除守卫**：`DELETE /api/sessions/{id}` 或归档时若 `worktree.state == "active"`
  → 拒绝（409 `active_worktree`），错误里带 status（dirty/ahead/behind）让 UI 给三选一
  （结束工作区 / 保持保留并归档 / 取消）。禁止静默丢弃。

### 5.3 fork（决策 ⑤）

`fork_session_core` 修复清单：

- 新会话复制源会话的 `context_folders`、`primary_folder`（当前实现漏了这两项，
  见 `session_cmds.py:368-379`）；`inherited_context_folders` 不复制（fork 是独立会话，
  按自授处理），`revoked_context_folders` 不复制；
- `worktree`：若 fork 参数 `worktree=true`（默认）：
  - 源会话有 active worktree → 新 worktree 从**源 worktree 的 HEAD** 切分支
    （`base_sha = git -C <src_worktree> rev-parse HEAD`，`base_branch` 记源分支名）；
  - 源会话无 worktree → 走 §3.1 锚点 + §5.1 流程；
  - 创建失败 → 整个 fork 失败（返回 `fork_worktree_failed`），不留半个会话；
- fork 出的会话与源会话共享同一 `repo_folder_id`，各自独立 worktree。

### 5.4 子代理 / 团队 / 委托（决策 ⑥）

- **subagent**：`spawn` 时继承父会话的 `worktree` 路径作为自身 effective primary
  （可读写同一 worktree），不调用 `git worktree add`；`context_folders` 继承逻辑
  （`relations.py` 的 `_child_inherited_folders`）保持不变，worktree 随父授权走。
- **team-member / delegation**：同样共享父会话 worktree；并发写由工具层正常操作
  （与今天共享 primary 目录行为一致，不新增锁）。
- P3 预留：`worktree.parent_session_id`（独立 worktree 时记录父会话），P1 不写。

## 6. 合并语义（决策 ④）

只允许 **无冲突自动合并**：

1. 预检：`git -C <repo> merge-tree --write-tree <base_branch> ginno/<sid8>`
   （git ≥ 2.38；不支持则降级为只提供「保留分支交用户」并标记 `merge_unsupported`）。
   返回 exit 0 → 无冲突；exit 1 → 冲突文件清单写进 `worktree.conflict.files`，不落任何变更。
2. `base_branch` 已在主工作树检出时：要求 `git -C <repo> status --porcelain` 为空；
   非空 → 不合并（409 `base_checkout_dirty`，交用户处理）；
   空 → `git -C <repo> merge --no-edit ginno/<sid8>`（此时必为 fast-forward 或
   clean 3-way；再查一次 `status` 兜底）。
3. `base_branch` 未被检出：在 `<home>/worktrees/<repo>/.merge-<sid8>` 临时建
   `git worktree add <tmp> <base_branch>` → `git merge --no-edit ginno/<sid8>` →
   成功删临时 worktree；冲突 `git merge --abort` 删临时 worktree，保留用户原检出不动。
4. 冲突：`state = "merge_conflict"`（或保留 active + `conflict` 字段），不删 worktree、
   不删分支；UI 展示冲突文件清单与「重试 / 丢弃 / 保留」。提供只读接口让用户自行
   `git -C <path> status` 处理；本设计不提供冲突编辑 UI（P2）。
5. 合并后删除 worktree + `git branch -d ginno/<sid8>`（`-d` 会拒未合并，`-D` 仅
   `discard` 且需显式确认）。

## 7. 状态机

```
stateDiagram-v2
    [*] --> creating: 新建/fork 选择 worktree
    creating --> active: git worktree add 成功 + meta 写入
    creating --> error: add 失败（已回滚）
    error --> [*]: 用户重试新建 / 取消
    active --> ending: 点击「结束工作区」
    ending --> active: 失败（dirty 未确认 / base 脏 / 冲突预检失败）
    ending --> merged: 无冲突合并成功 + remove
    ending --> discarded: 用户显式丢弃 + remove + branch -D
    ending --> kept: 用户保留目录与分支
    merged --> [*]
    discarded --> [*]
    kept --> [*]
```

> `merge_conflict` 不新增独立状态：保持 `active`，用 `worktree.conflict` 标记（避免
> 「冲突态能否继续会话」二义性——冲突时用户仍可在 worktree 里继续改）。

## 8. 失败态表

| 错误码 | 触发 | 行为 / 用户可见 |
|---|---|---|
| `no_git_anchor` | 无挂载、兜底也找不到 git 仓库 | 创建入口置灰 + 说明「先挂载一个 git 仓库目录」 |
| `anchor_ambiguous` | 多个 git 挂载且无 primary | 让用户选仓库（UI 下拉），不猜 |
| `repo_not_git` | 锚点条目探测后非 git | 提示重新探测 / 换挂载 |
| `worktree_add_failed` | 磁盘/权限/git 锁/branch 已存在 | 回滚，返回 git stderr 摘要，允许重试 |
| `worktree_create_timeout` | add 超时（大仓库） | 后台清理半成品（仅在确认本进程创建时），提示重试 |
| `worktree_missing` | 用户手工删了 worktree 目录 | `state` 记 `error`/提示重建；会话可继续用原 primary（不崩） |
| `dirty_worktree` | 结束时有未提交改动 | 409 弹确认（自动 commit / 取消）；不自动提交 |
| `base_checkout_dirty` | 合并且 base 在用户主工作树被检出且有未提交改动 | 409，交用户先清理；不碰用户工作树 |
| `merge_conflict` | merge-tree 检测冲突 | 保留 worktree+branch，返回冲突文件清单交用户 |
| `merge_unsupported` | git 版本无 merge-tree | 不自动合并，提供保留分支/手动合并指引 |
| `worktree_remove_failed` | 移除失败（被进程占用等） | 保留 state 并报明路径；不删分支，允许重试 |
| `active_worktree` | 归档/删除会话时 worktree 仍 active | 409 拦截 + 三选一引导（§5.2） |
| `fork_worktree_failed` | fork 时建 worktree 失败 | 整个 fork 失败、清理已建 worktree，不留半成品会话 |
| `worktree_ro_denied` | 试图把 `~/.ginno/worktrees/...` 加进目录库 | 拒绝并提示 worktree 由会话字段管理 |

## 9. 接口草案

| 方法/路径 | 说明 |
|---|---|
| `GET /api/folders`（已有）扩展 | 条目带 `vcs{kind,repo_root,default_branch}`；`POST /api/folders/probe` 返回 git 探测结果 |
| `POST /api/sessions` 新增 body 字段 | `workspace_mode: "worktree"`（默认缺省=普通会话，不改变现有行为） |
| `GET /api/sessions/{id}/worktree/status` | 返回 `{state, path, branch, base_branch, dirty, ahead, behind, conflict, error}`；只读，用于按钮/守卫弹窗 |
| `POST /api/sessions/{id}/worktree/end` | body `{action: merge\|discard\|keep, commit_dirty?: bool}`；返回终态与合并结果 |
| `DELETE /api/sessions/{id}/worktree` | 等价 `action=discard`（需 `confirm=true`） |
| `POST /api/sessions/{id}/fork` | body `{worktree?: bool}`（默认 true）；复制挂载 + 新建 worktree |

后端错误统一 `{ok:false, error:<code>, detail:<human>, data?:{...}}`（与现有
`_sync_error` 同形）；新增错误码登记进 OpenAPI 快照更新。

## 10. 测试清单（实现时按此补）

**runtime 单测**
- 锚点解析：primary git / 唯一 git / 多 git 歧义 / toplevel 兜底自动入库 / 无锚点；
- 路径策略：worktree 内读写放行；home 其余路径仍 denied；`worktree=home` 被拒绝；
  `own_ws` 与 worktree 同时存在；缓存键包含 worktree（改路径后策略生效）；
- session_scope：worktree 放行、revoked 根优先、mid-turn 撤销仍生效、持久撤销不误伤；
- `is_runtime_home_path` 拒绝把 worktrees 加入目录库；
- 创建/结束状态机：两阶段失败回滚（add 失败无残留分支/目录）；`creating` 不可进入；
- dirty 确认路径：无确认 409、确认后 commit 一条、`discard` 需 `confirm`；
- 合并：无冲突 merge-tree 成功、冲突返回文件清单且不落变更、base 被检出且脏 → 409、
  base 未检出临时 worktree 路径、merge_unsupported 降级；
- 守卫：DELETE/归档 active worktree → 409；
- fork：复制 context_folders/primary_folder；有源 worktree 从源 HEAD 切分支；无源
  worktree 走锚点；建失败整个 fork 失败且清理；fork 不复制 inherited/revoked；
- 子代理：继承父 worktree 路径为 primary，不新建 worktree。

**集成（真实 git 临时仓）**
- `git init` 临时仓 → 创建 worktree（断言 `git worktree list` 2 条）→ 写文件 → 结束
  合并（断言 base 分支含提交、worktree 目录已删、branch 已删）；
- 冲突场景：两分支改同一行 → 结束返回冲突清单，worktree 与分支保留；
- dirty 场景：未提交文件 → 409 → 确认 commit → 合并成功；
- git 版本降级分支（mock `merge-tree` 不存在）。

**web / e2e**
- 「结束工作区」按钮仅 worktree 会话显示；状态徽标（active/冲突/保留）；
- 归档/删除守卫弹窗三选一；
- fork 菜单默认勾选「新 worktree」；
- 代码面板根、bash 提示符显示 worktree 路径；
- 按 `CLAUDE.md` 红线：新增 `aria-label`/`data-testid`，不建子目录 `conftest.py`。

## 11. P1 / P2 拆分

**P1（MVP，全部按上述 7 条）**
1. `folders.json` vcs 探测字段 + `probe` 输出；
2. 会话 meta `worktree` 字段 + `effective_primary`（crud/relations 两处调用点）；
3. `path_policy` / `session_scope` / `is_runtime_home_path` 豁免改造；
4. 创建（两阶段回滚）、结束（dirty 确认 + merge-tree 无冲突自动合并 + 冲突交用户 +
   discard/keep）、归档/删除守卫；
5. fork 修复（挂载复制） + fork 默认新 worktree；
6. 子代理/团队/委托共享父 worktree；
7. 前端：创建入口、状态徽标、结束按钮与守卫弹窗、fork 选项；
8. 测试按 §10 补齐；OpenAPI 快照更新。

**P2（P1 稳定后再做）**
- current ↔ worktree 切换（P1 明令禁止）：需要停 turn、重建工具、迁移上下文与产物；
- 冲突解决 UI / 合并策略选择（squash / rebase）；
- `settings.json` 的 `workspace.default_git_repo` 配置 UI；
- 多仓库会话（一个会话多 worktree）——当前单锚点；
- 批量清理「保留」的 worktree（用户显式触发，非自动）。

**P3**
- 子代理独立 worktree（`worktree.parent_session_id` 预留字段）；
- worktree 资源状态面板（ahead/behind 实时刷新）。

**永不做（在幽灵 runtime 来源证实前）**
- 任何基于进程退出/崩溃的自动 worktree 回收或清理逻辑。

## 12. 已知风险

| 风险 | 说明 / 缓解 |
|---|---|
| `~/.ginno` 属于特权区域 | worktree 是 home 内唯一可写豁免区，必须严格限制为 `<home>/worktrees/` 真子目录，测试覆盖 `worktree=home` 越权 |
| 大仓库 worktree add 慢/超时 | 两阶段 + 超时清理半成品（只清本进程建的）；UI 显示 creating |
| 分支同名 | `ginno/<sid8>` 冲突追加 `-2`；fork 时 session id 唯一天然避碰 |
| base 分支状态 | 不自动 checkout/stash 用户工作树；脏了就让用户处理（`base_checkout_dirty`） |
| 用户手删 worktree | status 探测 → `worktree_missing`，会话可回退原 primary，不崩 |
| 磁盘占用 | 保留（`kept`）的 worktree 累加；P2 提供显式清理，不在 P1 自动删 |
| git 版本 | `merge-tree --write-tree` 需 ≥2.38；低版本降级 `merge_unsupported` 不自动合并 |

## 13. 被本设计推翻的 PARKED 条目

`docs/design/project-workspace-redesign.md` 中：
- 头部状态行「⏸ 已挂起（PARKED）」保持，但 §9.4「**暂不做**：worktree 隔离…」条目
  改为指向本设计（2026-12-27 用户决策推翻）；
- §9.2 P1-P4 清单不并入本设计（项目工作空间重设计仍 PARKED），只在 §9.4 加注；
- 本设计不依赖 project-workspace-redesign 的 P1 实体，锚点走现有目录库
  `folders.json`，独立可做。
