/**
 * 跨设备会话同步的客户端（/api/sync，桌面 runtime 内置；命令行 `ginno sync` 共用）。
 *
 * 契约见 packages/runtime/src/ginno_runtime/api/sync.py。对远端暴露的是另一套
 * mTLS 监听，这里全部是本机 8787 上的接口。
 */

import { BASE, H, json } from "./core";

export interface SyncDevice {
  name: string;
  device_id: string;
  fingerprint?: string;
}

export interface SyncPeer {
  device_id: string;
  name: string;
  ip: string;
  port: number;
}

export interface SyncOffer {
  offer_id: string;
  from_device: string;
  from_name: string;
  title: string;
  received_at: number;
  state: "pending" | "accepted" | "rejected";
  result?: SyncImportResult | null;
}

/** 导入时本机怎么定模型的。matched=null 表示沿用了已有会话的模型（跟进）。 */
export interface SyncModelReport {
  matched: boolean | null;
  via?: "origin" | "last";
  unchanged?: boolean;
  source?: { provider?: string; model?: string };
  local_default?: { provider?: string; model?: string; enabled?: boolean };
}

export interface SyncImportResult {
  session_id: string;
  messages: number;
  updated: boolean;
  /** 只读镜像：对话在来源设备上执行，这台设备不能在里面发起回合。 */
  readonly?: boolean;
  model?: SyncModelReport;
}

export interface SyncPairing {
  active: boolean;
  code: string;
  result?: SyncDevice | null;
  error?: string | null;
  expires_in_s: number;
}

export interface SyncStatus {
  ok: boolean;
  home_tag: string;
  device: SyncDevice;
  listening: boolean;
  ip: string | null;
  port: number | null;
  /** 监听中时是实际绑定地址；未监听时为 null（/status 不再探测 Tailscale）。 */
  tailscale_ip: string | null;
  auto_start: boolean;
  auto_accept: boolean;
  peers: SyncPeer[];
  inbox: { pending: number; total: number };
  pairing: SyncPairing;
  error?: string | null;
}

export interface SyncAddress {
  ok: boolean;
  tailscale_ip: string | null;
}

export interface SyncSessionRow {
  id: string;
  title: string;
  project?: string;
  updated_at?: number | null;
  /** 这个会话每回合结束后自动同步给哪台设备（没开则没有）。 */
  auto_to?: string | null;
  auto_access?: string | null;
  /** 自动同步时是否连同上传附件。 */
  auto_files?: boolean | null;
}

async function post<T>(path: string, body: unknown): Promise<T> {
  const r = await fetch(`${BASE}${path}`, { method: "POST", headers: H, body: JSON.stringify(body) });
  const data = (await r.json()) as T & { ok?: boolean; error?: string; detail?: string };
  if (!r.ok || data.ok === false) {
    // 后端的错误统一成 {ok:false, error:<码>, detail:<说明>}；码给文案选 key，说明兜底。
    const err = new Error(data.detail || data.error || `HTTP ${r.status}`) as Error & {
      code?: string;
    };
    err.code = data.error || `HTTP_${r.status}`;
    throw err;
  }
  return data;
}

export async function getSyncStatus(): Promise<SyncStatus> {
  return json<SyncStatus>(`${BASE}/sync/status`, { headers: H });
}

/** 按需探测本机 Tailscale 地址（单独接口，/status 不依赖它）。 */
export async function getSyncAddress(): Promise<SyncAddress> {
  return json<SyncAddress>(`${BASE}/sync/address`, { headers: H });
}

export async function listSyncSessions(): Promise<SyncSessionRow[]> {
  const r = await json<{ sessions?: SyncSessionRow[] }>(`${BASE}/sync/sessions`, { headers: H });
  return r.sessions ?? [];
}

export async function listSyncInbox(): Promise<SyncOffer[]> {
  const r = await json<{ offers?: SyncOffer[] }>(`${BASE}/sync/inbox`, { headers: H });
  return r.offers ?? [];
}

export function setSyncListener(enabled: boolean) {
  return post<{ ok: boolean; ip?: string; port?: number }>(`/sync/listener`, { enabled });
}

export function setSyncAutoAccept(enabled: boolean) {
  return post<{ ok: boolean; auto_accept: boolean }>(`/sync/auto-accept`, { enabled });
}

export function acceptSyncOffer(offerId: string) {
  return post<{ ok: boolean; state: string; result?: SyncImportResult | null }>(
    `/sync/inbox/${encodeURIComponent(offerId)}/accept`,
    {},
  );
}

export function rejectSyncOffer(offerId: string) {
  return post<{ ok: boolean; state: string }>(`/sync/inbox/${encodeURIComponent(offerId)}/reject`, {});
}

export function unpairSyncDevice(deviceId: string) {
  /** removed=false：本机本来就没有这台设备（不是错误）。 */
  return post<{ ok: boolean; removed: boolean }>(`/sync/unpair`, { device_id: deviceId });
}

export function startSyncPairInvite() {
  return post<{ ok: boolean; pairing: SyncPairing }>(`/sync/pair/invite`, {});
}

export function joinSyncPair(code: string) {
  return post<{ ok: boolean; peer: SyncPeer }>(`/sync/pair/join`, { code: code.trim() });
}

export interface SyncSendResult {
  ok: boolean;
  offer_id: string;
  state: "pending" | "accepted" | "rejected";
  result?: SyncImportResult | null;
  /** 交接被对方接受：从现在起对方执行这段对话，这台设备上的会话变为只读。 */
  handed_off?: boolean;
  holder?: string;
  /** 本次通信中在本机被降为只读的会话（对账结果）。 */
  demoted?: { lineage: string; session: string; holder: string }[];
  /** 这次发送同时打开了「回合结束后自动同步」。 */
  auto?: boolean;
  /** 上传附件的传输结果；skipped 是因超限或不是普通文件而没带的。 */
  files?: { pushed: number; failed: { path: string; reason: string }[]; skipped?: { path: string; reason: string }[] };
}

/**
 * mirror=true：对方得到（或更新）一份只读副本。
 * handoff=true：对方接受后由对方执行，这台设备上的会话变为只读。
 * 两者都隐含 follow（同一份副本跟着走，不新建）。
 */
export function sendSyncSession(
  sessionId: string,
  to: string,
  follow: boolean,
  mirror = false,
  handoff = false,
  auto = false,
  files = false,
) {
  return post<SyncSendResult>(`/sync/send`, {
    session_id: sessionId,
    to,
    follow: mirror || handoff ? true : follow,
    mirror,
    handoff,
    auto,
    files,
  });
}

/**
 * 「回合结束后自动同步」的开关。off=true 只需 session_id。
 * 返回 removed=false 表示本来就没开。
 */
export function setSyncAutoSend(
  sessionId: string,
  toDeviceId: string,
  access: "follow" | "mirror",
  off = false,
  files = false,
) {
  return post<{ ok: boolean; session_id: string; auto: boolean; removed?: boolean; to?: string; files?: boolean }>(
    `/sync/auto-send`,
    off
      ? { session_id: sessionId, off: true }
      : { session_id: sessionId, to_device_id: toDeviceId, access, files },
  );
}
