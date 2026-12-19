import type { Config } from "tailwindcss";

const config: Config = {
  content: ["./src/**/*.{ts,tsx}"],
  // 应用主题由 html.light 类切换（localStorage，不看 prefers-color-scheme）。`dark:` 变体
  // 跟系统外观走：系统浅色 + 应用暗色主题时落空（暗底上 red-600 3.8:1、amber-800 2.6:1，
  // 2026-12-19 P05 显示矩阵实测）。`night:` = 应用暗色主题（html 无 .light），与
  // globals.css 的 html.light 规则同口径。
  theme: {
    extend: {
      colors: {
        // ⚠️ `base` shadows Tailwind's `base` FONT-SIZE keyword: the utility
        // `text-base` compiles to BOTH font-size:1rem AND color:var(--base),
        // painting text the background color (invisible). Never use `text-base`
        // for font-size here — use `text-[1rem]` (or text-sm/lg/…) instead.
        base: "rgb(var(--base) / <alpha-value>)",
        panel: "rgb(var(--panel) / <alpha-value>)",
        card: "rgb(var(--card) / <alpha-value>)",
        card2: "rgb(var(--card2) / <alpha-value>)",
        line: "rgb(var(--line) / <alpha-value>)",
        line2: "rgb(var(--line2) / <alpha-value>)",
        txt: "rgb(var(--txt) / <alpha-value>)",
        muted: "rgb(var(--muted) / <alpha-value>)",
        faint: "rgb(var(--faint) / <alpha-value>)",
        // 品牌紫语义色（90c431b 重设计时被删，d93b96b 的 iOS 开关又引用了
        // `bg-accent` → 编译为空、track 透明。2026-11-13 补回。）
        accent: "rgb(var(--accent) / <alpha-value>)",
        // `bg-hover` / `hover:bg-hover` 的底色(此前未定义,编译为空)
        hover: "rgb(var(--card2) / <alpha-value>)",
        // 语义色:DEFAULT 保持既有 token 用法(text-green 等);数字档位补齐
        // Tailwind 默认色阶,否则 `bg-violet-600` 这类写法编译为空 → light
        // 模式下白字按钮落在白卡上完全隐形(2026-10-02 连接器安装指引)。
        indigo: { DEFAULT: "#6366f1", 400: "#818cf8", 500: "#6366f1", 600: "#4f46e5" },
        indigo2: "#4f46e5",
        violet: { DEFAULT: "#8b5cf6", 400: "#a78bfa", 500: "#8b5cf6", 600: "#7c3aed" },
        blue: { DEFAULT: "#3b82f6", 400: "#60a5fa", 500: "#3b82f6", 600: "#2563eb" },
        orange: { DEFAULT: "#f97316", 400: "#fb923c", 500: "#f97316", 600: "#ea580c" },
        green: { DEFAULT: "#22c55e", 100: "#dcfce7", 400: "#4ade80", 500: "#22c55e", 600: "#16a34a", 900: "#14532d" },
        red: { DEFAULT: "#ef4444", 400: "#f87171", 500: "#ef4444", 600: "#dc2626" },
        yellow: { DEFAULT: "#eab308", 200: "#fef08a", 400: "#facc15", 500: "#eab308", 600: "#ca8a04", 900: "#713f12" },
      },
      fontFamily: {
        sans: ["Inter", "ui-sans-serif", "system-ui", "-apple-system", "sans-serif"],
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "monospace"],
      },
      borderRadius: {
        xl: "0.9rem",
        "2xl": "1.1rem",
      },
      // 桌面紧凑尺寸令牌（globals.css :root 定义，见 ui-style.md「尺寸与排版」）。
      // 以工具类形态暴露：`h-ui-control` / `min-h-ui-action` / `p-ui-panel` /
      // `text-ui-font`。语义明确——`text-ui-font` 只出字号不出颜色（对比 `text-base`
      // 会附带 color:var(--base)）。不改默认 fontSize / spacing，不缩小正文字号。
      fontSize: {
        "ui-font": ["var(--ui-font)", { lineHeight: "1.25rem" }],
      },
      spacing: {
        "ui-control": "var(--ui-control-h)",
        "ui-action": "var(--ui-action-h)",
        "ui-panel": "var(--ui-panel-pad)",
        "ui-touch": "var(--ui-touch-target)",
      },
      minHeight: {
        "ui-control": "var(--ui-control-h)",
        "ui-action": "var(--ui-action-h)",
        "ui-touch": "var(--ui-touch-target)",
      },
      minWidth: {
        "ui-action": "var(--ui-action-h)",
        "ui-touch": "var(--ui-touch-target)",
      },
    },
  },
  plugins: [
    // 应用主题由 html.light 类切换（localStorage，不看 prefers-color-scheme）。`dark:` 变体
    // 跟系统外观走：系统浅色 + 应用暗色主题时落空（暗底上 red-600 3.8:1、amber-800 2.6:1，
    // 2026-12-19 P05 显示矩阵实测）。`night:` = 应用暗色主题（html 无 .light），与
    // globals.css 的 html.light 规则同口径。
    ({ addVariant }) => {
      addVariant("night", "&:where(html:not(.light) *)");
    },
  ],
};

export default config;
