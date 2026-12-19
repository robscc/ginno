/**
 * AgentHome 快捷任务语言（agent 方案 v1.3 P02-04 显示验收 / qa-shell D1）。
 *
 * 快捷任务文案跟随**应用 locale**（设置里的语言，auto 已展开），不读浏览器
 * navigator.language：应用 zh-CN、浏览器 en-US 时曾整排英文。
 * node 环境静态渲染；点击预填交给 packaged UI e2e
 * （tests/e2e/test_packaged_ui_a13_shell_nav.py::test_p02_04_…）。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string) => k,
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => {} }) }));

let locale = "en";
vi.mock("@/i18n/provider", () => ({ useLocaleCtx: () => ({ locale }) }));

const store = {
  agents: [
    { id: "research", name: "研究员", description: "", icon: "bot", color: "#7c3aed", subagent_models: {} },
  ],
  sessions: [],
  setActiveSession: () => {},
};
vi.mock("@/lib/store", () => ({ useGinno: () => store }));

import AgentHome from "@/components/settings/agents/AgentHome";

const ZH = ["帮我梳理今天要推进的三件事", "回顾我最近的工作", "把当前进展整理成一份"];
const EN = ["Outline the three things", "Review my recent work", "Turn the current progress"];
const noop = () => {};

function quickTexts(html: string): string[] {
  // 每个快捷按钮：data-quick-key="…" … >文案</button>
  return [...html.matchAll(/data-quick-key="[^"]+"[^>]*>([^<]*)<\/button>/g)].map((m) => m[1]);
}

describe("AgentHome 快捷任务跟随应用 locale", () => {
  it("应用 zh-CN：三张卡都是中文，且点击回传中文", () => {
    locale = "zh-CN";
    const texts = quickTexts(renderToStaticMarkup(<AgentHome agentId="research" onNew={noop} />));
    expect(texts).toHaveLength(3);
    texts.forEach((t, i) => {
      expect(t).toContain(ZH[i]);
      expect(t).not.toContain(EN[i]);
    });
  });

  it("应用 en：三张卡都是英文", () => {
    locale = "en";
    const texts = quickTexts(renderToStaticMarkup(<AgentHome agentId="research" onNew={noop} />));
    expect(texts).toHaveLength(3);
    texts.forEach((t, i) => {
      expect(t).toContain(EN[i]);
      expect(t).not.toContain(ZH[i]);
    });
  });
});
