import { describe, expect, it } from "vitest";
import {
  gateBadgeKey,
  groupInstallScripts,
  scanBadgeKey,
  skillGateStatus,
  skillNeedsGateAction,
  sourceBadgeKey,
} from "./skillGate";

describe("skillGate", () => {
  it("状态徽标：pending/changed 需要用户确认；ok/builtin 不需要", () => {
    expect(skillGateStatus({ builtin: false, integrity: { status: "pending" } })).toBe("pending");
    expect(skillNeedsGateAction({ builtin: false, integrity: { status: "pending" } })).toBe(true);
    expect(skillNeedsGateAction({ builtin: false, integrity: { status: "changed" } })).toBe(true);
    expect(skillNeedsGateAction({ builtin: false, integrity: { status: "unrecorded" } })).toBe(true);
    expect(skillNeedsGateAction({ builtin: false, integrity: { status: "ok" } })).toBe(false);
    expect(skillGateStatus({ builtin: true })).toBe("builtin");
    expect(skillNeedsGateAction({ builtin: true })).toBe(false);
    expect(gateBadgeKey("pending")).toBe("gate.pending");
    expect(gateBadgeKey("ok")).toBeNull();
  });

  it("来源与扫描徽标：builtin 不带来源标签", () => {
    expect(sourceBadgeKey("local")).toBe("gate.source.local");
    expect(sourceBadgeKey("repo")).toBe("gate.source.repo");
    expect(sourceBadgeKey("third_party")).toBe("gate.source.third_party");
    expect(sourceBadgeKey("legacy")).toBe("gate.source.legacy");
    expect(sourceBadgeKey("local", true)).toBeNull();
    expect(sourceBadgeKey("")).toBeNull();
    expect(scanBadgeKey("high")).toBe("gate.scan.high");
    expect(scanBadgeKey("none")).toBeNull();
  });

  it("安装脚本按路径归组：同一路径的文件启发式 + SKILL.md 指令合并成一个勾选项", () => {
    const groups = groupInstallScripts([
      { id: "file:scripts/install.sh", kind: "file", path: "scripts/install.sh" },
      { id: "skill_md:3:scripts/install.sh", kind: "skill_md", path: "scripts/install.sh", line: 3 },
      { id: "package:postinstall", kind: "package_script", path: "package.json", script: "postinstall" },
    ]);
    expect(groups.map((g) => g.path)).toEqual(["scripts/install.sh", "package.json"]);
    expect(groups[0].entries.map((e) => e.kind)).toEqual(["file", "skill_md"]);
    expect(groupInstallScripts(undefined)).toEqual([]);
  });
});
