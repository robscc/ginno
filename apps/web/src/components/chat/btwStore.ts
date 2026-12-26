// 运行中侧问（docs/design/side-question-design.md §6 持久化口径）——按会话存的
// 侧问卡片状态。模块级 store + useSyncExternalStore：engine 的 WS 分发在组件树
// 之外推送（范式同 mod/paneBus），输入框（侧问模式）与 BtwDock 都从这里读。
//
// 刻意与消息 store（ChatMsg[]）分离：侧问不进 transcript、不进 history、不进
// 发送队列。v1 只活在本次界面会话的内存里——刷新 / 重连对账后消失（已知限制，
// 见设计文档 §6）。卡片不是 turn：这里没有任何 busy / live / steer 状态。

import { useSyncExternalStore } from "react";

export type BtwCardStatus = "running" | "completed" | "stopped" | "error";

export interface BtwToolRow {
  id: string;
  name: string;
  status: "running" | "done" | "blocked" | "error";
}

/** 服务端拒绝原因（btw.end{status:"rejected"} 的落地文案来源）。 */
export interface BtwNote {
  i18nKey?: string;
  message?: string;
  params?: Record<string, string | number>;
}

export interface BtwCard {
  btwId: string;
  question: string;
  status: BtwCardStatus;
  answer: string;
  tools: BtwToolRow[];
  note?: BtwNote;
}

/** 每会话保留的已结束卡片数——旧的让位，运行中的永不淘汰。 */
export const BTW_MAX_KEPT = 6;

let cards: Record<string, BtwCard[]> = {};
const listeners = new Set<() => void>();

function emit() {
  for (const fn of listeners) fn();
}

export function subscribeBtw(fn: () => void): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

/** 测试用：清空全部会话的卡片。 */
export function resetBtwStore() {
  cards = {};
  emit();
}

/** 稳定引用：未变化的会话返回同一数组（useSyncExternalStore 的 snapshot 契约）。 */
export function btwCards(sid: string | null | undefined): BtwCard[] {
  return (sid && cards[sid]) || EMPTY;
}
const EMPTY: BtwCard[] = [];

/** 进行中的侧问（每会话同时最多一个）；null = 没有侧问在跑。 */
export function btwActive(sid: string | null | undefined): BtwCard | null {
  return btwCards(sid).find((c) => c.status === "running") ?? null;
}

export function useBtwCards(sid: string | null | undefined): BtwCard[] {
  return useSyncExternalStore(
    subscribeBtw,
    () => btwCards(sid),
    () => btwCards(sid),
  );
}

function update(sid: string, next: BtwCard[]) {
  cards = { ...cards, [sid]: next };
  emit();
}

const str = (v: unknown): string => (typeof v === "string" ? v : "");

/** btw.start（或本地的乐观起始）：同一 btw_id 幂等——本地先起卡、服务端
 * 回执后合并不出第二张。 */
export function btwStart(sid: string, ev: { btw_id?: unknown; question?: unknown; main_turn_id?: unknown }) {
  const btwId = str(ev.btw_id);
  if (!btwId) return;
  const list = btwCards(sid);
  if (list.some((c) => c.btwId === btwId)) return;
  const running: BtwCard = {
    btwId,
    question: str(ev.question),
    status: "running",
    answer: "",
    tools: [],
  };
  update(sid, [running, ...list.filter((c) => c.status !== "running")]);
}

export function btwDelta(sid: string, ev: { btw_id?: unknown; content?: unknown }) {
  const text = str(ev.content);
  if (!text) return;
  mapCard(sid, str(ev.btw_id), (c) => ({ ...c, answer: c.answer + text }));
}

export function btwTool(
  sid: string,
  ev: { btw_id?: unknown; id?: unknown; name?: unknown; status?: unknown },
) {
  const callId = str(ev.id);
  const status = ev.status as BtwToolRow["status"];
  if (!callId || !status) return;
  mapCard(sid, str(ev.btw_id), (c) => {
    const rest = c.tools.filter((t) => t.id !== callId);
    return { ...c, tools: [...rest, { id: callId, name: str(ev.name), status }] };
  });
}

export type BtwEndResult = "rejected" | "ended" | "ignored";

/** btw.end。rejected：撤掉乐观起始的卡片并把原因带回给调用方提示；
 * 其余终态只定格卡片。未知 id（刷新后服务端还在跑）忽略。 */
export function btwEnd(
  sid: string,
  ev: { btw_id?: unknown; status?: unknown; message?: unknown; i18n_key?: unknown; params?: unknown },
): BtwEndResult {
  const btwId = str(ev.btw_id);
  if (!btwId) return "ignored";
  const list = btwCards(sid);
  const card = list.find((c) => c.btwId === btwId);
  const status = str(ev.status) as BtwCardStatus | "rejected" | "";
  const note: BtwNote | undefined =
    typeof ev.i18n_key === "string" || typeof ev.message === "string"
      ? {
          i18nKey: str(ev.i18n_key) || undefined,
          message: str(ev.message) || undefined,
          params: (ev.params as Record<string, string | number>) ?? undefined,
        }
      : undefined;
  if (status === "rejected") {
    if (!card) return "rejected";
    if (card.status !== "running") return "ignored";
    update(sid, list.filter((c) => c.btwId !== btwId));
    return "rejected";
  }
  if (!card || card.status !== "running") return "ignored";
  const next: BtwCard = { ...card, status: (status || "error") as BtwCardStatus, note };
  const others = list.filter((c) => c.btwId !== btwId);
  // 运行中的排最前；已结束的按新→旧截断到 BTW_MAX_KEPT。
  const finished = [next, ...others].filter((c) => c.status !== "running").slice(0, BTW_MAX_KEPT);
  update(sid, [...[next, ...others].filter((c) => c.status === "running"), ...finished]);
  return "ended";
}

export function btwDismiss(sid: string, btwId: string) {
  const list = btwCards(sid);
  if (!list.some((c) => c.btwId === btwId)) return;
  update(sid, list.filter((c) => c.btwId !== btwId));
}

/** 会话被删除 / 彻底离开时调用。 */
export function btwClearSession(sid: string) {
  if (!cards[sid]) return;
  const rest = { ...cards };
  delete rest[sid];
  cards = rest;
  emit();
}

function mapCard(sid: string, btwId: string, fn: (c: BtwCard) => BtwCard) {
  const list = btwCards(sid);
  const at = list.findIndex((c) => c.btwId === btwId);
  if (at < 0 || list[at].status !== "running") return;
  update(sid, list.map((c, i) => (i === at ? fn(c) : c)));
}
