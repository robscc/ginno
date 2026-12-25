import type { SkillInstallScript, SkillSummary } from "@/lib/types";

/** 安装闸门展示用纯逻辑：完整性状态、来源徽标、安装脚本按路径归组。 */

export interface ScriptGroup {
  path: string;
  entries: SkillInstallScript[];
}

export function groupInstallScripts(scripts: SkillInstallScript[] | undefined): ScriptGroup[] {
  const out: ScriptGroup[] = [];
  const byPath = new Map<string, ScriptGroup>();
  for (const s of scripts ?? []) {
    const path = s.path || s.id;
    let group = byPath.get(path);
    if (!group) {
      group = { path, entries: [] };
      byPath.set(path, group);
      out.push(group);
    }
    group.entries.push(s);
  }
  return out;
}

export function skillGateStatus(
  s: Pick<SkillSummary, "builtin" | "integrity">,
): string {
  return s.integrity?.status ?? (s.builtin ? "builtin" : "ok");
}

/** pending（待确认安装脚本/高风险）或 changed（内容被改，已停用）或
 *  unrecorded（本功能前安装/手工放入，未锚定）都需要用户动作。 */
export function skillNeedsGateAction(s: Pick<SkillSummary, "builtin" | "integrity">): boolean {
  const st = skillGateStatus(s);
  return st === "pending" || st === "changed" || st === "unrecorded";
}

export type SkillGateMessageKey =
  | "gate.pending"
  | "gate.changed"
  | "gate.unrecorded"
  | "gate.source.local"
  | "gate.source.repo"
  | "gate.source.third_party"
  | "gate.source.legacy"
  | "gate.scan.high"
  | "gate.scan.medium"
  | "gate.scan.low";

export function gateBadgeKey(status: string): SkillGateMessageKey | null {
  switch (status) {
    case "pending":
      return "gate.pending";
    case "changed":
      return "gate.changed";
    case "unrecorded":
      return "gate.unrecorded";
    default:
      return null;
  }
}

export function sourceBadgeKey(
  kind: string | undefined,
  builtin?: boolean,
): SkillGateMessageKey | null {
  if (builtin) return null;
  switch (kind) {
    case "local":
      return "gate.source.local";
    case "repo":
      return "gate.source.repo";
    case "third_party":
      return "gate.source.third_party";
    case "legacy":
      return "gate.source.legacy";
    default:
      return null;
  }
}

export function scanBadgeKey(grade: string | undefined): SkillGateMessageKey | null {
  switch (grade) {
    case "high":
      return "gate.scan.high";
    case "medium":
      return "gate.scan.medium";
    case "low":
      return "gate.scan.low";
    default:
      return null;
  }
}

export function visibleFindings(grade: string | undefined): boolean {
  return grade === "high" || grade === "medium" || grade === "low";
}
