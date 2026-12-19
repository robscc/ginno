import { describe, expect, it, beforeEach } from "vitest";

import {
  MENTION_DISPLAY_EMOJI,
  materializeMentions,
  mentionAtomicDeleteStart,
  mentionDisplayMap,
  mentionDisplayToken,
  pruneMentions,
} from "./commandMenu";

describe("mention display tokens (2026-11-10 显示形态化)", () => {
  beforeEach(() => {
    mentionDisplayMap.clear();
  });

  it("每个 mention kind 都有显示 emoji", () => {
    for (const k of ["agent", "artifact", "session", "result", "instance"]) {
      // 必须是真实的 emoji，而不是 mentionDisplayToken 的通用回退 "🔗"
      expect(MENTION_DISPLAY_EMOJI[k]).toMatch(/^\p{Extended_Pictographic}$/u);
      expect(MENTION_DISPLAY_EMOJI[k]).not.toBe("🔗");
    }
    expect(Object.keys(MENTION_DISPLAY_EMOJI).sort()).toEqual(["agent", "artifact", "instance", "result", "session"]);
  });

  it("display token = emoji + label + 尾空格", () => {
    expect(mentionDisplayToken("artifact", "报告.md")).toBe("📎 报告.md ");
    expect(mentionDisplayToken("agent", "Dev Agent")).toBe("🤖 Dev Agent ");
  });

  it("materialize：display → 协议 token（含重复与长串优先）", () => {
    const d1 = mentionDisplayToken("artifact", "报告.md");
    const d2 = mentionDisplayToken("artifact", "报告.md.v2");
    mentionDisplayMap.set(d1, "@artifact:报告.md ");
    mentionDisplayMap.set(d2, "@artifact:报告.md.v2 ");
    // 长串（.v2）必须先替换，否则 d1 会把 d2 的前缀吃掉。
    const out = materializeMentions(`见 ${d2}和 ${d1}`, mentionDisplayMap);
    expect(out).toBe("见 @artifact:报告.md.v2 和 @artifact:报告.md ");
  });

  it("materialize：display miss（手改文本）原样降级", () => {
    const out = materializeMentions("📎 我改过的名字", mentionDisplayMap);
    expect(out).toBe("📎 我改过的名字");
  });

  it("pruneMentions：token 或 display 任一出现即保留", () => {
    const m = [{ kind: "artifact" as const, id: "x", label: "报告.md" }];
    expect(pruneMentions(m, "看 @artifact:报告.md 一下")).toHaveLength(1);
    expect(pruneMentions(m, "看 📎 报告.md 一下")).toHaveLength(0); // map 为空时不认 display
    const d = mentionDisplayToken("artifact", "报告.md");
    mentionDisplayMap.set(d, "@artifact:报告.md ");
    expect(pruneMentions(m, "看 📎 报告.md 一下")).toHaveLength(1);
    expect(pruneMentions(m, "无关文本")).toHaveLength(0);
  });

  it("atomicDelete：display / token 含空格 / token 无尾空格三形态整块删", () => {
    const d = mentionDisplayToken("agent", "Dev Agent");
    mentionDisplayMap.set(d, "@agent:Dev Agent ");
    expect(mentionAtomicDeleteStart(`你好 ${d}`, 3 + d.length)).toBe(3);
    expect(mentionAtomicDeleteStart("你好 @agent:Dev Agent ", 4 + 16)).toBe(3);
    expect(mentionAtomicDeleteStart("你好 @agent:Dev Agent", 3 + 15)).toBe(3);
    expect(mentionAtomicDeleteStart("普通文本", 4)).toBeNull();
  });
});

import { limitMenuItems, matchScore, type MenuItem } from "./commandMenu";

describe("mention P2：拼音首字母 + fuzzy + 菜单限量", () => {
  it("matchScore：contains > 拼音首字母 > fuzzy 子序列", () => {
    expect(matchScore("会话 热更新", "热更")).toBe(3);
    expect(matchScore("会话 热更新", "hr")).toBe(2); // 拼音首字母 hhrgx
    expect(matchScore("Ginno开发区", "gnn")).toBe(1); // fuzzy 子序列
    expect(matchScore("Ginno开发区", "zzz")).toBe(0);
    expect(matchScore("任意", "")).toBe(0);
  });

  it("limitMenuItems：每组 10 + 总 28 + 截断组 groupTotal 徽标", () => {
    const items: MenuItem[] = [
      ...Array.from({ length: 23 }, (_, i) => ({
        kind: "session" as const, id: `s${i}`, label: `s${i}`, detail: "",
        group: "会话", insert: "",
      })),
      ...Array.from({ length: 14 }, (_, i) => ({
        kind: "artifact" as const, id: `a${i}`, label: `a${i}`, detail: "",
        group: "产物", insert: "",
      })),
    ];
    const out = limitMenuItems(items);
    const sess = out.filter((x) => x.group === "会话");
    const arts = out.filter((x) => x.group === "产物");
    expect(sess).toHaveLength(10);
    expect(sess[0].groupTotal).toBe(23);
    expect(arts).toHaveLength(10); // 10+10=20 < 28 不触总上限
    expect(out).toHaveLength(20);
  });

  it("limitMenuItems：28 行软上限从末尾组砍", () => {
    const items: MenuItem[] = [
      ...Array.from({ length: 10 }, (_, i) => ({ kind: "session" as const, id: `s${i}`, label: "", detail: "", group: "A", insert: "" })),
      ...Array.from({ length: 10 }, (_, i) => ({ kind: "artifact" as const, id: `a${i}`, label: "", detail: "", group: "B", insert: "" })),
      ...Array.from({ length: 20 }, (_, i) => ({ kind: "result" as const, id: `r${i}`, label: "", detail: "", group: "C", insert: "" })),
    ];
    const out = limitMenuItems(items);
    expect(out).toHaveLength(28);
    expect(out.filter((x) => x.group === "C")).toHaveLength(8); // 28-20
  });
});

