/**
 * 全局视觉基础回归（设计 1/5：紧凑尺寸令牌 + text-base 背景同色风险）。
 *
 * 背景：tailwind.config.ts 的 `colors.base` 遮蔽 Tailwind 的 `base` 字号关键字，
 * `text-base` 同时编译出 `font-size:1rem` 和 `color:rgb(var(--base))`——
 * 元素上没有另一个 `text-<颜色>` 时，文字就是页面底色（ImageSaveDialog /
 * DelegatedGuideDialog / RunConfirmation 三处弹窗标题曾因此不可读）。
 *
 * 本测试不依赖 DOM：直接读源码、编译 Tailwind CSS 断言产物。
 */
import { describe, expect, it } from "vitest";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { tmpdir } from "node:os";

const WEB_ROOT = path.resolve(__dirname, "..", "..");
const SRC = path.join(WEB_ROOT, "src");
const globalsCss = readFileSync(path.join(SRC, "app", "globals.css"), "utf8");
const tailwindConfig = readFileSync(path.join(WEB_ROOT, "tailwind.config.ts"), "utf8");

function walk(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) walk(full, out);
    else if (/\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name)) out.push(full);
  }
  return out;
}

// className 字面量里出现 `text-base` 且没有同串内前景色的位置。
// 允许清单 = 已核实为有意前景且归属其他团队、本批不动的存量；新增命中必须显式处理。
const INTENTIONAL_TEXT_BASE: Record<string, string> = {
  "components/scheduled/TasksPanel.tsx": "彩色 emoji 图标 span（⚡/💬 自带颜色），计划任务面板归属其他团队",
};

function classNameLiterals(source: string): string[] {
  const literals: string[] = [];
  // 先剥掉行注释与块注释（Markdown.tsx 用引号举例说明 text-base 的坑）
  source = source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
  const re = /["'`]([^"'`\n]*\btext-base\b[^"'`\n]*)["'`]/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(source))) literals.push(m[1]);
  return literals;
}

