// background 源读取器（2026-12 拆分后）。
//
// service worker 入口是 src/background.js，其余实现经 importScripts 按序加载
// bg_relay.js / bg_bridge.js / bg_tools.js（三者与入口共享同一全局作用域）。
// 测试要拿到"完整源码"做 vm 求值或函数提取，就得按同样的顺序拼接——
// 入口里的 importScripts(...) 与结尾的 connectRelay() 去掉（vm 里没有
// importScripts，测试也自带 transport）。
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "src");

export const BG_PARTS = ["background.js", "bg_relay.js", "bg_bridge.js", "bg_tools.js"];

export function readBackgroundSource() {
  const entry = readFileSync(join(SRC, "background.js"), "utf8")
    .replace(/^importScripts\([\s\S]*?\);\s*$/m, "")
    .replace(/\nconnectRelay\(\);\s*$/, "\n");
  return [entry, ...BG_PARTS.slice(1).map((n) => readFileSync(join(SRC, n), "utf8"))]
    .join("\n");
}
