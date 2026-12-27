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
    // 侧问入口常驻：硬锁 / 只读镜像同样走禁用态（不再靠条件渲染隐藏）。
    expect(COMPOSER).toContain("lockedMirror || !!agentReadonly || hardLocked");
    expect(COMPOSER).toContain("disabled={!btwAvailable}");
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

describe("窄屏团队列表抽屉与话题控制组换行（agent13 QA space 显示补缺）", () => {
  it("团队左栏 <sm 为覆盖式抽屉（默认收起、抽屉态绝对定位盖在对话列上），≥sm 仍是常驻栏", () => {
    const aside = SHELL.slice(SHELL.indexOf('data-testid="team-teams-aside"'));
    const cls = aside.slice(aside.indexOf("className={`") + 12, aside.indexOf("`}", aside.indexOf("className={`")));
    // 默认（抽屉关）：hidden；打开：absolute + z-40；≥sm：static + w-44 + flex。
    expect(cls).toContain(': "hidden"');
    expect(cls).toContain("absolute inset-y-0 left-0 z-40 flex");
    expect(cls).toContain("sm:static");
    expect(cls).toContain("sm:w-44");
    expect(cls).toContain("sm:flex");
    // 左栏不再以固定宽度常驻挤占窄屏对话列。
    expect(SHELL).not.toContain('flex w-44 shrink-0 flex-col border-r border-line bg-panel xl:w-52');
  });
  it("开关只在 <sm 显示，带 aria-expanded / aria-controls；遮罩与 Esc 收起并把焦点还给开关", () => {
    expect(SHELL).toContain('data-testid="team-teams-toggle"');
    expect(SHELL).toContain('aria-expanded={teamsDrawerOpen}');
    expect(SHELL).toContain('aria-controls="ginno-team-list"');
    expect(SHELL).toContain('<aside\n        id="ginno-team-list"');
    expect(SHELL).toContain('data-testid="team-teams-backdrop"');
    expect(SHELL).toContain("useEscClose(() => closeTeamsDrawer(true), teamsDrawerOpen)");
    expect(SHELL).toContain("if (restoreFocus) teamsDrawerToggleRef.current?.focus();");
    // 选中团队行即收起抽屉（鼠标与键盘两条路径）。
    expect(SHELL.match(/setTeamsDrawerOpen\(false\); \/\/ 窄屏抽屉/g)?.length).toBe(1);
    expect(SHELL.match(/setTeamsDrawerOpen\(false\);/g)?.length).toBeGreaterThanOrEqual(3);
  });
  it("顶栏在窄屏可换行；话题条控制组（回执 / 授权 / 停止 / 续开）自身换行而不是被挤出", () => {
    // 顶栏任何宽度都可整条换行，但条目自身不折行（按钮文字折成多行会撑破 48px 栏高）。
    expect(SHELL).toContain("flex min-h-12 shrink-0 flex-wrap items-center");
    expect(SHELL).not.toContain("sm:flex-nowrap");
    expect(SHELL).not.toMatch(/className="flex h-12 shrink-0 items-center/);
    expect(SHELL).toContain("whitespace-nowrap rounded border border-line px-1.5 py-0.5 text-\[10px\]");
    expect(SHELL).toContain("max-w-\[85vw\]");
    expect(SHELL).toContain('className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1" data-testid="team-header-main"');
    expect(TOPICS).toContain('data-testid="topic-controls"');
    expect(TOPICS).toMatch(
      /className="flex min-w-0 flex-wrap items-center gap-1\.5 sm:ml-auto" data-testid="topic-controls"/);
    // 停止 / 续开 / 授权 / 回执四个入口都在控制组内（而不是控制组之后游离）。
    const end = TOPICS.indexOf("</div>", TOPICS.indexOf('data-testid="topic-stop"'));
    for (const tid of ["topic-receipts-toggle", "topic-mounts-toggle", "topic-resume", "topic-stop"]) {
      expect(TOPICS.indexOf(`data-testid="${tid}"`)).toBeGreaterThan(TOPICS.indexOf('data-testid="topic-controls"'));
      expect(TOPICS.indexOf(`data-testid="${tid}"`)).toBeLessThan(end);
    }
  });
  it("目录授权开关保存期间不丢焦点：用 aria-disabled 而不是 disabled（busy 时 toggle 直接返回）", () => {
    const sw = TOPICS.slice(TOPICS.indexOf("role=\"switch\""), TOPICS.indexOf("data-testid=\"topic-mount-switch\""));
    expect(sw).toContain("aria-disabled={busy}");
    expect(sw).not.toMatch(/[ "]-?disabled=\{busy\}/); expect(sw).not.toMatch(/\sdisabled=\{busy\}/);
    expect(TOPICS).toContain("if (busy) return;");
  });
  it("抽屉中英文案键齐全", () => {
    for (const k of ["openTeamsDrawer", "closeTeamsDrawer"]) {
      expect(ZH[k]).toBeTruthy();
      expect(EN[k]).toBeTruthy();
    }
  });
});
