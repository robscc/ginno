/* 团队空间 v1.3 接线契约（P08–P09）：话题条 / 模式选择 / 停止遮罩接到 TeamShell，
 * 历史回帖卡渲染停止标记，i18n 两种语言键齐。
 *
 * node 环境源码断言风格（照 MemberPanel.test.tsx / ConfirmModal.test.tsx 的仓库纪律
 * ——无 DOM 不渲染组件；真实浏览器行为由 packaged UI e2e
 * test_packaged_ui_team_topics.py 覆盖，两层分工见 vitest.config）。
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
const SHELL = read("./TeamShell.tsx");
const TOPICS = read("./TeamTopics.tsx");
const MODE = read("./TeamModeSelect.tsx");
const REPLY = read("../chat/TeamReplyCard.tsx");
const COMPOSER = read("../chat/stream/Composer.tsx");
const CHAT_STREAM = read("../chat/ChatStream.tsx");
const ZH = JSON.parse(read("../../../messages/zh-CN/chat.json")).chat.team;
const EN = JSON.parse(read("../../../messages/en/chat.json")).chat.team;

describe("TeamShell 话题接线", () => {
  it("对话列渲染激活话题的公共流会话，而不是固定团队主会话", () => {
    expect(SHELL).toContain("plazaSessionId(team, activeTopicId)");
    expect(SHELL).toMatch(/<ChatStream\s+session=\{plazaSession\}/);
    expect(SHELL).not.toContain("<ChatStream session={mainSession} />");
  });

  it("主视图挂话题条与模式选择；停止 / 暂停时提示条 + 续开，且 Composer 硬禁用", () => {
    expect(SHELL).toContain("<TopicBar");
    expect(SHELL).toContain("<TeamModeSelect");
    expect(SHELL).toContain('view.kind === "main" && (');
    expect(SHELL).toContain('data-testid="topic-locked"');
    expect(SHELL).toContain('data-testid="topic-resume-inline"');
    expect(SHELL).toContain('topicAcceptsInput(activeTopic)');
    // P09：锁必须真的传到 Composer（不是只盖一层遮罩）；提示条不再 absolute 盖住发送区。
    expect(SHELL).toMatch(/inputLockedReason=\{\s*topicLocked/);
    const locked = SHELL.slice(SHELL.indexOf('data-testid="topic-locked"'), SHELL.indexOf("inputLockedReason="));
    expect(locked).not.toContain("absolute inset-x-0 bottom-0");
  });

  it("Composer 硬锁：readOnly + Enter 直接返回 + 发送 / 附件 / 语音禁用 + 程序 send 不发", () => {
    expect(CHAT_STREAM).toContain("inputLockedReason?: string");
    expect(CHAT_STREAM).toContain("inputLockedReason={inputLockedReason}");
    expect(COMPOSER).toContain("const hardLocked = !!inputLockedReason;");
    expect(COMPOSER).toContain("if (hardLocked) return;\n    if (voice.blocked()) return;");
    expect(COMPOSER).toContain("if (hardLocked) return; // 硬锁：Enter 零请求");
    expect(COMPOSER).toContain("readOnly={hardLocked}");
    expect(COMPOSER).toContain("composer-input-locked");
    expect(COMPOSER).toContain('data-testid={hardLocked ? "composer-send-locked"');
    expect(COMPOSER).toContain("disabled={remoteSession || hardLocked}");
    expect(COMPOSER).toContain("disabled={voiceBusy || hardLocked}");
    expect(COMPOSER).toContain("!hardLocked && !lockedMirror && !isHome && running");
  });

  it("显式重试只给 failed 行：新动作 + request_id，回面板刷新", () => {
    expect(SHELL).toContain("api.retryTeamDelivery(team.id, deliveryId, crypto.randomUUID())");
    expect(SHELL).toContain("onRetry={retryDelivery}");
    expect(TOPICS).toContain('kind === "failed" && !d.retried_by && onRetry');
    expect(TOPICS).toContain('data-testid="topic-retry"');
    for (const k of ["retry", "retryOf"]) {
      expect(ZH.topic[k as keyof typeof ZH.topic]).toBeTruthy();
      expect(EN.topic[k as keyof typeof EN.topic]).toBeTruthy();
    }
  });

  it("停止走 stopTeamTopic、续开走 resumeTeamTopic，均回拉团队数据", () => {
    expect(SHELL).toContain("api.stopTeamTopic(team.id, activeTopic.topic_id)");
    expect(SHELL).toContain("api.resumeTeamTopic(team.id, activeTopic.topic_id)");
    expect(SHELL).toContain("api.createTeamTopic(team.id, title)");
  });
});

describe("话题条 / 回执面板 / 模式选择的可访问性与纪律", () => {
  it("话题条是 tablist + aria-selected；停止 / 续开 / 回执都有 data-testid", () => {
    expect(TOPICS).toContain('role="tablist"');
    expect(TOPICS).toContain('role="tab"');
    expect(TOPICS).toContain("aria-selected={active}");
    expect(TOPICS).toContain('data-testid="topic-stop"');
    expect(TOPICS).toContain('data-testid="topic-resume"');
    expect(TOPICS).toContain('data-testid="topic-receipts-toggle"');
  });

  it("回执面板逐人展示三态且没有重发按钮（stalled 零自动重发）", () => {
    expect(TOPICS).toContain("receiptKind(");
    for (const k of ["delivered", "blocked", "unconfirmed", "queued", "stopped", "failed", "pending"]) {
      expect(ZH.topic.state[k as keyof typeof ZH.topic.state]).toBeTruthy();
      expect(EN.topic.state[k as keyof typeof EN.topic.state]).toBeTruthy();
    }
    expect(TOPICS).toContain("team.topic.unconfirmedHint");
    expect(TOPICS).toContain("team.topic.blockedHint");
    // 唯一的投递动作是 failed 行的显式重试（经 TeamShell 的 onRetry），面板本身不碰 api。
    expect(TOPICS).not.toMatch(/deliverToMember|onResend|api\./);
  });

  it("模式选择是原生 select（键盘可达），主持模式列出成员实例并提示缺席", () => {
    expect(MODE).toContain("<select");
    expect(MODE).toContain("moderatorMissing(team)");
    expect(MODE).toContain("team.mode.moderatorMissing");
    expect(MODE).toContain("r.label ?? r.display_name");
    for (const k of ["legacy", "mention", "moderator", "free"]) {
      expect(ZH.mode[k]).toBeTruthy();
      expect(EN.mode[k]).toBeTruthy();
      expect(ZH.mode.hint[k as keyof typeof ZH.mode.hint]).toBeTruthy();
    }
  });

  it("回帖卡：署名优先「昵称 ·短ID」，迟到回帖带停止标记", () => {
    expect(REPLY).toContain("meta.instance_label || meta.display_name");
    expect(REPLY).toContain("meta.stopped &&");
    expect(REPLY).toContain("team.stoppedReplyBadge");
  });
});

describe("TeamShell 话题目录授权接线（P08-03）", () => {
  it("话题条有「目录授权」开关，默认话题禁用并说明沿用团队共享目录", () => {
    expect(TOPICS).toContain('data-testid="topic-mounts-toggle"');
    expect(TOPICS).toContain("disabled={!topicMountsEditable(topic)}");
    expect(TOPICS).toContain('tc("team.topic.mountsDefaultHint")');
  });
  it("面板是 目录 × 成员 矩阵；开关 role=switch、aria-checked、带目录与成员名的 aria-label", () => {
    expect(TOPICS).toContain("export function TopicMounts(");
    expect(TOPICS).toContain('role="switch"');
    expect(TOPICS).toContain("aria-checked={on}");
    expect(TOPICS).toContain("aria-label={label}");
    expect(TOPICS).toContain('data-testid="topic-mount-switch"');
    expect(TOPICS).toContain('data-testid="topic-mounts"');
    // 窄屏：表格在面板内横向滚动，不撑破文档。
    expect(TOPICS).toContain("overflow-x-auto");
  });
  it("切换 = toggleTopicMount 后全量 PATCH mounts 并回拉；不做本地乐观缓存", () => {
    expect(TOPICS).toContain("onPatchMounts(toggleTopicMount(topic.mounts, folder, instanceId))");
    expect(SHELL).toContain("api.patchTeamTopic(team.id, activeTopic.topic_id, { mounts })");
    expect(SHELL).toContain("<TopicMounts");
    expect(SHELL).toContain("onPatchMounts={patchTopicMounts}");
    expect(SHELL).toContain("onToggleMounts={() => setMountsOpen((v) => !v)}");
    // 切话题 / 切团队收起面板（目录授权是按话题的，不能串话题显示）。
    expect(SHELL.match(/setMountsOpen\(false\)/g)?.length).toBeGreaterThanOrEqual(2);
  });
  it("中英文案键齐全（含授予 / 撤销的 aria-label 模板）", () => {
    for (const k of ["mountsTitle", "mountsHint", "mountsDefaultHint", "mountsNoFolders", "mountsFolderCol",
                     "mountsGrant", "mountsRevoke", "mountsOn", "mountsOff"]) {
      expect(ZH.topic[k as keyof typeof ZH.topic]).toBeTruthy();
      expect(EN.topic[k as keyof typeof EN.topic]).toBeTruthy();
    }
    expect(ZH.topic.mountsGrant).toContain("{folder}");
    expect(ZH.topic.mountsGrant).toContain("{member}");
    expect(EN.topic.mountsRevoke).toContain("{folder}");
  });
});
