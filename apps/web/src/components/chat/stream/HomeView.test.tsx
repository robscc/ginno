/**
 * HomeView 首帧标题（node 环境，无 DOM）：静态导出里预渲染的就是这一帧，浏览器水合时
 * 也先渲染这一帧——所以它不能依赖时钟。把系统时间定到一天里的四个时段各渲染一次，
 * 都必须是同一句不带问候词的话（分时段问候在挂载后才出现，那里依赖 useEffect，
 * 留给 packaged UI e2e）。背景：预渲染「下午好」而浏览器在 18 点后水合会报
 * React #425/#418（文本不匹配），CI 的界面回归整批误红。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));
vi.mock("../FirstRunCards", () => ({
  FirstRunCards: () => null,
}));

import { uiText } from "@/i18n/uiText";
import { HomeView } from "./HomeView";

function firstPaint(): string {
  return renderToStaticMarkup(
    <HomeView agents={[] as never} target={null} agentChips={null} composer={null}
      showFirstRun={false} firstRunBusy={false}
      onMountFolder={() => {}} onAsk={() => {}} onWorkflow={() => {}} onDismiss={() => {}}
      onChipFill={() => {}} onOpenGoal={() => {}} />,
  );
}

describe("HomeView 首帧标题", () => {
  it.each([3, 9, 15, 21])("%i 点：与时钟无关，是导出里预渲染的那一句", hour => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 11, 15, hour, 7));
    try {
      const html = firstPaint();
      expect(html).toContain(uiText("greeting.plain"));
      for (const part of ["lateNight", "morning", "afternoon", "evening"] as const) {
        expect(html).not.toContain(uiText(`greeting.${part}`));
      }
    } finally {
      vi.useRealTimers();
    }
  });
});
