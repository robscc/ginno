/* 全仓守卫：apps/web/src 的运行时代码不得调用原生 JS 对话框
 * （window.confirm / alert / prompt）。
 *
 * 背景（2026-11-16 事故）：Tauri 的 WKWebView 屏蔽原生 JS 对话框、confirm()
 * 恒返回 false。ConnectorDetail 的 canLeave() 同步调 window.confirm，结果
 * 恒 false → 用户进 A2A 连接器后切不到任何页面。此前只有 ConfirmModal 与
 * ConnectorDetail 各写一条源码断言，其余组件无保护；本文件用 TypeScript
 * 编译器 API 扫全部源文件（AST 级，不受注释、字符串、局部同名函数影响），
 * 一处断言覆盖全仓。`<dialog>.showModal()` 是 HTML 元素方法，不是原生 JS
 * 对话框，不在本守卫范围内。
 *
 * BASELINE 是存量：这些调用在守卫落地时已存在，按「文件 → 处数」精确钉住。
 * 新增一处即红；迁移掉一处也要同步调小数字（精确相等，防止基线只增不减）。
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC_ROOT = fileURLToPath(new URL("..", import.meta.url));
const DIALOGS = new Set(["confirm", "alert", "prompt"]);
const GLOBALS = new Set(["window", "globalThis", "global"]);

/** 存量（相对 apps/web/src）。迁移到 ConfirmModal 后把对应行删掉。 */
const BASELINE: Record<string, number> = {
  "components/right/code/panel/useCodeEditing.ts": 1,
  "components/settings/AgentMemoryPanel.tsx": 2,
  "components/settings/ContextFoldersSettings.tsx": 1,
  "components/settings/DeviceSyncSettings.tsx": 1,
  "components/settings/DiagnosticsSettings.tsx": 2,
  "components/settings/memoryP1/ChangesCard.tsx": 1,
  "components/shell/LinkedSessionsChip.tsx": 2,
};

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) {
      sourceFiles(full, out);
    } else if (/\.(ts|tsx)$/.test(name) && !/\.(test|d)\.tsx?$/.test(name)) {
      out.push(full);
    }
  }
  return out;
}

function nativeDialogCalls(code: string, fileName: string): number[] {
  const sf = ts.createSourceFile(fileName, code, ts.ScriptTarget.Latest, true);
  const lines: number[] = [];
  const visit = (node: ts.Node): void => {
    if (ts.isCallExpression(node)) {
      const expr = node.expression;
      let hit = false;
      if (ts.isPropertyAccessExpression(expr)) {
        hit = ts.isIdentifier(expr.expression) && GLOBALS.has(expr.expression.text) && DIALOGS.has(expr.name.text);
      } else if (ts.isElementAccessExpression(expr) && ts.isStringLiteralLike(expr.argumentExpression)) {
        hit = ts.isIdentifier(expr.expression) && GLOBALS.has(expr.expression.text) && DIALOGS.has(expr.argumentExpression.text);
      }
      if (hit) lines.push(sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1);
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return lines;
}

function scan(): Record<string, number[]> {
  const found: Record<string, number[]> = {};
  for (const full of sourceFiles(SRC_ROOT)) {
    const lines = nativeDialogCalls(readFileSync(full, "utf8"), full);
    if (lines.length) found[relative(SRC_ROOT, full)] = lines;
  }
  return found;
}

describe("原生 JS 对话框全仓守卫", () => {
  const found = scan();

  it("没有基线之外的文件调用 window.confirm / alert / prompt", () => {
    const extra = Object.keys(found).filter((f) => !(f in BASELINE)).sort();
    expect(
      extra,
      `以下文件新增了原生对话框调用（Tauri WKWebView 下 confirm 恒 false，会静默拒绝用户操作；改用 @/components/ConfirmModal）：\n` +
        extra.map((f) => `  ${f}:${found[f].join(",")}`).join("\n"),
    ).toEqual([]);
  });

  it("基线文件的调用处数与登记一致（新增即红；迁移掉后请同步调小）", () => {
    for (const [file, allowed] of Object.entries(BASELINE)) {
      const lines = found[file] ?? [];
      expect(
        lines.length,
        `${file} 的原生对话框调用为 ${lines.length} 处（行 ${lines.join(",") || "-"}），基线登记 ${allowed} 处`,
      ).toBe(allowed);
    }
  });

  it("扫描本身有效：能数出源文件，且能识别 window.confirm 调用", () => {
    expect(sourceFiles(SRC_ROOT).length).toBeGreaterThan(100);
    const probe = [
      "// window.confirm(1) 注释不算",
      'const s = "window.confirm(2)";',
      "const w = window; w.confirm(3); // 别名不追",
      "void confirm(4); // 局部同名函数不算",
      "if (!window.confirm(5)) return;",
      "window?.alert?.(6);",
    ].join("\n");
    expect(nativeDialogCalls(probe, "probe.ts")).toEqual([5, 6]);
  });
});
