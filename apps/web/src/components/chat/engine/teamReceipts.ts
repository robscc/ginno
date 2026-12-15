import type { ChatMsg } from "../streamCore";

export type Delivery = NonNullable<ChatMsg["teamDelivery"]>;
const rank = { delivered: 0, stalled: 1, failed: 2 };

/** WS 和 history 共用。按实例区分同名成员，保留最严重回执作为兼容摘要。 */
export function applyTeamReceipts(row: ChatMsg, incoming: Delivery[]): ChatMsg {
  const deliveries = [...(row.teamDeliveries ?? (row.teamDelivery ? [row.teamDelivery] : []))];
  for (const d of incoming) {
    const index = deliveries.findIndex((r) => r.agentId === d.agentId &&
      (r.instanceId && d.instanceId ? r.instanceId === d.instanceId :
        !!d.agentId || r.memberSessionId === d.memberSessionId));
    if (index < 0) deliveries.push(d);
    else if (deliveries[index].reason === "unconfirmed" || rank[d.receipt] >= rank[deliveries[index].receipt]) {
      deliveries[index] = d;
    }
  }
  if (!deliveries.length) return row;
  const worst = deliveries.reduce((a, b) => rank[a.receipt] > rank[b.receipt] ? a : b);
  const failed = new Map(deliveries.flatMap((r) =>
    r.receipt === "failed" && r.agentId ? [[r.agentId, r.displayName || r.agentId] as const] : []));
  const payload = row.sendPayload;
  return {
    ...row, teamDeliveries: deliveries, teamDelivery: worst,
    status: worst.receipt === "failed" ? "failed" : undefined,
    failReason: worst.receipt === "failed" ? worst.error || worst.reason || "delivery failed" : undefined,
    sendPayload: payload && failed.size ? {
      ...payload,
      mentions: [
        ...payload.mentions.filter((m) => m.kind !== "agent"),
        ...Array.from(failed, ([id, label]) => ({ kind: "agent" as const, id, label })),
      ],
    } : worst.receipt === "failed" ? undefined : payload,
  };
}
