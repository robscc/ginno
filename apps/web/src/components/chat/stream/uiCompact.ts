// 紧凑桌面（docs/design/ui-style.md「尺寸与排版」）聊天域共用的尺寸类。
//
// 规范里的四个 CSS 变量由全局主题提供；450857cc 尚未定义，故一律带回退值，
// 全局接入后自动跟随。控件高度是单行基准：鼠标环境 28px 视觉高度，触控
// （pointer: coarse）落到 44px 触控目标——视觉紧凑与可点中分开处理。

/** 小工具的单行高度（图标按钮与带文字的 chip 共用，同一行才对齐）。 */
export const ACTION_H =
  "h-[length:var(--ui-action-h,28px)] [@media(pointer:coarse)]:h-11";

/** 输入区图标按钮：28px 视觉高度与宽度，触控 44px。 */
export const ACTION_BTN = `flex ${ACTION_H} w-[length:var(--ui-action-h,28px)] shrink-0 items-center justify-center rounded-lg [@media(pointer:coarse)]:w-11`;

/** 单行表单类控件（输入外框内的一行工具栏）的高度。 */
export const CONTROL_H = "h-[length:var(--ui-control-h,32px)]";

/** 发送 / 停止共用的固定位：两者互换时外框位置与尺寸不变。 */
export const SEND_SLOT = "flex shrink-0 items-center justify-center";

/** 窄容器阈值（输入框自身宽度，非视口）：低于它把低频项收进「更多」。
 *  实测（1280×820，右栏 380 打开时输入框 544px）：全部常驻项（附件 / 斜杠 /
 *  连接点 / 模型 / 语音 / 发送）约 400px，运行中再加侧问与停止约 485px，544
 *  仍放得下；1100 宽时输入框只剩 396px 才需要收。 */

export const COMPOSER_NARROW_PX = 460;

/** 容器宽度判定（纯函数，便于单测）：低于阈值即收起低频项。 */
export function isNarrowWidth(width: number, px: number = COMPOSER_NARROW_PX): boolean {
  return width < px;
}