/** 用仓库真实的 tailwind.config.ts + globals.css 编译一段探针 HTML（模块级，供多个 describe 共用）。 */
function compileTailwind(html: string): string {
  const cli = path.join(WEB_ROOT, "node_modules", ".bin", "tailwindcss");
  const dir = mkdtempSync(path.join(tmpdir(), "ginno-twc-"));
  try {
    const content = path.join(dir, "probe.html");
    writeFileSync(content, html);
    return execFileSync(cli, ["-c", "tailwind.config.ts", "-i", "src/app/globals.css", "--content", content], {
      cwd: WEB_ROOT, encoding: "utf8",
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

describe("text-base 背景同色风险", () => {
  it("Tailwind 产物里 .text-base 确实附带 color: var(--base)（风险前提仍然成立）", () => {
    if (!existsSync(path.join(WEB_ROOT, "node_modules", ".bin", "tailwindcss"))) return; // 无依赖环境跳过
    const css = compileTailwind('<p class="text-base text-ui-font">x</p>');
    const rules = [...css.matchAll(/^\.text-base \{([^}]*)\}/gm)].map(x => x[1]);
    expect(rules.some(body => /font-size:\s*1rem/.test(body))).toBe(true);
    expect(rules.some(body => /color:\s*rgb\(var\(--base\)/.test(body))).toBe(true);
    expect(rules.every(body => !/color:/.test(body) || /var\(--base\)/.test(body))).toBe(true);
  });

  it("text-ui-font 工具类只出字号与行高，不出颜色", () => {
    if (!existsSync(path.join(WEB_ROOT, "node_modules", ".bin", "tailwindcss"))) return;
    const css = compileTailwind('<p class="text-sm text-lg text-ui-font min-h-ui-action h-ui-control p-ui-panel min-w-ui-touch">x</p>');
    const m = css.match(/^\.text-ui-font \{([^}]*)\}/m);
    expect(m?.[1]).toMatch(/font-size:\s*var\(--ui-font\)/);
    expect(m?.[1]).toMatch(/line-height:\s*1\.25rem/);
    expect(m?.[1]).not.toMatch(/color/);
    for (const cls of ["min-h-ui-action", "h-ui-control", "p-ui-panel", "min-w-ui-touch"]) {
      expect(css, cls).toMatch(new RegExp(`^\\.${cls} \\{[^}]*var\\(--ui-`, "m"));
    }
    // 不改默认档位：正文字号工具类保持原值
    expect(css).toMatch(/^\.text-sm \{[^}]*font-size:\s*0\.875rem/m);
    expect(css).toMatch(/^\.text-lg \{[^}]*font-size:\s*1\.125rem/m);
  });

  it("三处弹窗标题不再使用 text-base，且显式声明 text-txt", () => {    const files = [
      "components/chat/blocks/ImageSaveDialog.tsx",
      "components/chat/delegated/DelegatedGuideDialog.tsx",
      "components/workflow/studio/RunConfirmation.tsx",
    ];
    for (const rel of files) {
      const source = readFileSync(path.join(SRC, rel), "utf8");
      expect(classNameLiterals(source), `${rel} 不得再出现 text-base`).toEqual([]);
      expect(source).toMatch(/<h2[^>]*className="[^"]*text-\[1rem\][^"]*text-txt[^"]*"/);
    }
  });

  it("全仓 tsx 的 className 字面量：text-base 必须带同串前景色，否则在允许清单里", () => {
    const offenders: string[] = [];
    for (const file of walk(SRC)) {
      const rel = path.relative(SRC, file);
      for (const literal of classNameLiterals(readFileSync(file, "utf8"))) {
        // 排除注释行（Markdown.tsx 的说明注释含 text-base 字样）
        if (/\btext-(txt|muted|faint|red|green|white|black|violet|amber|yellow|blue|indigo|accent)\b/.test(literal)) continue;
        if (rel in INTENTIONAL_TEXT_BASE) continue;
        offenders.push(`${rel}: ${literal.trim()}`);
      }
    }
    expect(offenders).toEqual([]);
  });
});

describe("桌面紧凑尺寸令牌与焦点规则", () => {
  it(":root 定义五个尺寸令牌（像素值按规范钉住）", () => {
    for (const [name, value] of [
      ["--ui-control-h", "32px"],
      ["--ui-action-h", "28px"],
      ["--ui-panel-pad", "12px"],
      ["--ui-font", "0.8125rem"],
      ["--ui-touch-target", "44px"],
    ]) {
      expect(globalsCss).toMatch(new RegExp(`${name}:\\s*${value.replace(".", "\\.")};`));
    }
  });

  it("令牌不随主题/字号档位改写：html.light 不覆盖 --ui-*，body 字号未被缩小", () => {
    const light = globalsCss.match(/^html\.light \{[^}]*\}/m)?.[0] ?? "";
    expect(light).not.toMatch(/--ui-/);
    const htmlBody = globalsCss.match(/^html,\nbody \{[^}]*\}/m)?.[0] ?? "";
    expect(htmlBody).not.toMatch(/font-size/);
  });

  it("全局焦点规则在 base 层、零特异性，且排除 tabindex=-1 的程序化聚焦容器", () => {
    const rule = globalsCss.match(/@layer base \{\n\s*:where\(([^{]*)\)\:focus-visible \{\n([^}]*)\}/);
    expect(rule, "存在 @layer base :where(...):focus-visible").not.toBeNull();
    expect(rule![1]).toMatch(/\[tabindex\]:not\(\[tabindex="-1"\]\)/);
    expect(rule![1]).toContain("button");
    expect(rule![2]).toMatch(/outline:\s*2px solid rgb\(var\(--accent\)\)/);
    // 在 .field（outline-none + focus:border-indigo）之后声明也必须落在更低的层
    const baseIdx = globalsCss.indexOf("@layer base {\n  :where(");
    const componentsIdx = globalsCss.indexOf("@layer components {");
    expect(baseIdx).toBeGreaterThan(componentsIdx);
  });

  it("不做全局按钮覆盖：令牌仅通过 .ui-control/.ui-action/.ui-panel-pad opt-in，.field/.nav-item 未改", () => {
    expect(globalsCss).not.toMatch(/^\s*(?:\*\s*,\s*)?button\s*\{[^}]*min-height/m);
    expect(globalsCss).toMatch(/^\s*\.ui-control \{/m);
    expect(globalsCss).toMatch(/^\s*\.ui-action \{/m);
    expect(globalsCss).toMatch(/^\s*\.ui-action-icon \{/m);
    expect(globalsCss).toMatch(/^\s*\.ui-panel-pad \{/m);
    expect(globalsCss).toMatch(/@media \(pointer: coarse\) \{\s*\.ui-action, \.ui-control, \.ui-action-icon \{\s*min-height: var\(--ui-touch-target\)/);
    const field = globalsCss.match(/^  \.field \{\n\s*(@apply[^;]*);/m)?.[1] ?? "";
    expect(field).toContain("text-sm text-txt outline-none");
    expect(field).not.toContain("--ui-");
    const nav = globalsCss.match(/^  \.nav-item \{\n\s*(@apply[^;]*);/m)?.[1] ?? "";
    expect(nav).not.toContain("--ui-");
  });

  it("Tailwind 配置暴露令牌工具类，且 colors.base 遮蔽风险的注释仍在", () => {
    expect(tailwindConfig).toMatch(/fontSize:\s*\{\s*"ui-font": \["var\(--ui-font\)"/);
    expect(tailwindConfig).toContain('"ui-action": "var(--ui-action-h)"');
    expect(tailwindConfig).toContain('"ui-touch": "var(--ui-touch-target)"');
    expect(tailwindConfig).toMatch(/base: "rgb\(var\(--base\)/);
  });
});

describe("统一字号阶梯（2026-12-22 字体方案）", () => {
  // 五档语义 + 既有 text-[Npx] 折叠表：像素 → 令牌。改折叠规则必须同步这里。
  const FOLD: Record<string, [string, string]> = {
    "10px": ["0.625rem", "0.875rem"],
    "10.5px": ["0.625rem", "0.875rem"],
    "11px": ["0.6875rem", "1rem"],
    "11.5px": ["0.6875rem", "1rem"],
    "12px": ["0.6875rem", "1rem"],
    "12.5px": ["0.8125rem", "1.25rem"],
    "13px": ["0.8125rem", "1.25rem"],
    "13.5px": ["0.8125rem", "1.25rem"],
    "15px": ["0.9375rem", "1.375rem"],
  };

  it("配置声明五档语义字号与全部像素折叠键，字体栈以苹方/系统字体优先", () => {
    for (const tier of ["label", "meta", "body", "title", "page"]) {
      expect(tailwindConfig, tier).toMatch(new RegExp(`^\\s*${tier}: \\["`, "m"));
    }
    for (const px of Object.keys(FOLD)) {
      expect(tailwindConfig, px).toContain(`"[${px}]": [`);
    }
    // 不再有 Inter 排在首位：中英混排字面高度不一致的根因。
    expect(tailwindConfig).not.toMatch(/sans: \["Inter"/);
    expect(tailwindConfig).toMatch(/sans: \["-apple-system", "BlinkMacSystemFont", "PingFang SC"/);
    // text-xs 并入 meta 档；text-sm 是对话正文，保持 14px 不缩。
    expect(tailwindConfig).toMatch(/xs: \["0\.6875rem", \{ lineHeight: "1rem" \}\]/);
  });

  it("编译产物：text-[Npx] 折叠为 rem 字号 + 行高，且绝不输出 color", () => {
    if (!existsSync(path.join(WEB_ROOT, "node_modules", ".bin", "tailwindcss"))) return;
    const classes = [...Object.keys(FOLD).map((px) => `text-[${px}]`), "text-[17px]", "text-xs", "text-sm"].join(" ");
    const css = compileTailwind(`<p class="${classes} text-xs">x</p>`);
    for (const [px, [size, lh]] of Object.entries(FOLD)) {
      // CSS 选择器转义为 `.text-\[10px\]` / `.text-\[10\.5px\]`（od 实测，单反斜杠）。
      // 用函数式 replace 避免替换串里 `\.` 被二次解释；再整体转义成正则。
      const literal = `.text-\\[${px.replace(".", () => "\\.")}\\]`;
      const pattern = literal.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const m = css.match(new RegExp(`^${pattern} \\{([^}]*)\\}`, "m"));
      expect(m, `text-[${px}] 必须被折叠（不能退回固定 ${px}）`).not.toBeNull();
      expect(m![1]).toMatch(new RegExp(`font-size:\\s*${size.replace(".", "\\.")}`));
      expect(m![1]).toMatch(new RegExp(`line-height:\\s*${lh.replace(".", "\\.")}`));
      expect(m![1]).not.toMatch(/color/);
    }
    // 落在任何一档之外的任意值保持原样，不被误伤。
    expect(css).toMatch(/^\.text-\\\[17px\\\] \{[^}]*font-size:\s*17px/m);
    expect(css).toMatch(/^\.text-xs \{[^}]*font-size:\s*0\.6875rem/m);
    expect(css).toMatch(/^\.text-sm \{[^}]*font-size:\s*0\.875rem/m);
  });
});