// ---------------------------------------------------------------------------
// AgentTeam @ 投递菜单 + 键盘禁选（backlog P1-12 / P1-21）
// ---------------------------------------------------------------------------

import { buildMenuItems, firstEnabledIndex, nextEnabledIndex } from "./commandMenu";
import type { TeamMemberRow } from "@/lib/types";

function member(over: Partial<TeamMemberRow> = {}): TeamMemberRow {
  return {
    instance_id: "ai_1",
    agent_id: "dev",
    display_name: "开发",
    session_id: "s-dev",
    role: "member",
    machine: "local",
    status: "idle",
    status_detail: "",
    last_active: 0,
    ...over,
  } as TeamMemberRow;
}

const mentionTrigger = {
  kind: "mention" as const,
  tokenStart: 0,
  query: "",
  mentionKind: null,
};

describe("团队 @ 菜单：blocked 禁选（P1-12）", () => {
  it("blocked 成员标 disabled，其余可选", () => {
    const items = buildMenuItems(mentionTrigger as never, {
      skills: [],
      agents: [],
      artifacts: [],
      teamMembers: [
        member({ instance_id: "a", agent_id: "dev", status: "blocked" }),
        member({ instance_id: "b", agent_id: "writer", display_name: "文书", status: "idle" }),
      ],
    });
    // v1.3 P08-02：成员候选按 **instance_id** 寻址（id 不再是 agent_id）。
    const byId = Object.fromEntries(items.map((i) => [i.id, i]));
    expect(byId["a"].disabled).toBe(true);
    expect(byId["b"].disabled).toBeFalsy();
    expect(byId["dev"]).toBeUndefined();
  });

  it("团队菜单只含成员实例与本团队产物，不含工作流/记忆", () => {
    const items = buildMenuItems(mentionTrigger as never, {
      skills: [],
      agents: [],
      artifacts: [],
      teamMembers: [member()],
    });
    expect(items.every((i) => i.kind === "instance" || i.kind === "artifact")).toBe(true);
  });

  it("insert token 用 display_name 而非 agent_id（P1-13 的根因之一）", () => {
    const items = buildMenuItems(mentionTrigger as never, {
      skills: [],
      agents: [],
      artifacts: [],
      teamMembers: [member({ agent_id: "dev", display_name: "开发" })],
    });
    expect(items[0].insert).toBe("@instance:开发 ");
    expect(items[0].insert).not.toContain("dev");
  });

  it("同身份多实例：候选标签带短 ID、id 各自是 instance_id（P08-02）", () => {
    const items = buildMenuItems(mentionTrigger as never, {
      skills: [],
      agents: [],
      artifacts: [],
      teamMembers: [
        member({ instance_id: "ai_aaaa1111", short_id: "1111", display_name: "研究员" }),
        member({ instance_id: "ai_bbbb2222", short_id: "2222", display_name: "研究员" }),
      ],
    });
    expect(items.map((i) => i.id)).toEqual(["ai_aaaa1111", "ai_bbbb2222"]);
    expect(items[0].label).toBe("研究员 ·1111");
    expect(items[1].label).toBe("研究员 ·2222");
    expect(items[0].insert).not.toBe(items[1].insert);
    expect(items[0].detail).toContain("#1111");
    expect(MENTION_DISPLAY_EMOJI.instance).toBeTruthy();
  });
});

describe("键盘导航跳过禁选项（P1-12）", () => {
  const mk = (disabled: boolean): Pick<MenuItem, "disabled"> => ({ disabled });

  it("首项 blocked 时初始高亮落到第二个", () => {
    expect(firstEnabledIndex([mk(true), mk(false), mk(false)])).toBe(1);
  });

  it("全部禁选 → 回落 0（Enter 侧另有守卫）", () => {
    expect(firstEnabledIndex([mk(true), mk(true)])).toBe(0);
    expect(nextEnabledIndex([mk(true), mk(true)], 0, 1)).toBe(0);
  });

  it("向下跳过禁选项并环绕", () => {
    const items = [mk(false), mk(true), mk(false)];
    expect(nextEnabledIndex(items, 0, 1)).toBe(2);
    expect(nextEnabledIndex(items, 2, 1)).toBe(0);
  });

  it("向上跳过禁选项并环绕", () => {
    const items = [mk(false), mk(true), mk(false)];
    expect(nextEnabledIndex(items, 2, -1)).toBe(0);
    expect(nextEnabledIndex(items, 0, -1)).toBe(2);
  });

  it("空列表不抛", () => {
    expect(nextEnabledIndex([], 0, 1)).toBe(0);
    expect(firstEnabledIndex([])).toBe(0);
  });

  it("无禁选项时等价于普通环形步进", () => {
    const items = [mk(false), mk(false), mk(false)];
    expect(nextEnabledIndex(items, 0, 1)).toBe(1);
    expect(nextEnabledIndex(items, 0, -1)).toBe(2);
  });
});
