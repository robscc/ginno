/**
 * 设备与同步的结果 → 文案 key 与参数（纯函数，便于单测）。
 *
 * 后端的回执是结构化的（见 lib/api/sync.ts）；界面只负责把它翻成一句人话，
 * 不在 JSX 里散落判断。
 */

import type { SyncImportResult, SyncSendResult } from "@/lib/api/sync";

export type SyncNotice =
  | { key: "sent" }
  | { key: "pending" }
  | { key: "updated"; count: number }
  | { key: "imported"; count: number }
  | { key: "fallback"; source: string; local: string }
  | { key: "fallbackDisabled"; source: string; local: string }
  | { key: "none" };

function label(p?: { provider?: string; model?: string }): string {
  const provider = p?.provider || "";
  const name = p?.model || "";
  // "连接/模型"；只有其一（例如默认连接还没选模型）就只显示那一个。
  return provider && name ? `${provider}/${name}` : name || provider;
}

/** 发送/导入回执之上附加的展示状态：对方那份是只读镜像。 */
export type WithMirror = { mirror?: boolean };

/** 一条导入回执该怎么说。模型回退永远要说出来，连接没启用要追加提醒。 */
export function importNotice(result?: SyncImportResult | null): SyncNotice {
  if (!result) return { key: "none" };
  const model = result.model;
  if (result.updated) return { key: "updated", count: result.messages };
  if (model && model.matched === false) {
    const source = label(model.source);
    const local = label(model.local_default);
    return model.local_default?.enabled === false
      ? { key: "fallbackDisabled", source, local }
      : { key: "fallback", source, local };
  }
  return { key: "imported", count: result.messages };
}

/** 一次发送的结果：对方已导入 / 对方待接受 / 对方已有副本并已更新。 */
export function sendNotice(sent: SyncSendResult): SyncNotice {
  if (sent.state === "accepted") {
    const r = sent.result;
    if (r?.updated) return { key: "updated", count: r.messages };
    if (r) return { key: "imported", count: r.messages };
  }
  return sent.state === "pending" ? { key: "pending" } : { key: "none" };
}

/** 错误码 → 文案 key。没登记的码用通用提示，并把原始说明带给用户。 */
export function errorKey(code?: string): "noTailscale" | "busy" | "unpaired" | "generic" {
  if (code === "NO_TAILSCALE") return "noTailscale";
  if (code === "BUSY") return "busy";
  if (code === "UNKNOWN_PEER" || code === "UNPAIRED") return "unpaired";
  return "generic";
}
