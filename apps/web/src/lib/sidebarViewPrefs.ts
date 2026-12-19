// 侧栏分组视图偏好的持久化键与首帧解析（agent 方案 P01-05「首装与升级偏好」）。
import type { GroupView } from "@/components/shell/useSessionGrouping";

export const GROUP_VIEW_KEY = "ginno-sidebar-group-view";

const VIEWS: readonly GroupView[] = ["agent", "time", "project"];

/** 存储值合法则沿用（升级保留用户原选择，含旧版项目视图）；否则首装
 *  （还没有任何会话）默认「智能体」，老用户维持原先的时间视图，不擅自改版。 */
export function resolveInitialGroupView(stored: string | null, hasSessions: boolean): GroupView {
  if (stored && (VIEWS as readonly string[]).includes(stored)) return stored as GroupView;
  return hasSessions ? "time" : "agent";
}

/** 读取 localStorage；隐私模式/无 storage 时返回 null（走首装/老用户判定）。 */
export function readStoredGroupView(): string | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage.getItem(GROUP_VIEW_KEY);
  } catch {
    return null;
  }
}
