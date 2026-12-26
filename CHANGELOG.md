# Changelog

All notable changes to Ginno are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning is
[SemVer](https://semver.org/) — pre-1.0, expect breaking changes in minor
versions.

## [Unreleased]

## [0.8.0] - 2026-12-26

- 桌面端新增单实例保护：再次启动 Ginno（重复点击图标、或在旧版本仍运行时打开了新包）不会再拉起第二套壳和 sidecar 去抢 8787 端口——新进程只把已运行的窗口唤到前台后退出；正常退出时会提前释放实例锁，⌘Q 后马上重开无需等旧 sidecar 收尾。用独立 `GINNO_HOME` / `GINNO_RUNTIME_PORT` 并排跑实例的调试方式不受影响。
- 桌面端新增**菜单栏托盘富面板**：左键点托盘图标在其下方弹出原生浮窗（不抢焦点），分「运行 / 会话 / 用量」三页；会话页签显示最近 12 条会话，点定时任务的会话直接进入该次执行的实例回放；用量页用折线图 / 柱状图展示 7 天趋势与模型分布；提供深色 / 浅色 / 像素三套皮肤，浅色与像素主题对齐设计原型，中文回退 PingFang SC；点面板外任意位置或按 Esc 自动收起。托盘面板 helper 已打进安装包；托盘动画与状态更新改由主线程执行，修复 macOS 上 `Must only be used from the main thread` 崩溃。
- **智能体独立配置**：固定个人会话身份，按智能体分别管理会话、技能、记忆、本能与子智能体配置；团队与智能体同级，按话题隔离投递与目录授权；保留公共知识库和带来源标签的公共后台任务。
- **智能体设置页重构**：七页签 + 常驻保存栏 + 切换确认保护草稿；统一头像设计（图形 / 像素画 / 渐变）；支持记忆全文审阅、索引与全局文档管理、审核、分享记录与注入模拟；补齐技能筛选、子智能体模型编辑与技能并发保护；中英文提示统一迁入词典。
- **记忆 P1**：聊天中可对单条消息、选区或整个会话主动分析并收集记忆；设置页可从本人历史多选来源、查看来源、审核纠正与冲突、归档和恢复；区分项目 Hindsight 与个人私有记忆，空闲和归档提炼默认关闭、启用后只产待审候选；新增变更记录、候选通知与失败反馈，被归档或被替代的条目不再注入和检索。
- **自动记忆**：新智能体默认启用单轮自动记忆——普通原生个人会话回合完成后约 8 秒合批提炼，可靠的用户事实写入本人私有记忆，复杂表述、纠正目标不明或冲突时保留审核；捕获与保存前复核许可、过滤明确拒绝与敏感输入，保留来源与撤销，Hindsight 不自动双写。修复自动记忆合批的两个并发竞态（重复入队重置合批批次、drain 不等正在运行的那一轮）。
- 记忆提案审核列表精简为单行，按需展开编辑与来源；过期提案可直接拒绝，不再被 `base_revision` 版本锁拦住（`proposals.json` 仍保留拒绝台账，防止已拒绝的事实被自动重建）。
- **技能安装闸门**：安装技能时对整目录（SKILL.md + 脚本 + 资源）计算 sha256 清单并锚定内容基线，加载时比对，安装后被改动或待确认的技能在所有运行时入口停用；随包安装脚本只列出、从不自动执行，带脚本或静态扫描判定为高风险（管道执行、读取凭据、写 SSH、隐藏 Unicode 等）的技能安装为待确认，需逐条勾选确认后才启用；`use_skill` 对未批准脚本追加禁跑提示；设置页显示来源、扫描级别与完整性徽标。启动时一次性回填历史技能指纹（安全技能直接确认，带脚本或高风险转待确认，不自动信任新投放）。
- 支持将技能直接安装到当前智能体（对话工具与设置页均可选择全局或当前智能体）；技能目录扫描跳过 `.venv`、`node_modules` 与工具缓存等目录，避免重复计算指纹阻塞对话。
- **本地子代理任务交付**：单独派发和批量计划支持 `input_files` 只读输入与 `expected_outputs` 必交产物，运行时复制输入、校验必交文件、登记父侧产物并向直接依赖交接；任务面板可预览产物并提示失败；重试会使已完成下游失效，失败回滚只清理本次产物。
- Ginno 子代理与计划条目必须显式指定已注册的 `agent_type`，直接命令改为 `/subagent <agent_type> <goal>`，计划卡增加类型选择器；worker 注册表按活性回收状态，执行器退出后不再永久显示 working，新增 `stale` 态与重启扫描。
- **任务中心 P2**：右栏「运行」面板新增「已完成的子代理」分组——成功 / 失败 / 取消计数，按智能体 / 团队 / 来源 / 时间范围筛选，支持分页、批选清理、撤销与自动归档设置；定时任务「执行记录」支持删除（连带影子会话）。
- **紧凑桌面界面**：统一五档语义字号（随三档根字号缩放）与系统字体栈；聊天工具记录减重、输入区按自身宽度收纳次要操作；侧栏页脚改为四入口 + 更多菜单，标题栏 48px，窄栏下任务标题可读；右栏与任务列表紧凑化，产物文件名提供独立键盘预览入口；智能体设置、全局子智能体类型卡片与侧栏智能体 / 团队切换按钮收紧；修复三处弹窗标题同色不可读。
- 直播过程卡不再随流式事件伸缩——固定高度（单行组头 + 最多三行预览，只显示组里最后几条记录），点击打开可滚动的明细弹窗（Esc / 遮罩 / 关闭按钮退出）；记录较少时不预留空白行，保留思考摘要；turn 结束后的折叠组保持原样。
- 聊天细节：预览文件时显示可复制的文件路径并支持打开所在文件夹；空输入框内 500ms 内双击退格取回待注入消息并把光标定位到末尾；子代理回报与清单更新按到达顺序插入气泡，移除子代理启动空行并收紧连续回报间距；热切换自动续跑合并展示并保留压缩前的轮次标识；图片预览 Lightbox 挂到 body，图片菜单支持复制到剪贴板；托盘会话列表与 `/btw` 侧问各自独立滚动，不再遮挡底部按钮与主输入框。
- 运行中刷新页面后在执行的工具调用回放为 pending（不再丢失「运行中命令」），中途接入的进行中回合用服务端权威计量预置（耗时 / token 不再从 0 开始）；切换会话后进度条不再重复或跨会话残留；侧问计入托盘运行数，修复引用渲染和列表溢出。
- 编辑工具 `edit_file` 成功时返回带行号的变更 diff（超长截断），替代裸 "ok"；bash 工具超时或手动停止时只结束前台命令，`cmd &` 起的后台服务不再被连带杀掉；路径拒绝提示会点明自身会话目录可达，并说明 `sessions/` 父目录受保护。
- 上下文压缩改进：回合中压缩增加触发滞后、失败退避与分批短摘要（摘要请求使用独立短提示词、关闭流式与分片看门狗并限制超时，不改主对话模型）；按上下文净增长预测压缩并校准回合中的用量；压缩完成后上下文圆环与「接近压缩阈值」建议卡立刻回到压缩后的水位，预警判断只认真实对话调用。
- 会话操作：允许在回合运行中复制会话（只读已提交的检查点，无法确认边界时保留保护）并排除未结束回合；复制大会话时只重建当前检查点依赖链；停止回合时保留尚未落盘的用户消息并拦截迟到写入。
- 模型请求头补上 `X-Hybrid-Session-Id`（复用 `x-session-id`）；工具参数校验失败一次列出前 3 条错误（不回显原始参数值），并区分工具缺参、连接关闭与编辑匹配失败；Chrome 扩展 ID 改为按扩展公钥生成，修复扩展连接原生宿主被拒。
- 桌面端退出加速：空闲 WebSocket 退出时间从约 3.2 秒降到约 0.23 秒；新增 Runtime 交接锁，避免快速重启时新旧后端抢数据目录锁；退出时活跃回合增量维护遗言，全局与会话 MCP 并行收尾，移除 MCP 收尾多余的 sleep。
- 长会话性能优化：隔离已提交快照、增量维护展示索引、按需校验技能与估算 Token、合并渲染与轮询、保护置顶会话并回收空闲连接；普通会话历史改为按需读取，修复程序化定位覆盖阅读锚点与 Home 后分片补挂推走首行。
- 场景库刷新改为 stale-while-revalidate：已有缓存时立刻返回并在后台克隆，刷新不再长时间卡在「正在读取场景库…」；今日会话封面显示所选 WebGL 场景的真实首帧；代答请求卡片的多问题选项改为每行一个，不再被文本中的斜杠拆开。
- **代聊 P2**：新增全局代聊收件箱（侧栏入口 +「需要我处理 / 正在进行 / 已完成」三分组 + 行内处理决策 / 接管 / 结束）；旁听窗重做为聊天窗口（固定顶栏 + 对话区 + 输入栏），支持接管期间本人直发、一次性插话与待决事项双端处理；原会话新增动态进度卡与气泡时间；支持一个委托带多个联系人（草稿、上下文与投递按实际收件人隔离，确认卡显示收件人人数与账号，每人独立回执与异常核实）；支持按联系人管理长期口吻偏好、按委托授权结案联动本地 TODO / 日程（默认关闭）、在创建表单与旁听设置中管理无回复提醒；聊天里的一句话交办直接弹出确认卡，展示模式说明与授权边界，创建表单草稿支持保留与版本化恢复（无法确认收件人授权的旧草稿不恢复）；旁听私下指导与本人直发草稿互相隔离并支持恢复；全自动代聊可在原会话直接授权并审核后续草稿。
- 代聊新增**智能跟进提醒**：委托动作 `set_followup`（`remind_after` 秒数，60 秒–30 天；`null` 取消）设置「发出后 N 秒对方未回复则提醒我」。到期只在代聊收件箱的「需要我处理」分组里给该委托加一条「对方未回复，该跟进了」提示并推送 `delegated_chat.updated`，每次设置后只提醒一次；对方回复、委托结案或重启后都不会重复提醒。提醒只面向用户，**不会替用户向联系人发送任何催办消息**。
- 会话关联管理面板改为紧凑管理面板：移除原生 `window.confirm`（Tauri WKWebView 不支持），停止空闲会话不再误报「已完成」，执行器失联显示 `stale`，行内操作不可用时说明原因。
- 电脑操作实验：原生窗口执行失败改为 12 个固定错误码的中英文原因与人工检查步骤，区分未派发与回读结果未知，不再统一显示 FAILED；保持原生权限、窗口校验、一次性授权与禁止重放不变。
- 界面文案统一走词典，修复设置窗口切换语言后已打开聊天窗口不同步的问题；新增硬编码文案与文件名大小写冲突检查接入 `make check` 与 CI，并修复 macOS 默认磁盘上 `make app` 因仅大小写不同的文件名失败。

## [0.7.0] - 2026-12-17

- 主回合运行时，在已有会话的输入框**开头**键入 `/btw` 即可进入侧问（后面可直接跟问题，支持紧接中文）；输入框中间出现的 `/btw`、新建会话首页都不触发，输入法合成过程中不误判。侧问规则不变：只读、不打断主回合、不进入主对话历史。
- 子代理改为按任务记录恢复：派发时先把任务说明、尝试次数、父子关系与所属清单落盘，重启后即使没有遗言、遗言过期或损坏，也能恢复本地子代理和等待中的任务树。用户主动停止或取消的任务不恢复；恢复过程中再次重启，改为等人工确认。外部操作（发消息、提交等）仍不保证恰好执行一次。
- Hindsight 记忆服务的地址和记忆库可配置：优先读 `~/.config/ginno/hindsight.json`（`url` / `banks` / `ui_url`），其次环境变量 `GINNO_HINDSIGHT_URL`，默认仍是 `http://127.0.0.1:8888`，旧行为不变。设置 › 智能体 › 记忆新增 Hindsight 卡片，显示连接状态、记忆与观察数量，可直接打开管理界面。
- Codex 模型的思考档位与响应速度按模型能力区分：GPT-6.3 Astra 思考上限为 Max，速度支持 Fast、不支持 Ultrafast；GPT-6.2 Sol / Astra 保持 Ultra 与 Ultrafast。旧配置不用改，读取时按能力表生效。非 Codex 模型的请求不变。
- Codex 模型新增持续推理（实验）：支持该能力的模型可以把会话切到「持续推理」，交给模型长时间推进同一任务；开启时思考强度由模型自行决定，换模型或供应商不继承。连接需先声明模型支持（`model_reasoning_modes`），未声明时界面不出现该选项，非 Codex 模型不受影响。

- 连接器与本机根会话新增[电脑操作实验入口](docs/dsh-cua.md)。可显式选择原生或 DSH，检查缺失条件，为系统 TextEdit 单窗口授权一次观察或向下滚动，随时拒绝、撤销或接管。未核验的动作不会自动重放或切换后端。

- 顶栏新增[会话关联管理](docs/design/linked-session-subscription.md)。同一会话的双向订阅和派活合并展示，可分别取消订阅、停止向对方回传、解除单向派活或清理已确认失效的记录。停止任务单独确认。

- 浏览器授权可按扩展实例或专用浏览器及站点来源管理，支持会话允许、本机持久允许或拒绝、撤销和再次询问。聊天回执区分用户活动、目标变化、派发前否决与超时，支持起草只读检查。页面树和任务日志的快照详情显示读取方式、重置原因与字节变化。见[操作回执与会话资源](docs/session-action-receipts.md)。

- 聊天中的浏览器和文件操作会提示影响范围，按运行时回执区分阻止、派发、未知和核验结果。接管卡只交回本会话指定的标签。右侧「运行」可查看和确认释放本会话资源，失败后按原句柄核对恢复。详见[操作回执与会话资源](docs/session-action-receipts.md)。
- 修复团队多目标回执互相覆盖和关闭工具门槛后短快照仍触发的问题。

- 修复首页问候语导致的水合错误：静态导出预渲染的是构建那一刻的分时段问候，浏览器在另一个时段打开时文本不一致，React 报 #425/#418 并整页改为客户端渲染（CI 的界面回归在构建与运行跨 6/12/18 点时整批误红）。现在首帧是与时钟无关的一句，挂载后再换成分时段问候。
- 场景库接口小修：拿不到来源克隆时，「本机没有 git」单独报 `GIT_UNAVAILABLE`，其余原因统一为 `SOURCE_UNREACHABLE`（此前与 `SOURCE_UNREADABLE` 混用）；预览与安装在拿不到克隆时先报原因、不再误报「没有这个场景」；画廊条目补上安装时间。
- 场景库安装（服务端）：今日会话的动画场景可以从公开的画廊仓库安装、更新、卸载——`GET /api/scenes/gallery` 浏览（可选索引，无索引时遍历 `plugins/<id>/`），`POST /api/scenes/installations` 走获取、校验、落盘三个阶段，`DELETE /api/scenes/<id>` 卸载。安装只搬运两个文件、不执行插件代码；取码沿用代聊插件那套仅 HTTPS、不带凭据的 `git` 调用，落盘前用扫描器同一套规则校验并比对索引摘要，暂存后原子替换，更新失败自动放回旧目录；手工安装的目录不被覆盖，需显式接管。弹窗入口与设置页随后续提交加入。
- 跨设备会话同步第七批（附件）：`ginno sync send --files` 与「设备与同步 › 连同上传的附件」——只带会话 `uploads/` 目录下的用户上传件，不带智能体工作区（含 `.env` 一类）与符号链接；单文件 10 MB、总量 50 MB；带校验和；落到对方会话自己的 `uploads/` 并登记到文件表，同名不同内容不覆盖。默认关闭。
- 跨设备会话同步第六批（回合结束自动同步）：`ginno sync send --auto` 与「设备与同步 › 每回合结束都自动同步」——开着之后每结束一个回合，新消息在后台发给对方；失败不影响回合本身，对方回来后补齐。
- 跨设备会话同步第五批（远程继续）：已交接的会话里照常打字，由持有执行权的设备执行，事件回放到本机、只读副本跟进到最新（`ginno sync run`）。只有用户在界面发起的回合会转过去，后台入口照旧拒绝；对方没响应就明确失败，绝不退回本地执行；附件、@提及、技能带不过去，入口禁用。
- 跨设备会话同步第四批（执行权交接）：`ginno sync send --handoff` 与「设备与同步 › 交接执行权」——把一段对话交到另一台设备上继续，交出方变为只读；交回落回原会话；对方失联时可用 `ginno sync reclaim` 单方面接回。同一时刻只有代次最高的一台设备可写，两台设备每次通信都互相对账，双写一定会在下一次通信时被发现并自动收敛。
- 跨设备会话同步第三批（只读镜像）：`ginno sync send --mirror` 与「设备与同步 › 发送只读镜像」——对方得到一份随时跟进但不能发言的副本；只读在服务端拦截（回合、`/compact`、`/clear`），要接手就 `/fork`。发送方不能把对方已在使用的副本悄悄降级为只读。
- 跨设备会话同步第二批：桌面版内置（设置 › 数据 › 设备与同步：启停、配对、收件箱、发送会话，中英文），命令行在桌面版管理同一数据目录时自动改为通过它操作；「发送最新进展」只追加新增消息、不新建副本；`ginno node --sync-only` 供无桌面 Linux 常驻。修复邀请证书指纹核对未生效、两进程同时首次生成设备身份导致密钥与证书不配对。
- 跨设备会话同步（实验，命令行）：通过 Tailscale 配对两台机器，把一个会话作为独立副本发到对方（`ginno sync`），对方接受后带着完整上下文继续对话。每台设备用自己的模型连接，对端模型在本机不可用时会明确提示；副本回到原设备时恢复它最初的模型。macOS 与无桌面 Linux 通用。
- 每次模型请求在用量日志里记录延迟分解：退避等待、首片与首个内容分片的延迟、流式时长、与上一步之间的间隔及其中的工具执行时间，并标记缓存是否命中；运行日志同步写一行 `model_latency`。新增只读报表 `scripts/usage_latency_report.py` 查看各模型的分位数。回合行为与事件不变，为后续性能优化提供数据依据。
- 回合右下角的「↑」改为回合结束时的上下文大小；点开明细新增模型调用次数、累计输入、缓存命中率、新增处理的输入、输出中推理占比。此前显示的是各次调用输入的累计，21 万上下文调 30 次会显示 600 多万。
- 回合里连续调用工具更快：检查点写入不再每次重读日志和重建父状态，每轮工具调用的固定开销从约 130 毫秒降到约 15 毫秒。落盘时机与内容不变。
- 主回合运行时可以在输入框点「侧问」顺便提问：回答显示在独立卡片里，不打断主回合，也不进入主对话历史。侧问只能读取文件（read_file、glob_files、grep_files），写文件或执行命令的请求会被直接拒绝。同一会话同时只能有一个侧问，卡片在刷新后消失。
- 自动压缩连续失败或压不下来时自动暂停一段时间，不再每轮重试。会话的「上下文动态」面板会显示暂停原因，手动压缩不受影响。
- 远程 MCP 服务器支持 OAuth 登录（实验）。添加服务器时勾选「使用 OAuth 登录」，保存后在服务器卡片上点击「授权」完成登录，令牌到期自动刷新；浏览器无法跳回时可粘贴跳转链接。
- 新建会话首页加入「今日会话赛道」。展开可查看运行中、待处理和已结束的会话，点选骑手可打开原会话或定时执行记录。
- Code Mode 成为正式能力。支持的本地会话在新回合自动使用，通用设置移除实验开关。工具操作沿用权限规则，已有审批可继续处理。
- 在 Codex 模型的聊天输入框里通过闪电按钮选择跟随连接、Fast 或 Ultrafast。速度从下一条新消息生效，思考强度仍独立设置。
- 通用设置的高级分组加入默认关闭的实验开关「超长工具输出落盘」。工具结果因过长被截断时，完整输出保存到工作区，模型可按提示用 `read_file` 分页取回。

## [0.6.0] - 2026-12-09

### 代聊与会话协作

- 在会话顶栏发起和旁听代聊，可打开独立窗口、引用来信或已发消息，以及把主会话中的消息交给代聊作为私下指导。批准当前版本的草稿后才会对外发送。
- 在连接器页通过 Git 安装和管理代聊插件，查看运行状态。支持符合协议的连接器查询最近单聊、核对联系人及在浏览器重新授权。
- 通过「订阅会话」搜索其他会话，选择回传进度或在结束时回传一次。已有手动关联会在启动时迁移为进度订阅。派活与订阅同时生效时，完成回报会去重。
- 会话右栏的「运行」页签可查看本会话的执行清单。修复子代理重启续跑后的结算与回传，并合并同一回合的历史和实时内容。

### 后台任务与工具

- 运行中的受支持构建或测试命令可以转到后台，保留原进程、日志和超时。未登记的适用命令可在确认后按工作目录登记，后续可在设置中管理。
- MCP 长调用支持转后台，对接提供任务协议的 MCP 服务时可恢复查询远端任务。MCP 应用可在右栏打开，对话和应用共享实例与更新。
- repl 超长结果支持 TOON 压缩。结构一致的表格每列只写一次键名，输出限额内可保留更多行。Bash 默认直接运行 `grep` 和 `rg`，可显式用 `rtk` 压缩输出，也可在设置里按命令配置自动改写。
- SOPFlow 可通过本机无界面入口交办任务。修复打包版对 CLI `exec` 的转发及 Multica 续接时的 Code Mode 任务隔离。

### 工作流与知识库

- Workflow Studio 可确认版本和参数后运行，查看最近的运行摘要，并在版本历史与相关定时任务之间跳转。切换节点时保留草稿，并在保存时校验版本。
- 改善知识库导入、编译、编辑和草稿恢复。大图谱支持定位和导航，引用可集中管理。Agent 可提交记忆供审核，并通过语义召回使用知识库。

### 界面与稳定性

- 新增像素桌面主题。窄窗下可聚焦对话，并保留运行分类计数和设置控件。手动归档会话立即移入已归档。
- 浏览器连接器 1.0.8 将标签页查询从页面操作队列中独立出来。超时或取消时撤掉等待中的命令，断开后清理旧连接的队列。
- 对话压缩按历史耗时估算进度，手动压缩回执归入「上下文动态」。开发热切换失败会显示在应用通知里。
- 恢复 macOS 模型请求的系统代理，并让企业微信长连接使用系统代理，支持 SOCKS。

## [0.5.6] - 2026-12-02

### 聊天与文件

- 历史压缩显示整理和保存两个阶段及已用时间，断线重连后恢复进度。自动压缩完成记录可在「上下文动态」查看，手动压缩会报告成功、跳过或失败。
- 规则和记忆更新可在「上下文动态」中查看。任务命令支持向上预览、固定和复制。
- 聊天附件、本地产物和代码面板支持播放 MP4 和拖动进度。播放出错时可重试。
- 外部程序派发的用户消息会在已打开的会话中实时显示。

### 工具与设置

- 新增默认关闭的 Code Mode 实验功能，可在一次 Python 调用中编排读取、搜索、写入和 Bash。各操作沿用工具权限审批，执行步骤可在聊天和历史中查看。
- 通用设置使用单列分组和固定导航，可直接跳到各设置分区。

### 会话集成与稳定性

- 会话支持独立配置 Streamable HTTP MCP。管理员可预登记信任目录、凭据引用和允许透传的追踪头。
- Multica 续接时可更新会话的任务环境，后续 Bash 执行使用当前任务的环境变量。
- 修复后台本能分析与聊天并发时的事件循环错误，以及解析模型分块回复时的报错。

## [0.5.5] - 2026-11-30

### 聊天与恢复

- 长会话向下滚动时自动显示后续消息。改善打开会话、发送消息、搜索定位和跳到最新消息时的滚动体验。
- 聊天正文渐进显示。思考摘要折叠标题单行展示，执行过程显示成功和失败的步骤数。
- 压缩期间保留草稿并暂停发送，防止重复压缩。Responses 流内服务错误从原回合断点重试。
- 修复重启后中断回合恢复和停止待答回合的状态。支持按会话取消员工订阅，将会话失败原因同步给订阅方。

### 语音、图片与文件

- 接入 `qwen3-asr-flash-realtime`，支持从设置选择语音模型、实时回显和回填草稿。补齐 macOS 麦克风签名权限与快捷键同步。
- Responses 连接可接入 Magpie 生图，支持继续编辑会话中的生成图片、统计生图用量和将图片另存到指定目录。
- ZIP 附件支持可折叠的文件树预览。修复带端口的本地预览链接卡。

## [0.5.3] - 2026-11-27

### 长会话

- 会话内查找按实际可见文本匹配，定位时自动展开所属卡片。流式更新保留已选命中。空查找不下载索引，同一历史版本复用索引数据。（#359、#362、#369）
- 转录窗口随阅读位置和查找结果移动。相同 640 轮样本定位最早消息时，挂载行数由 1,280 降至 80。（#360）
- 首屏按完整轮次加载最近历史，工具正文展开时读取。同一 640 轮样本首屏历史响应由 4,343,711 B 降至 35,159 B，减少 99.19%。全文查找、复制、导出及历史 diff、图片和 Mermaid 回放保留。（#361）
- 切回会话恢复阅读位置。首次加载历史失败时显示原因，可原地重试。（#364、#371）
- 重载会话时，最新一轮的短编辑 diff 恢复默认展开。旧轮仍可按需打开。（#373）

### 文件和产物

- 文件引用打不开、系统打开失败、Finder 定位失败或下载失败时，显示原因。图片预览区分解码失败与文件缺失。（#363、#368）
- 已移动的文件可手选重新关联。重启保留待关联记录，连续切换预览时只显示当前文件的响应。（#365–#367）
- 启动迁移只处理符合旧版格式的附件和分析结果，保留工作区及 Obsidian 报告的原路径。（#372）

### 界面

- 恢复聊天操作卡的运行指示，收纳工具错误。关闭的系统提示在流式更新与历史同步期间保持隐藏。（#357、#358）

## [0.5.2] - 2026-11-25

### 聊天和任务

- 自动折叠聊天中的工具步骤、子代理回报及清单更新。失败、已停止和等待回答的回报仍直接显示。操作卡左缘按状态着色，并可关闭流光。
- 清单节点直接显示任务状态。修复转达问答与父会话唤醒竞态、同一次调度重复发送原生通知，以及首次勾选待办时礼花未绘制。
- 恢复聊天中的本机预览链接。文件在工作区外时，提供加入工作区的入口。

### 模型和上下文

- 按模型标签识别 Codex 档位及兼容协议。修复模型热切换及配置并发问题，按请求展示流式思考摘要。
- 压缩进度跟随实际阶段。轮中压缩后的历史回放只显示简短提示，避免大段摘要撑开聊天区。

### 性能和可靠性

- 按动画帧归并聊天增量，按需载入 Markdown 语法高亮。优化会话索引和 checkpoint 尾部读取，重型文件和表格预览移出事件循环。
- 精简 macOS arm64 包内的原生库符号、draw.io 和 Monaco 资源，并排除 pandas 测试数据。
- 串行化 MCP 配置更新，原子提交待办同步账本，修复项目 ZIP 的目标目录解析。
- 热更新单测使用 Homebrew 测试桩。单测失败时显示用例和完整日志的位置。

## [0.5.1] - 2026-11-22

39 commits since 0.5.0。主题：**任务运行面板/停止链路、产品与键盘交互五项、
压缩流程审计修复（三项 P0）、worker 代答（relay）、编辑 diff 体验、托盘与
构建健壮性**。

### 任务总览与停止链路
- 停止请求携带会话身份、支持非默认项目（`_slug_of` 取真实 slug）；乐观移除
  与停止/刷新双失败竞态修复，失败后任务行可见可重试（d3b7c5e，5652464）。
- 徽标轻量计数：面板关闭时只取六类计数（mtime 增量索引，不再周期解析全部
  历史 JSON）；总览收集移出事件循环（d3b7c5e，#266）。
- 重启恢复状态原子落盘（tmp+rename）；托盘 12 帧逐名预检（Make/cargo 共用，
  缺哪帧点名哪个）；按路径触发的 Linux 浏览器冒烟 job，跳过不算通过（#266）。
- 运行状态三档：服务端 phase 真源（执行中/等你处理/已排期），仅剩排期不再
  报"进行中"；任务标题真按钮、键盘序在停止之前（2e018ee，#271）。

### 产品与键盘交互（P1×3 + P2×2 + 验收缺口×2）
- 环境变量设置防误写：首拉失败仅重试不可保存、无修改不可保存、保存失败保
  草稿；设置读写走 jsonStrict，非 2xx 错误体绝不会被当文档写回。
- 工作流：内置项明确徽标无删除按钮；自建删除确认含名称、失败行内可重试；
  新建默认顺序步骤编辑器（不写 JSON 即可建链式工作流），JSON 为高级模式、
  无损才切换、坏节点定位到步骤。
- ConfirmModal 焦点陷阱：默认聚焦取消、Tab 循环不出弹窗、Esc 不误关底层
  面板、关闭回焦触发器；任务行可键盘打开。

### 压缩流程（审计修复，三项 P0）
- turn 中压缩尾窗回退到配对 AIMessage，孤儿 ToolMessage（→模型 400）归零；
  节流改模块级状态并修 langgraph config 注入失效的深层根因（事件/会话感知
  首次真正生效）；forecast 增量排除 context_baseline，压完即再压的循环消除
  （0d7e204，#272，f5e441b）。
- 用量口径：五处聚合跳过合成基线行（TopBar/用量页不再虚增 input/calls）；
  microcompact 保留 1200 字符头部摘录（可配），摘要模型不再面对被挖空的
  原料；机器注入不计用户轮、二次压缩豁免 20000 截断、竞态重试按时序重建。

### Worker 代答（relay）
- worker ask_user 中断透传：订阅方代答（qid 凭证/幂等墓碑/条件注入）、
  relay_answer 默认 allow + 前端折卡片（e2ce562，6bba99d，e4e859d）。

### 界面与体验
- 编辑 diff 全量上线：edit/write/bash 气泡内联红绿 diff，历史默认收起仅最新
  turn 展开（c7edb0a，2e13ef2）；工具参数流式预览 tool.args_delta（0899209）。
- 后台任务卡命令行三件套（点击展开/零延迟 tooltip/复制，be7517d）；上下文
  文件夹下拉自适应 flip 与右缘锚定（1f89fd0，ce1a7d1）；侧栏 A2A peer 展示
  （4978423）；托盘左键菜单、彩虹描边流光、▶N 徽标收敛（e654206，b9675c7，
  3d89bdd）；AIMessage 裸 markdown 图引用修复（d1a6658）；历史编辑等一系
  列任务面板口径修复（6612179，e9dbd99）。

### 运行时与构建
- 无人值守 ask_user 的企微异步人审（e8e3a1b）；lastwords auto 续跑不再误标
  无人值守（e75c9ba）；code 生成图片内联与回放统一化（c473545）；会话 meta
  形状统一修活跃会话模型 chip（16b2456）；子代理回传信封解析正则化
  （950cb94）；tray_anim 缺帧自愈守卫（6df284f）；CI runtime-tests xdist
  并行 10.4→~3.5min（a092f2e）。

## [0.5.0] - 2026-11-21

66 commits since 0.4.1。主题：**安全加固（环回守卫）、流引擎架构化（staged 唯一路径）、
可维护性重构 7 批次收官、menubar 状态导航、远端/连接器可用性系列修复**。

### 安全
- **环回 Origin 守卫 + CORS 白名单化**（5c812e5）：斩断任意网页驱动本地 API——
  非白名单 Origin 的浏览器请求被拒（P0-1）；未知 /api/* 路径 404 JSON 契约恢复
  （17d7b29），connectors 路由 6 处裸 {error} 补 ok:false 包封（7e70a28）。

### 流引擎（架构化）
- **staged 四阶段成为唯一引擎路径**：`_stream_graph` 复制式迁移为 stages/
  （permission/toolloop/streamio/finalize，批次 5-2），golden 帧序契约与旧路
  逐字节一致；逐 turn 六类资源全走 **AsyncExitStack**（批次 5-3，异常路径
  同清，根治三次泄漏事故的结构病）；legacy 路径与 `GINNO_STREAM_ENGINE`
  开关已删除（68854ff）。
- **流停顿重试修复**（8e7b4bf）：首等 60s 保持、停顿重试去重——名义 2 次
  实际只跑 1 次的缺陷消除。
- 直播 turn 收尾帧丢失卡死：周期 turn_state 探针自愈 + 控制帧事件账本（a1618f7）。

### 重构（7 批次绞杀者收官，19 PR）
- 1500+ 行产品文件清零：ws.py 1575→8 模块（session_ws 1417→13 行，消息泵
  单一所有权）、handle.ts 2217→40 行（15 事件组注册表 + CODEMAP 77 事件
  盘点）、sessions/code/commands/mod-broker/CodePanel/PinStream/server.py
  全部拆解；lifespan 启动任务表化（36+10 项声明表，fail_policy 三态）。
- 五套契约快照留库（golden/事件分发 93 用例/命令表/OpenAPI/ws 命门），
  顺带真修复 7 个 bug：coalesce 死设、Dev 丢图、Pin 三连、steer 同 id 重发
  拼双份（19d7cd0）、`_steer_user_arrived` 早崩窗口、薄壳名字漂移、
  event_contract glob 静默空。
- 启动任务 timeout 闸（b5b9590）：32/36 任务三档加闸（60s/120s/300s），
  白名单 4 任务 + shutdown 全表；守卫「快照∪白名单」双断言。
- 共享层 applyBlock 超集化（c4d2cc2）：Pin/Dev/主窗口三端单实现，Dev 抽屉
  白得主版 9 项能力；fake_model 多 tool_call chunk index 修正（b219fd0）。

### 功能
- **menubar 状态与置顶会话导航**（e1378c8）：running ▶N + 下拉快速切换置顶会话。
- 遗言 mode=auto 真自动恢复（0398ff1）+ 信封实时渲染（ea07c95）+ 卡头行不换行（d282375）。
- 配置健康检查引擎 + /api/doctor + 诊断页 Config Doctor（9df9b03/5309aa8）。
- MCP 工具 tab 移入智能体组（2a34eea）；定时任务执行中彩虹点（e2ce738）；
  彩虹=running 语义四处统一（90cfc15/d78b952/2ddb986/b5c036e）；loading 声呐
  脉冲（bafa4cf）；用户旅程批次：侧栏/产物过滤 + 模型空态引导（a6db707）。

### 修复
- **连接器页请求风暴**（6dd5f2f）：report_meta 广播守卫 + 前端节流双修；入站
  toggle 总开关守卫（3530604）；relay 双客户端互踢风暴（cc1b139）。
- 远端/沙盒系列：远程会话 runtime 安全网（eb83c39）、attach_ref 点击装死
  （c74d80a）、turn 生命周期账本（8104e73）、前端守卫（9cafd14）；AgentTeam
  投递竞态改事件驱动 ack（2427ae6）。
- **dist-info 瘦身连环雷**（132cadc/be1e4e8/028c46a）：httpx2/httpcore2 白名单
  + frozen import 健康探针 e2e——定时任务 PackageNotFoundError 根治；
  runtime bundle 瘦身 161→157.7MB（c7c29a6）。
- 调度孤儿 running 行收编只扫近 4 天（942295f，777h 悬挂实锤）；sidecar 启动
  单实例守卫（10edd0b）；dev-swap 旁路自愈记账（93caaaf）；回放分泡新 turn
  焊进旧气泡（74fd5ee）；composer 拖拽上限 1/3（5405b09）；关联面板纯订阅
  语义（979799e）。

## [0.4.1] - 2026-11-18

20 commits since 0.4.0（4 feat / 10 fix / 3 perf / 2 docs / 1 test）。
主题：性能治理（会话首屏分片挂载）、远端/沙盒可用性修复、会话级技能路径。

### 性能
- **会话切换首屏分片挂载**：压低 React mount 长任务（3c0f317），配套三处实测修正
  —— setTimeout 切片、锚点环会话隔离、监听器闭包常新（a681202）
- LLM 请求行默认不渲染（用户反馈「不需要这个」，8bba704）

### 功能
- **会话级技能路径与按需加载**（3ab579a）+ 修 skill_dirs 误禁静态层斜杠展开（ad420d1）
- 远端 turn 全粒度进度转发 + LLM 请求级可观测事件（d1bd02d），远端会话禁用模型选择器
- A2A 对端节点收进 hub 子配置页签，不再占顶层连接器卡位（76eae64）

### 修复
- **沙盒联网两连修**：只读绑入 resolv.conf/hosts 修 DNS 解析（fefc4df）；
  绑入 CA 根证书修 https 全部 exit 77（c04f5b1）
- **远端会话**：turn 收口本地 running 态——修「远端结束了本地还在运行」（002d587）；
  {name} 占位符闪 slug——session 载荷真源解析 remote_peer_name（a31dd23）；notice 精简（42c0cb1）
- **A2A**：入站权限放行面从 guard 派生——修 headless 工具永久挂起（da9a1c8）
- **engine**：移除 llm 帧翻译分支——CI(ubuntu) runtime-tests 卡死元凶（ebed87c）
- 渠道 admin_users 无法从 UI 配置 + 拒绝文案指路错误（63419a4）
- 过时失败恢复横幅在新一轮对话后自动消失（cd18211）
- 渠道只读会话隐藏「立即压缩」建议卡（49bfed0）

### 文档
- Linux 安装指南：ginno node headless 真机部署沉淀 + 模型提供方实证配置（9b20a7a / c8a5ff6）

## [0.4.0] - 2026-11-17

65 commits since 0.3.3（~20 feat / ~32 fix / 3 test / 3 perf / 2 docs）。
主题：A2A 双向协作与远端会话（本次最大块）、上下文压缩体验重构、
session 收件箱语义、运行时性能治理。

### A2A 连接器 + ginno node（外部 Agent 双向协作）

**能力**
- **A2A 连接器 P0**：双向外部 Agent 协作——能力地址接入 + 独立入站 listener
- **ginno node headless**：trust/caps/exec_root 执行侧强制 + 入站执行层
  + 自环互通 + peer_offline
- **SSE 进度流**：派活不再只有一个 WORKING 干等；Card 广告 streaming
- **input-required 远程批准闭环**：headless 节点不再永久挂起（reference_task_ids resume）
- **ginno tunnel**：SSH 隧道守护，不再手敲手接
- **文本产物回传**：修「能干活却看不到成果」
- **远端会话 R1/R2/R3**：turn 可在 A2A peer 上执行 / 远端 peer 当子
  agent / 新建对话可选远端节点执行方
- 入站权限放行面按 trust 派生

**安全**
- 入站 shell/repl/bg_run 全部走 bwrap 沙箱——闭合三个逃逸口
- 外部派活入站一律拒
- 渠道会话 readonly 在 API 层强制——堵 WS invoke/steer/投递绕过
- providers api_key 支持 `env:VAR` 引用——密钥不必落进可读的 settings

**修复**
- A2A 远端 turn 五项（键名崩溃 / notice 字段 / 续答带 referenceTaskIds /
  影子 contexts / httpx 泄漏与超时不取消）
- 远端会话每轮必崩（ContextMap.get_or_none 误传两参）
- SSE 终态帧去重 + 掩码地址不再显示空 #fp

### 上下文压缩体验（预警口径 + 过程硬化）

- **预警口径统一绑定压缩阈值**：圆环/建议卡此前按窗口固定百分比
  （70%/90%）设计，大窗口模型（1M）上阈值只占窗口 50%——预警永远晚于
  触发（倒挂）；现在 `usage.context` 带 threshold/compact_pct，圆环变色
  + 刻度线 + tooltip 三口径，建议卡 0.85×阈值且 turn 运行中可见
- **压缩期间可输入**：发送经 steer 队列在压缩后注入（此前 readOnly 干等）
- **过程硬化**：摘要 30s 进度心跳（有预估时时间轴 pct）+ 无预估
  ease-out 缓动；microcompact 历史重放痕迹行（后台清理重载可感知）；
  断线重连保住「压缩中」状态（turn.state 探针 + _COMPACTING 注册表）
- ContextRing 淡色底座（同色系 8% 实心 + 22% track，随语义档变色）

### Session 收件箱与侧栏

- **标为未读 + 右键上下文菜单**：forced_unread 服务端语义（打开即清），
  右键菜单与扇形菜单动作单源（useRowActions），紫点/Dock/notice 全链
  联动；修标未读后点开不变已读（乐观态漏清）
- running 会话左边缘条改流动彩虹
- 会话切换渲染提速（highlight 延迟 idle + files 请求去重）

### 可靠性与性能

- **lastwords 恢复决策卡**：重启/热切换弹恢复/忽略卡 + 拉取式兜底修
  广播丢帧；收 interrupted 后台任务 + 人工会话任意 reason 挂起待确认
- **记忆自动审批（无人值守）**：夜间蒸馏草稿自动应用 + 备份/安全闸
- **worker digest 超上限改文件传递**：不截断 + 完整展示 + 跨会话可读
- **内存基线治理**：tuple 缓存字节预算 / 会话 LRU / 线程右 sizing 修复
  （anyio 4.x API 路径错）/ RUN_CACHE 加帽
- **空闲态 CPU 治理**：终态鸭静态化 / 隐藏 pill 条件渲染 / 停表与 bailout
- 线程池 sizing 真正生效；正文被工具行拦腰切断（合帧缓冲漏 flush）；
  工具结果错位与「执行命令中」卡死（tool.end 丢配对 id）
- bg_run 不再返回 raw log path（agent 拿去 read_file 撞 home deny）
- goal 生命周期收尾：complete 自动归档 + 运行中设 goal 自动 steer

### 平台与工程

- **版本号单一真源修复**：_version.py 从未被 bump，7 处自报 0.1.0
  （实际 0.3.3）——/api/health、A2A Agent Card、UA 网关识别全错；
  现统一 import `_version.__version__`，CI 钉一致性
- **web lib 补测两批**：26 文件 933 用例，覆盖率 4.91%→69.29% + 门禁上调
- ui-e2e 闸门修复 + macos-14 退役 → macos-15
- 设置页加字体族 + 三档字号
- web_search 一键修复：诊断面板自动安装 SearXNG 替代脆弱 DDG
- PlanBoard 依赖图视图（Workflow 同构横向 DAG）
- team 回帖不再截断 / 协作广场空回复 / live 气泡尾部状态与统计语义修复
- dev-swap 确认框永不出现修复；studio inbox flaky 修复

## [0.3.3] - 2026-11-15

58 commits since 0.3.2（13 feat / 28 fix / 6 docs / 2 refactor）。主题：
AgentTeam 多智能体团队全量交付、上下文管理与 Session Tool Policy、
通知系统根治性重构、模型选择器二级化。

> 版本号按 patch 走，但实际含四个主题的新能力——记账按主题分节便于回溯。

### AgentTeam（多智能体团队）— 本次最大块，backlog 56 项全部交付

**能力**
- **渠道消息投递团队**：钉钉/企微来消息 → 投递给团队成员 → 成员回帖回到 IM
  原线程（P2-3）
- **schedule 驱动团队** + `worker_bus` 放开 team-member（P2-1/P2-2）：定时任务
  可直接点火一个团队
- **workflow 节点调用团队成员** + 团队成本可见（P2-4/P2-5 runtime 侧）
- **成本面板 / 投递 brief 卡 / pin 浮窗联动**（P2-5/P2-13/P2-24 前端侧）
- **投递回执可视化**（P1-1）+ **投递 ≠ 批准**语义分离（P2-11）
- 成员工作台顶栏补三层记忆 chip（P2-12）
- 成员回帖 / blocked 状态接入统一通知体系（P1-18）
- @ 多人并行投递（P1-9）

**修复（P0 全 7 项 + P1/P2 共 28 项）**
- P0-1 广场发送后 composer 永久锁死；重载误判未送达导致重复投递
- P0-2/P0-3/P0-5 Lead 工具不可达、steer 静默丢弃、坏 roster 数据丢失
- P0-4 unknown/error 语义态是死代码 → 改读真实数据源
- P0-6 模板/一句话建队三处断裂 + 领队覆盖时丢成员
- P0-7 + P1-2/P1-3/P1-4 补 turn 生命周期钩子一次修好
- P1-5/P1-6/P1-8/P1-10 并发闸击穿、回帖丢失、领队指针漂移、wait 死等
- P1-7 seen/徽标漂移——落盘改用主窗口视角
- P1-9 顺带修一个实测发现的 **checkpoint 并发写丢失**
- P1-11/14/15/16/17/19 + P2-14~19/25 前端 13 项缺陷
- P1-12/P1-13 @ 菜单键盘绕过 blocked 禁选、steerHint 死代码
- P1-20 广场 AgentChips 语义错位 → 改为投递给成员
- P2-8/P2-9/P2-10/P2-20/P2-22 徽标口径、并发可配、展示文本、wait 语义
- P2-21 多会话回帖读错 session；P2-23 记忆注入补 turn 级断言；
  P2-26 编制写入边角；P2-28 文档与实现对齐
- 团队 packaged e2e 用例（P1-21）

**决策留痕**：TEAM.md 维持与 KB 隔离、goals 暂缓但阻塞已解除（P2-6/P2-7）

### 上下文管理 / Session Tool Policy

- **Session Tool Policy（runtime P0）**：会话级 MCP / Skill 按需禁用
- **账本式面板 + 工具级开关 + tiktoken 计量**（P0）
- **输入框「上下文管理」面板**（Tool Policy P1）
- 二轮改版：去预设档直接勾选 + 列表显示优化
- `McpToggle` 提升为公共 `ui/Toggle`，设置页与面板共用
- 修复：勾选即自动保存（uncheck 重开回 check 的根因）；重开丢勾选（裸 fetch
  跨源拿不到 policy）；breakdown 不可用时降级为估算行而非永久骨架屏；面板视觉
  错乱与状态语义；开关「点不动/只能点一次」；两次快速点击回弹；iOS 开关 knob
  跑出 track 压住名称；工具级开关紫色胖条与名称错位
- 修复：`_ensure_session` 的 tool_policy 赋值挪进 session dict 构建（CI 红）

### 通知系统重构（根治「乱通知」）

- **P0-1 通知风暴根治**：`token.delta` 经 switch fall-through 进了
  `user.question` 的共享 case 体，而 delta 帧没有 `id` → 去重键退化成
  `${sid}:${Date.now()}` 每帧唯一 → **每个 token 弹一条「等你回答」**。实测
  单会话 1583 条、`shell.log` 里 77% 是通知流量。拆独立 case + 抽
  `maybeNotifyAskUser()` + 内容派生去重键
- **P0-2 投递失败 40%**：`show()` 经 `block_on_current` 要求
  `CFRunLoop::is_waiting()` 为真，而主线程正在派发触发它的同一个事件时该值为
  false（**假阴性**）→ 2271 次 `MainThreadNotRunning` 静默丢弃。改有界重试
  （5 次 × 25ms），**不**搬主线程（紧随的 `wait_for_action` 会冻住 UI）
- **P0-3 隐藏悬浮窗是第二通知源**：`/pin` 常驻 hidden → 「用户没在看」恒成立
  → 正盯着主窗也弹、且与主窗重复。闸门下沉进 `notifyNative` 唯一出口
- **P1 闸门收口**：`notifyKind` 设为必填 + 出口统一施加总开关/分类/勿扰/隐私/
  提示音；删除死开关 `subagent`（无生产者）、`workflow` 接真并配
  `kinds_schema=2` 一次性迁移；新增 `schedule`/`bgTask` 分类；reply 两级节流
  合一 + flush 时复检注意力 + 切进会话即 cancel
- **顺带修一个生产 bug**：`fromWire` 浅拷贝导致 `d.dnd.enabled = …` 写穿
  `DEFAULT_PREFS`——勿扰窗设过一次就永久污染模块级默认值，关不掉且重启不愈
- **P2**：补回权威 spec `docs/notifications-design.md`（V2 那份被实现它的提交
  删除，注释长期指向不存在的文件）；`notice-unification` 的 Rust 通知窗标
  **ARCHIVED**（会造出第三条渲染路径 + 重新引入多窗口重复）；`shell.log` 加
  毫秒时间戳与 `notify_kind`、带锁 append（消除 529 行粘连）
- **`hasFocus` 实测定案**：自打 WKWebView 探针逐步制造 11 种窗口状态，证实
  `visibilityState` **不追踪焦点**（切到别的 App 而窗口仍在屏上时仍报
  `visible` → 该弹不弹），而焦点位于页面内 iframe 时顶层 `hasFocus()` 仍为
  `true`（纳入安全，不会误判 MCP app 卡 / 代码面板 viewer 的使用）→ 判据改为
  合取 `visible && hasFocus()`
- 实测验证：修复后同等负载（4 个后台会话 / 16,938 output tokens / 5分45秒）
  壳侧只收到 **1 条**合法 reply 通知，`show FAILED` 与 `fire-and-forget` 归零

### 模型选择器与思考强度

- **二级化**：一级选模型、二级选思考强度
- 手风琴内联难度——选模型一次点击、难度不跳页
- 选中行加思考强度直达箭头
- 修复：思考档位一次点击即生效（根除并发 PATCH 覆盖竞态）

### 其它

- **压缩进度按历史时长预估 + ETA**（取代盲目缓动）
- 构建：web 目标构建前预检自愈 `src/assets` | `public` 跟踪资产
- CLAUDE.md：补 GraphQL 不可用时的 REST 判绿写法 + `total_count` 第三条件
  （手搓 grep 判绿已翻车三次，最近一次是提前合并了还在 in_progress 的 PR）

### 评估后决定不做（留痕）

- **Code Mode**：原型 + 真实 Ginno 对比（magpie qwen3.8-flash）+ 最小 repl
  接入，实测后设计标注 **ARCHIVED**——真实数据定案不施工
- **工具 schema 按需注入**：实测 9.8k/轮，结论不做通用动态注入

## [0.3.2] - 2026-11-12

Patch 发布（0.3.1 同日追发）。

### 修复
- **SteerBand 长注入折叠**：`[world state update]` / `[turn context]` 等
  上下文注入数千字全量内联渲染成文字墙——超 240 字符折叠为预览 +
  「展开全文」按钮，短注入零变化（中英 i18n）

## [0.2.1] - 2026-11-11

40 commits since 0.2.0。主题：Instincts 本能学习、会话内搜索、通知治理、
遗言确认续跑、热更新取消与自愈、drawio 多页预览。

### Instincts（本能）— 行为规则沉淀
- **P0 最小闭环**：L1 确定性捕获 + YAML 存储 + 模板规则生成 + 注入管道 +
  管理页（左下角 BETA 入口）
- **P1-lite**：retry_recovered 捕获 + 置信度衰减治理
- **L2 纠偏检测**：启发式预筛 + observer 小模型判定（detached 任务化）
- 修复：i18n 目录未注册致页面显示原始 key；收尾钩子线程化修 CI 落盘竞态

### 会话内搜索与提及
- **Cmd+F find bar**：数据层索引 + Highlight API 高亮，跨消息定位
- mention P2：拼音首字母 + fuzzy 匹配排序；chip 图标化（气泡+输入框）
- mention 投递 e2e 轮询补 messages=None 中间态防护

### 通知治理（OS 通知不再刷屏/误报）
- 跨会话 reply 节流：KindRateGate 60s 冷却 + 合并计数（+N）
- worker 假完成修正：linked.done 附 worker_status，working/waiting 不再
  显示「已完成」
- ask_user 挂起通知去重集落 sessionStorage——重载不再重复弹
- workflow/subagent 两类 OS 通知默认 OFF（应用内已有 notice/digest）
- **桌面壳 CPU 修复**：通知等待线程无上限轮询 getDeliveredNotifications
  致 ginno-desktop 58%/usernoted 84%——限 4 路 + fire-and-forget

### 遗言模式（重启恢复）产品化
- auto 模式人工会话改「待确认续跑」：注入带 + runtime.lastwords_pending
  广播 + 收件箱点击直达 + POST /api/lastwords/resume（TTL 1h，exactly-once）
- subagent 会话保持无感直跑；低工作量丢弃日志 debug→info

### 热更新（dev-swap）
- **取消功能补全**：pidfile + TERM 优雅取消 trap + 切换点安全门 +
  命令路径可达（企微/桌面同口径）
- public 资产完整性自检+自愈（fileicons 丢失自动恢复）
- 进度计时修复：elapsed 锚 stageStartedAt，不再每 2-5s 归零
- web 内容戳纳入 public/；补拷防线升级文件数比对

### 文件预览与产物
- **drawio 多页预览**：页签切换（分段药丸控件、横向滚动+N/M 计数、
  ←/→ 键盘翻页、主题自适应配色）
- 文件预览 Esc 关闭；Esc 统一 hook 补齐 7 个浮层（向导类带防误触 guard）
- 产物面板「在 Finder 中显示」（open -R / explorer /select,）
- 附件图标全类型化：vscode-icons 彩色图标替换 emoji 三态

### 安全与权限
- **保护区 own_ws 修复**：挂 primary 挂载后会话自己的 uploads/memory
  目录不再被误拒（_DenyPolicy 独立豁免参）
- G3 渠道命令权限闸：admin 级命令按 userid 判定 fail-closed
- bash 工具环境变量注入：settings.json "env" 键 + 设置页可视化编辑
  （PATH 追加语义，代理场景开箱即用）

### 其他
- 桌面壳开机自启动（SMAppService 注册态为唯一真源）
- 内置 AgentTeam 团队模板（含内阁模式）
- 断线补发窗口 6s→60s（冷启动/休眠恢复）
- 连接器安装向导 i18n 补齐（wecom/vibe/dingtalk 双语）
- 品牌行鸭子 logo 恢复 + 侧栏加宽 w-72
- MCP app 初始数据推送 content 形态规整（trending 空表修复）

## [0.2.0] - 2026-11-09

63 commits since 0.1.3。主题：MCP Apps 端到端打通、通知统一、遗言模式、
企微媒体、切换会话性能治理、rtk 深度集成。

### MCP Apps（聊天内可交互应用卡）
- **P0 全链路**：`_meta.ui.resourceUri` 透传 + `ui://` 资源读取 + 沙箱 iframe 卡
  （McpAppCard/postMessage 桥/tools-with-ui 接线）；wire 协议对齐官方 ext-apps
  （`ui/initialize` 应答含必填 `hostContext`；推送 `ui/notifications/tool-result`）
- 修复：MCP 工具参数类型端到端保真（number/integer/boolean 不再拍平成 string）；
  probe 试连 cancel scope 跨 task 崩溃；向导错误可复制；tools-with-ui 空清单
  15s 新鲜期 + lookup miss 自愈刷新（app 卡不再延迟/缺失）

### 通知统一（右下角唯一出口）
- notice 总线：右下角容器 + 未读/已读通道（mode/silent/countInBadge 防双算）+
  收件箱面板（RightDock 新 tab）+ TopBar 铃铛 badge；ModToastHost 等私有
  toast 全部退役合流；session 未读投影进收件箱

### 遗言模式（重启恢复）
- 被 dev-swap/重启杀掉的 turn 自动恢复：WAL 持续写 + SIGTERM 兜底 + 启动扫描
  （exactly-once/TTL：signal 1h·running 15min/恢复价值门槛）；人工会话
  notify 注入（前端折叠卡 + 通知中心条目 + 设置三选一），subagent 自动续跑
  （via:lastwords）；30 用例质量矩阵

### 企微媒体
- 被动回复 send_image/send_file（协议矩阵查证：image≤10MB 仅 png/jpg/gif、
  file≤20MB、media_id 3 天）；产物上行三段式（大小预检/降级回执/矩阵测试）；
  **正文媒体引用即发**——markdown/attach_ref 中发现的图片文件触发发送，
  push_only 场景降级可达提示

### 切换会话性能治理（988ms → 0.5ms）
- checkpointer 热路径**尾窗读**（尾部窗口 fold，缺锚翻倍回退全量）+
  物化缓存（stat 失效）——get_tuple/put/get_pending_interrupt 三热路径
  从 O(日志) 降为 O(窗口)；前端**转录窗口化**（首屏 ≤80 条，⌘K 锚点自动
  扩窗）；**存量切分器**（`ginno checkpoints segment`：主文件自包含 +
  只读归档段 + 首切备份 + fold 等价自检回滚）

### rtk 深度集成
- bash 超预算中间段流式落盘 + read_file 分页恢复；rtk 复合段感知重写 +
  git -C 形态 + 1.1.0 白名单；同目录探测（嵌入式/评测分发 ginno 与 rtk
  同卷不进 PATH）

### 修复
- ContextRing 混用守卫 + 压缩阈值与圆环同口径（会话级模型解析统一链；
  sideband record 不入分子，13%↔60% 抖动根治）
- 断线窗口发送不再秒标未送达（先等重连 6s 再补发，红叹号兜底）
- 定时任务实例 artifact 预览点不开（SheetViewer 移出 hidden 工作区行）
- 429 限流报错清洗（去重置时间重复/英文括注，附结构化 reset_at）
- scheduler UTC 午夜时间炸弹（reconcile 扫窗动态展开，CI 三用例红根因）
- dev-swap 三连：quiesce 不计后台任务（自锁）、进度锚点+时间插值、
  mktemp 模板 X 末尾
- ask_user 多问题卡选项后自由输入解锁 + /compact 假「未送达」
- 任务事件历史重放折叠（与 live 折卡对齐）；blocked/deny 改 ToolMessage
  配对响应（拦截信息独立渲染）；后台任务 hover 显示完整脚本

### 特性与工程
- 特权会话：运行时数据目录只读挂载（Ginno 承接 Ginno）+ workspace-in-
  mount-roots 打穿 home-deny 历史洞封堵（哨兵断言）
- worker_bus assign_worker 异步化 + 派完自动订阅结论
- BYOM（自带机器）设计文档；CLAUDE.md 增补特性分支 PR 自动化章节

## [0.1.3] - 2026-11-06

- **dev-swap 热更新全链路可视化**：六阶段进度（侧栏品牌行徽标 + hover 六阶段卡 + session 内倒计时/P90 慢告警）、切换确认门（右下角对话框，暂不后 ⏳ 待切换可补完成）、构建取消（左上按钮二击）、`POST /api/devswap/start|cancel`、WS 重连快照兜底
- **issue 清仓（#4-#12/#13-#22，社区审计 by vector4wang）**：
  - 修复：turn 变量遮蔽 UnboundLocalError、prompt hook 改写未入最终消息、workflow resume/continue 预算跨段累计、Code Panel 手动刷新确认、mod-runner 数组 props 丢弃、prefill 事件 sessionId、Extract 预算计数
  - 加固：broker 帧身份以连接为权威 + middleware 改写后最终参数复检；checkpoint delta 同 ID 改写丢失（降级 full）、channel 绕锁（共享 _turn_lock）、多实例 flock+fsync；Pin history 时序合并；manifest 补 nativeMessaging
  - 设计：外部 Agent 只读边界（docs/external-agent-readonly-design.md）；broker store 路径单一来源（Python 计算，Store 单锁快照，PR #23）
- **产品功能**：session 手动标签/图标（8 icon 枚举 + ≤3 label + # 前缀过滤）、侧栏 ask_user 等待图标、修正型注入合并、@result 全库候选、热更新侧栏按钮、AgentTeam Beta 标、usage 压缩次数列
- **修复**：rtk GUI PATH 兜底、diff 行号重复/版本串可读化、toolLabels 旧种子迁移误伤、压缩观测日志、zsh EQUALS 诊断、worker_bus digest 生命周期可观测、bubble_turn_mismatch 洪水
- **工程**：pre-commit 门禁（fmt/ruff/lint 按类型分发）、CI mod-runner job / cargo test --lib / ruff correctness 门禁、architecture.md 修正

## [0.1.2] - 2026-11-05

### Added

- **Turn 级耗时 + token 显示**（对话每个 turn 右下角）：运行中每秒跳动
  （token 随每次 LLM 调用累加实时更新），turn 结束由 message.end 的权威值
  定格，reload 后从 session 的 turns.jsonl 投影恢复（按 bubble 内最后一条
  AIMessage id 精确对齐；老会话静默降级不显示）。
- **工具输出分色**：bash 类输出的 `[exit N]` 行 0=绿/非 0（含 timeout）=红，
  stdout 默认色、stderr 琥珀色文字（不分色块）；标题行 ✓/✗ 跟随退出状态。
- **Runtime 热切换（开发自闭环）**：`make dev-swap`（或会话内 `/dev-swap`）一条命令
  完成「单测 → PyInstaller 重建 → blue-green 预检 → symlink 原子切换 → 壳热重启
  → 构建指纹验证 → 失败自动回滚」——改 runtime 代码不再需要退出重开应用
  （`docs/runtime-hot-swap-design.md`，P0+P1）。TopBar 琥珀 `dev·{指纹}` 黄条标识
  开发 bundle；`make dev-swap-clean` 一键回出厂。
- `/api/health` 现返回 `build`（git 指纹 + channel + repo），壳据此验证热切换。
- 壳新增 sidecar 崩溃自动拉起（watcher：曾在线后掉线且无 restart 在飞 → respawn）。

### Fixed

- goal continuation 两个 flaky：`status` 与 `turns_used` 记账存在写序窗口，
  慢机（CI）上断言读到中间态——等待条件改为两者齐备。

## [0.1.1] - 2026-11-03

### Added

- Full-stack CI: web (lint + typecheck + vitest + build), Rust (fmt + check),
  runtime (pytest with coverage → Codecov) — and green on all three.
- Release automation: `v*` tag → dmg built on a GitHub macOS runner (ad-hoc
  signed), attached to the GitHub Release.
- Frontend test suite bootstrapped (vitest): token formatting, session
  visibility, classname merging, chat waiting-state.
- Community files: CONTRIBUTING, SECURITY policy, PR template, ROADMAP;
  user-facing FAQ / troubleshooting / upgrade / comparison docs.

### Fixed

- Permission denial no longer forks a concurrent agent lane (LangGraph static
  edge + `Command.goto` double-execution; endless-spinner symptom).
- Usage stats expose provider display names instead of raw hash ids.
- Test-suite collection broken since 8d6cb13 (conftest name shadowing) —
  main CI is green again for the first time since then.
- `fmtTokens` doc/impl mismatch (1.25M rendered as 1.3M).

### Changed

- `cargo fmt` baseline for desktop shell + mod-broker (no behavior change).

## [Unreleased]

[0.1.1]: https://github.com/robscc/ginno/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/robscc/ginno/releases/tag/v0.1.0

## [0.1.0] - 2026-10-08

First public release 🎉 (~2.5 months, 220+ commits, daily dogfooding).

### Added

- **Multi-agent chat** — switch agents mid-conversation, shared history,
  per-agent memory.
- **Tools · permissions · skills · MCP · hooks** — Claude Code's shape, built in.
- **Visual Workflow Studio** — versioned DSL compiled to a LangGraph state
  graph, with a live run observer.
- **Local knowledge base** — index your Obsidian vault; answers with citations.
- **Long-horizon goals + TODO sync**; scheduled tasks (30s tick scheduler).
- **Embedded browser + web search** — retrieval with source attribution.
- **Local-first storage** — no DB / no account / no cloud; all state is
  JSON / JSONL / Markdown under `~/.ginno/`.
- **Channels**: DingTalk connector (Stream mode), WeCom.
- Platforms: macOS (Apple Silicon).

[Unreleased]: https://github.com/robscc/ginno/compare/v0.8.0...HEAD
[0.8.0]: https://github.com/robscc/ginno/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/robscc/ginno/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/robscc/ginno/compare/v0.5.6...v0.6.0
[0.5.6]: https://github.com/robscc/ginno/compare/v0.5.5...v0.5.6
[0.5.5]: https://github.com/robscc/ginno/compare/v0.5.3...v0.5.5
[0.5.3]: https://github.com/robscc/ginno/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/robscc/ginno/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/robscc/ginno/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/robscc/ginno/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/robscc/ginno/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/robscc/ginno/compare/v0.3.3...v0.4.0
[0.1.0]: https://github.com/robscc/ginno/releases/tag/v0.1.0
