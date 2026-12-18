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
const ZH = JSON.parse(read("../../../messages/zh-CN/chat.json")).chat.team;
const EN = JSON.parse(read("../../../messages/en/chat.json")).chat.team;

describe("TeamShell 话题接线", () => {
  it("对话列渲染激活话题的公共流会话，而不是固定团队主会话", () => {
    expect(SHELL).toContain("plazaSessionId(team, activeTopicId)");
    expect(SHELL).toContain("<ChatStream session={plazaSession} />");
    expect(SHELL).not.toContain("<ChatStream session={mainSession} />");
  });

  it("主视图挂话题条与模式选择；停止 / 暂停时遮住发送区并给续开", () => {
    expect(SHELL).toContain("<TopicBar");
    expect(SHELL).toContain("<TeamModeSelect");
    expect(SHELL).toContain('view.kind === "main" && (');
    expect(SHELL).toContain('data-testid="topic-locked"');
    expect(SHELL).toContain('data-testid="topic-resume-inline"');
    expect(SHELL).toContain('topicAcceptsInput(activeTopic)');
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
