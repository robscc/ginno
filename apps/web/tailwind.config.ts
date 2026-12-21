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
      // 中文界面统一走系统 UI 字体 + 苹方：Inter 与 PingFang 的字面高度不一致，
      // 中英混排时行内上下跳动（2026-12-22 字体方案）。Inter 仍是设置里的可选偏好。
      fontFamily: {
        sans: ["-apple-system", "BlinkMacSystemFont", "PingFang SC", "system-ui", "sans-serif"],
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
        // 统一字号阶梯（2026-12-22 字体方案）：五档语义，rem 表达，随三档根字号
        // （14/16/18px）整体缩放。同屏只用其中几档，避免 10/11/12/12.5/13 并存。
        //   label 10/14  状态、徽标、计数、极小提示
        //   meta  11/16  时间、模型、路径、辅助说明
        //   body  13/20  正文、列表主文本、输入框、控件
        //   title 15/22  区域 / 会话标题
        //   page  18/26  页面标题（同屏只一个）
        label: ["0.625rem", { lineHeight: "0.875rem" }],
        meta: ["0.6875rem", { lineHeight: "1rem" }],
        body: ["0.8125rem", { lineHeight: "1.25rem" }],
        title: ["0.9375rem", { lineHeight: "1.375rem" }],
        page: ["1.125rem", { lineHeight: "1.625rem" }],
        // 既有 `text-[Npx]` 调用点（约 1500 处）折叠到上面的五档，不逐个改源码。
        // 键用 `"[Npx]"` 形式才会生成 `.text-\[Npx\]` 选择器（Tailwind 任意值键名
        // 约定；裸 `"11px"` 键不生成任何东西——2026-12-22 实测）。只输出字号与
        // 默认行高、不碰颜色；源码里写在 text 类之后的显式 `leading-*` 仍按 CSS
        // 顺序覆盖行高。分档：≤10.5 label｜11–12 meta｜12.5–13.5 body｜15 title。
        "[10px]": ["0.625rem", { lineHeight: "0.875rem" }],
        "[10.5px]": ["0.625rem", { lineHeight: "0.875rem" }],
        "[11px]": ["0.6875rem", { lineHeight: "1rem" }],
        "[11.5px]": ["0.6875rem", { lineHeight: "1rem" }],
        "[12px]": ["0.6875rem", { lineHeight: "1rem" }],
        "[12.5px]": ["0.8125rem", { lineHeight: "1.25rem" }],
        "[13px]": ["0.8125rem", { lineHeight: "1.25rem" }],
        "[13.5px]": ["0.8125rem", { lineHeight: "1.25rem" }],
        "[15px]": ["0.9375rem", { lineHeight: "1.375rem" }],
        // Tailwind 默认档位对齐到同一阶梯：`text-xs`（1226 处，全部是辅助信息）并入
        // meta 档，与 `text-[11px]` 同为 11/16，不再出现 12px 与 11px 并存的两种
        // 「小字」。`text-sm` 保持 14/20：对话正文规范是 14px（ui-style.md），不缩。
        xs: ["0.6875rem", { lineHeight: "1rem" }],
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
