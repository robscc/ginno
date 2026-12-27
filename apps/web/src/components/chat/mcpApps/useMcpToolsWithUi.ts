"use client";

import { useEffect, useState } from "react";
import { toolsWithUi, type McpToolUiInfo } from "@/lib/api/mcpApps";

/** MCP Apps 清单（docs/mcp-apps-design.md §2）：挂载拉一次，store 单飞去重
 * （N 张卡的会话也只发一次请求）；resolved 后 setState 补渲染。MCP 连接
 * 变化靠 staleMs 过期后的下一次挂载/刷新收口，P0 不做推送。 */
export function useMcpToolsWithUi(): Record<string, McpToolUiInfo> {
  const [map, setMap] = useState<Record<string, McpToolUiInfo>>(() => toolsWithUi.peek() ?? {});
  useEffect(() => {
    let alive = true;
    toolsWithUi
      .get()
      .then((m) => {
        if (alive) setMap(m);
      })
      .catch(() => {
        /* 拉不到清单就不渲染 app 卡（普通气泡照常） */
      });
    return () => {
      alive = false;
    };
  }, []);
  return map;
}
