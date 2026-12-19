/**
 * 智能体记忆 P1 面板组件层文案（zh/en）。本地字典，不占用共享 next-intl catalog。
 * 状态/原因/类别等枚举文案在 lib/memoryP1Panel.ts；这里只有标题、按钮、提示。
 */
export const P1_STR = {
  zh: {
    panelTitle: "记忆状态与提炼", panelLoading: "加载中…", statusFailed: "记忆状态读取失败", statusMissing: "服务端没有返回记忆状态", unavailable: "当前运行的 runtime 不支持记忆 P1（缺少 /memory/status 路由）；更新 sidecar 后重试。",
    statusTitle: "记忆状态", captureMode: "实际采集模式", captureBlocker: "不生效的原因", globalSwitchHint: "去「记忆」页顶部打开全局采集开关",
    policyLine: "记忆边界设置", poolLine: "样本池自动提炼", hindsightLine: "Hindsight 项目库",
    hindsightNote: "原生私有记忆不会自动写入 Hindsight；需在聊天里明确选择去向。",
    countsTitle: "条目计数", effective: "生效中", pending: "待审提案", conflict: "冲突", archived: "已归档", pool: "样本池",
    allEffective: "全部生效的条目都会进入提示词", reasonsTitle: "未进入提示词的原因",
    lastDistill: "上次提炼", neverDistilled: "尚未提炼", trigger: "触发方式",
    idleTitle: "空闲自动提炼", idleLine: "空闲 {minutes} 分钟后自动提炼（只产生待审提案）", idleDueNow: "已到空闲时间，等待调度器运行", idleIn: "约 {minutes} 分钟后到点",
    idleLastActivity: "上次活动", idleNoActivity: "尚无活动",
    proposalsTitle: "待审提案", proposalsEmpty: "没有待审的提案", proposalsLoading: "加载提案…", proposalsFailed: "提案读取失败", retry: "重试",
    pkind: "类别", pfrom: "来源", conf: "置信度", editText: "通过后写入的正文（可改写）", mergeInto: "合并到条目",
    accept: "接受为新条目", reject: "拒绝", merge: "合并到现有条目", supersede: "取代旧条目并新建",
    force: "记忆已被修改：我已核对，仍按此处理（强制）", staleHint: "提案基于旧版本 {base}，当前版本 {current}",
    mustChooseTarget: "请选择要合并/取代的目标条目", textRequired: "正文不能为空",
    relatedTitle: "涉及的现有条目", noSources: "无来源消息", showSources: "查看来源", hideSources: "收起来源",
    sourceUser: "用户消息", sourceAssistant: "助手消息", jump: "打开原消息",
    changesTitle: "变更记录", changesEmpty: "尚无变更", changesFailed: "变更记录读取失败", loadMore: "加载更多",
    historyTitle: "从本人历史提炼", historyHint: "只列出属于本智能体的个人会话；团队会话与他人会话不会出现。手动提炼不受回合数下限限制（1 个有效回合也可提炼）。",
    historyLoading: "加载历史会话…", historyFailed: "历史会话读取失败", historyEmpty: "没有可提炼的历史会话",
    selectVisible: "全选可见", distilling: "提炼中…", distill: "提炼所选会话", selected: "已选 {n} 个", turns: "{n} 回合", archivedTag: "已归档",
    blockedRow: "不可选", selectCap: "一次最多选 {n} 个会话",
    configTitle: "自动提炼策略", configLoading: "加载配置…", configFailed: "配置读取失败",
    idleEnabled: "空闲时自动提炼", idleMinutes: "空闲多少分钟后（5..1440）", archiveDays: "条目超过多少天未更新自动归档（0 = 不自动归档）",
    autoKinds: "自动提炼提取的类别", saveConfig: "保存策略",
    archiveDistill: "会话归档后自动提炼（只产生待审提案）",
    archiveDistillHint: "只处理开启之后新归档的会话，不倒扫历史；只提炼到最近一条允许采集的消息为止。",
    loadMoreHistory: "加载更多会话", configSaved: "策略已保存", configConflict: "策略已被其他窗口修改，已刷新为最新版本，未覆盖",
    invalidMinutes: "请输入 5..1440 之间的整数", invalidDays: "请输入 0 或正整数",
    entryState: "状态", entryKind: "类别", entryArchive: "归档", entryRestore: "恢复为生效", sourceCount: "{n} 条来源",
    sourcesFailed: "来源读取失败", loadingSources: "加载来源…",
  },
  en: {
    panelTitle: "Memory status & distillation", panelLoading: "Loading…", statusFailed: "Failed to load memory status", statusMissing: "The server returned no memory status", unavailable: "This runtime does not support memory P1 (no /memory/status route); update the sidecar and retry.",
    statusTitle: "Memory status", captureMode: "Effective capture mode", captureBlocker: "Why it is not effective", globalSwitchHint: "Turn on the global capture switch at the top of the Memory page",
    policyLine: "Memory boundaries", poolLine: "Pool auto-distill", hindsightLine: "Hindsight bank",
    hindsightNote: "Native private memory is never auto-written to Hindsight; choose the target explicitly in chat.",
    countsTitle: "Entry counts", effective: "Effective", pending: "Pending proposals", conflict: "Conflict", archived: "Archived", pool: "Sample pool",
    allEffective: "Every effective entry is injected into the prompt", reasonsTitle: "Reasons for not being injected",
    lastDistill: "Last distill", neverDistilled: "Not distilled yet", trigger: "Trigger",
    idleTitle: "Idle auto-distill", idleLine: "Auto-distill {minutes} minutes after going idle (proposals only)", idleDueNow: "Idle time reached; waiting for the scheduler", idleIn: "Due in about {minutes} min",
    idleLastActivity: "Last activity", idleNoActivity: "No activity yet",
    proposalsTitle: "Proposals to review", proposalsEmpty: "No pending proposals", proposalsLoading: "Loading proposals…", proposalsFailed: "Failed to load proposals", retry: "Retry",
    pkind: "Kind", pfrom: "From", conf: "Confidence", editText: "Text to write if accepted (editable)", mergeInto: "Merge into entry",
    accept: "Accept as new entry", reject: "Reject", merge: "Merge into existing entry", supersede: "Supersede old entry and create",
    force: "Memory changed meanwhile: I re-checked, apply anyway (force)", staleHint: "Proposal is based on revision {base}; current is {current}",
    mustChooseTarget: "Choose the target entry to merge into / supersede", textRequired: "Text is required",
    relatedTitle: "Related existing entries", noSources: "No source message", showSources: "Show sources", hideSources: "Hide sources",
    sourceUser: "User message", sourceAssistant: "Assistant message", jump: "Open original message",
    changesTitle: "Change log", changesEmpty: "No changes yet", changesFailed: "Failed to load changes", loadMore: "Load more",
    historyTitle: "Distill from my own history", historyHint: "Only this agent's own personal sessions are listed; team and others' sessions never appear. Manual distill has no minimum turn count (a single valid turn works).",
    historyLoading: "Loading sessions…", historyFailed: "Failed to load sessions", historyEmpty: "No sessions to distill",
    selectVisible: "Select visible", distilling: "Distilling…", distill: "Distill selected sessions", selected: "{n} selected", turns: "{n} turns", archivedTag: "Archived",
    blockedRow: "Not selectable", selectCap: "At most {n} sessions per run",
    configTitle: "Auto-distill policy", configLoading: "Loading config…", configFailed: "Failed to load config",
    idleEnabled: "Auto-distill when idle", idleMinutes: "Idle minutes (5..1440)", archiveDays: "Archive entries untouched for N days (0 = never)",
    autoKinds: "Kinds extracted by auto-distill", saveConfig: "Save policy",
    archiveDistill: "Auto-distill a session when it is archived (proposals only)",
    archiveDistillHint: "Only sessions archived after this is turned on are processed (no backfill); only turns up to the last collectable message are distilled.",
    loadMoreHistory: "Load more sessions", configSaved: "Policy saved", configConflict: "Policy changed in another window; refreshed to the latest, nothing overwritten",
    invalidMinutes: "Enter an integer between 5 and 1440", invalidDays: "Enter 0 or a positive integer",
    entryState: "State", entryKind: "Kind", entryArchive: "Archive", entryRestore: "Restore", sourceCount: "{n} sources",
    sourcesFailed: "Failed to load sources", loadingSources: "Loading sources…",
  },
} as const;

export type P1Text = Record<keyof (typeof P1_STR)["zh"], string>;
export const p1t = (lang: "zh" | "en"): P1Text => (lang === "en" ? P1_STR.en : P1_STR.zh);

/** 简单占位替换：t("selected", {n: 3}) */
export function fmt(template: string, vars: Record<string, string | number>): string {
  return template.replace(/\{(\w+)\}/g, (_, k: string) => String(vars[k] ?? ""));
}
