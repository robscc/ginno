/**
 * 聊天侧技能清单的作用域（agent-product-review v1.3 §5 · P05 增量）。
 *
 * 斜杠菜单 / 搜索、上下文管理（工具面板）与新建草稿共用同一个作用域：
 * `project_slug` + `agent_id` + `session_id`（已有会话才传）。服务端
 * `GET /api/skills` / `GET /api/skills/session_view` 据此走与运行时完全相同的
 * 技能决策——被角色策略、子任务上限或会话禁用关闭的技能不再出现在菜单里。
 *
 * 一个个人会话固定一个智能体（P03）：会话已创建后，角色与项目**只取会话自身
 * 的绑定**——输入框里残留的 @ 目标 / 草稿点选不改变作用域（服务端同样忽略冲突
 * 的 agent_id / project_slug，见 `SkillScope.for_http`）。只有新建草稿（没有
 * session_id）才按 @ 的角色预览。
 *
 * 纯函数 + 不依赖 React，便于 node 环境单测（见 chatSkillScope.test.ts）。
 */
import type { SessionMeta, SkillSummary } from "./types";

export interface ChatSkillScope {
  project_slug: string;
  agent_id?: string;
  session_id?: string;
}

/** 单项目 Web 应用与 listArtifacts / listSkills 同一口径。 */
export const DEFAULT_PROJECT_SLUG = "default";

type SessionLike = Pick<SessionMeta, "id" | "agent_id"> & { project_slug?: string | null };

/**
 * 当前对话的技能作用域。
 * - 已有会话：`session_id` + 项目 + 角色全部来自会话的绑定；`targetAgentId`
 *   （@提及 / 暂选目标）**不参与**——个人会话不可切换身份，带着它只会让
 *   请求白跑一次（服务端忽略）并让作用域键随 @ 抖动重拉清单。
 * - 新建草稿：没有 session_id；只有 @了角色才带 agent_id——没有角色时运行时
 *   同样不按角色解析，两端一致。
 */
export function chatSkillScope(
  session: SessionLike | null | undefined,
  targetAgentId: string | null | undefined,
): ChatSkillScope {
  const project_slug = session?.project_slug || DEFAULT_PROJECT_SLUG;
  const scope: ChatSkillScope = { project_slug };
  const agent = session?.id ? session.agent_id || undefined : targetAgentId || undefined;
  if (agent) scope.agent_id = agent;
  if (session?.id) scope.session_id = session.id;
  return scope;
}

/** 作用域键：用于「同一个作用域不重复请求」与「迟到响应不串人」。 */
export function chatSkillScopeKey(scope: ChatSkillScope | null | undefined): string {
  if (!scope) return "";
  return [scope.project_slug, scope.agent_id ?? "", scope.session_id ?? ""].join("\u001f");
}

export function chatSkillsQuery(scope: ChatSkillScope): string {
  const q = new URLSearchParams();
  q.set("project_slug", scope.project_slug);
  if (scope.agent_id) q.set("agent_id", scope.agent_id);
  if (scope.session_id) q.set("session_id", scope.session_id);
  return q.toString();
}

/**
 * 带序号守卫的作用域清单加载器：每次 `load` 递增序号，只有**最后一次**请求
 * 的结果会返回；旧请求迟到（切换会话 / 切换 @角色后上一个响应才回来）返回
 * `null`，调用方据此丢弃——旧请求迟到不串人。
 */
export function createScopedSkillsLoader(
  fetcher: (scope: ChatSkillScope) => Promise<SkillSummary[]>,
) {
  let seq = 0;
  return {
    async load(scope: ChatSkillScope): Promise<{ key: string; skills: SkillSummary[] } | null> {
      const mine = ++seq;
      const skills = await fetcher(scope);
      if (mine !== seq) return null;
      return { key: chatSkillScopeKey(scope), skills };
    },
  };
}

// ---- 工具面板（上下文管理）数据源 ----

export interface SessionSkillRow extends SkillSummary {
  /** true = 当前可见（开关为开）；false = 仅被本会话禁用，可在此重新打开。 */
  on: boolean;
}

export interface SessionSkillsView {
  ok: boolean;
  scope: { agent_id: string | null; session_id: string | null; project_slug: string | null };
  skills: SkillSummary[];
  recoverable: Array<{ skill: SkillSummary; reason: string }>;
  locked: Array<{ name: string; reason: string }>;
  agent_unresolved?: string;
  /** sid 在服务端定位不到：三组全空（不回退全量）。 */
  session_unresolved?: string;
  /** 被会话绑定覆盖掉的客户端参数（P03：会话不可切换身份）。 */
  ignored_params?: string[];
}

/**
 * 服务端 session_view → 面板行。可见项为开；「可恢复项」为本会话禁用、面板
 * 可以重新打开的项（开关为关）。`locked`（角色策略 / 父上限 / 平台开关）不
 * 生成行——面板展示了也放不开父上限。豁免内置（browser）沿用旧规则不列出。
 */
export function skillRowsFromSessionView(view: SessionSkillsView | null | undefined): SessionSkillRow[] {
  // 未知 sid：服务端三组全空；不回落到任何全量清单。
  if (!view || view.session_unresolved) return [];
  const rows: SessionSkillRow[] = [];
  const seen = new Set<string>();
  for (const s of view.skills || []) {
    if (!s?.name || seen.has(s.name)) continue;
    seen.add(s.name);
    rows.push({ ...s, on: true });
  }
  for (const r of view.recoverable || []) {
    const s = r?.skill;
    if (!s?.name || seen.has(s.name)) continue;
    seen.add(s.name);
    rows.push({ ...s, on: false });
  }
  return rows.filter((r) => r.name !== "browser");
}
