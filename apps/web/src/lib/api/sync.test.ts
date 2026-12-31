/**
 * api/sync.ts（设备与同步客户端）单元测试。
 *
 * 桩 globalThis.fetch，不 mock ./core。钉住：
 *  - 每个函数的路径、方法与请求体（后端按这些字段分发，写错就是静默失效）；
 *  - 错误体 {ok:false,error,detail} 必须抛出带 code 的 Error——界面靠 code 选文案；
 *  - HTTP 错误且响应体不是错误文档时，用状态码兜底；
 *  - 列表接口缺字段时回落空数组（旧 sidecar / 坏响应不能让页面崩）。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));

import {
  acceptSyncOffer,
  getSyncAddress,
  getSyncStatus,
  joinSyncPair,
  listSyncInbox,
  listSyncSessions,
  rejectSyncOffer,
  sendSyncSession,
  setSyncAutoAccept,
  setSyncAutoSend,
  setSyncListener,
  startSyncPairInvite,
  unpairSyncDevice,
} from "./sync";

const API = "http://127.0.0.1:8787/api";

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function reply(body: unknown, status = 200) {
  fetchMock.mockResolvedValue({ ok: status >= 200 && status < 300, status, json: async () => body });
}

function lastCall() {
  const [url, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1] as [string, RequestInit];
  return { url, method: init.method, body: init.body ? JSON.parse(String(init.body)) : null };
}

async function expectError(promise: Promise<unknown>, code: string, message: string) {
  const err = await promise.catch((e: unknown) => e);
  expect(err).toBeInstanceOf(Error);
  expect((err as Error & { code?: string }).code).toBe(code);
  expect((err as Error).message).toBe(message);
}

describe("reads", () => {
  it("status / sessions / inbox are plain GETs under /api/sync", async () => {
    reply({ ok: true, home_tag: "h", device: { name: "mac", device_id: "d" }, peers: [] });
    expect((await getSyncStatus()).device.name).toBe("mac");
    expect(lastCall().url).toBe(`${API}/sync/status`);
    expect(lastCall().method).toBeUndefined();

    reply({ ok: true, sessions: [{ id: "s1", title: "t" }] });
    expect(await listSyncSessions()).toEqual([{ id: "s1", title: "t" }]);
    expect(lastCall().url).toBe(`${API}/sync/sessions`);

    reply({ ok: true, offers: [{ offer_id: "o1", state: "pending" }] });
    expect((await listSyncInbox())[0].offer_id).toBe("o1");
    expect(lastCall().url).toBe(`${API}/sync/inbox`);

    reply({ ok: true, tailscale_ip: "100.64.0.5" });
    expect((await getSyncAddress()).tailscale_ip).toBe("100.64.0.5");
    expect(lastCall().url).toBe(`${API}/sync/address`);
    expect(lastCall().method).toBeUndefined();
  });

  it("a list that is missing from the response degrades to empty, it does not throw", async () => {
    reply({ ok: true });
    expect(await listSyncSessions()).toEqual([]);
    expect(await listSyncInbox()).toEqual([]);
  });

  it("the corrupt-settings marker is still surfaced as an error (not shown as a status)", async () => {
    reply({ ok: false, error: "settings_corrupt_degraded" }, 503);
    await expect(getSyncStatus()).rejects.toThrow(/settings corrupt/);
  });
});

describe("writes", () => {
  it("listener / auto-accept / unpair send the exact body the runtime dispatches on", async () => {
    reply({ ok: true, ip: "100.64.0.2", port: 18789 });
    expect(await setSyncListener(true)).toMatchObject({ ok: true, ip: "100.64.0.2" });
    expect(lastCall()).toMatchObject({ url: `${API}/sync/listener`, method: "POST", body: { enabled: true } });

    reply({ ok: true, auto_accept: true });
    await setSyncAutoAccept(true);
    expect(lastCall()).toMatchObject({ url: `${API}/sync/auto-accept`, body: { enabled: true } });

    reply({ ok: true, removed: false });
    expect(await unpairSyncDevice("nope")).toEqual({ ok: true, removed: false });
    expect(lastCall()).toMatchObject({ url: `${API}/sync/unpair`, body: { device_id: "nope" } });
  });

  it("inbox actions address one offer and never carry a body field", async () => {
    reply({ ok: true, state: "accepted", result: { session_id: "s9", messages: 4, updated: false } });
    const r = await acceptSyncOffer("abc123");
    expect(r.state).toBe("accepted");
    expect(lastCall()).toMatchObject({ url: `${API}/sync/inbox/abc123/accept`, method: "POST" });

    reply({ ok: true, state: "rejected" });
    expect(await rejectSyncOffer("abc123")).toEqual({ ok: true, state: "rejected" });
    expect(lastCall().url).toBe(`${API}/sync/inbox/abc123/reject`);
  });

  it("pairing: invite posts nothing, join posts the trimmed code", async () => {
    reply({ ok: true, pairing: { active: true, code: "CODE", expires_in_s: 300 } });
    expect((await startSyncPairInvite()).pairing.code).toBe("CODE");
    expect(lastCall()).toMatchObject({ url: `${API}/sync/pair/invite`, method: "POST" });

    reply({ ok: true, peer: { device_id: "d2", name: "linux" } });
    await joinSyncPair("  CODE\n");
    expect(lastCall()).toMatchObject({ url: `${API}/sync/pair/join`, body: { code: "CODE" } });
  });

  it("send passes the session, the target and the follow flag", async () => {
    reply({ ok: true, offer_id: "o", state: "pending" });
    const r = await sendSyncSession("s1", "linux", true);
    expect(r.state).toBe("pending");
    expect(lastCall()).toMatchObject({
      url: `${API}/sync/send`,
      body: { session_id: "s1", to: "linux", follow: true },
    });
    await sendSyncSession("s1", "linux", false);
    expect((lastCall().body as { follow: boolean }).follow).toBe(false);
  });

  it("a mirror is always a follow, and says so in its own field", async () => {
    reply({ ok: true, offer_id: "o", state: "accepted", result: { session_id: "s", messages: 2, updated: false, readonly: true } });
    const r = await sendSyncSession("s1", "linux", false, true);
    expect(r.result?.readonly).toBe(true);
    expect(lastCall().body).toEqual({ session_id: "s1", to: "linux", follow: true, mirror: true, handoff: false, auto: false, files: false });
    await sendSyncSession("s1", "linux", true, false);
    expect((lastCall().body as { mirror: boolean; handoff?: boolean; auto?: boolean }).auto).toBe(false);
  });

  it("an automatic send carries the switch, and the switch can be turned on and off on its own", async () => {
    reply({ ok: true, offer_id: "o", state: "accepted", auto: true });
    expect((await sendSyncSession("s1", "linux", false, true, false, true)).auto).toBe(true);
    expect(lastCall().body).toEqual({ session_id: "s1", to: "linux", follow: true, mirror: true, handoff: false, auto: true, files: false });

    reply({ ok: true, session_id: "s1", auto: true, to: "linux" });
    expect((await setSyncAutoSend("s1", "d-linux", "mirror")).to).toBe("linux");
    expect(lastCall().body).toEqual({ session_id: "s1", to_device_id: "d-linux", access: "mirror", files: false });

    reply({ ok: true, session_id: "s1", auto: false, removed: false });
    expect((await setSyncAutoSend("s1", "", "follow", true)).removed).toBe(false);
    expect(lastCall().body).toEqual({ session_id: "s1", off: true });
  });

  it("attachments travel only when asked for, and say what was skipped", async () => {
    reply({ ok: true, offer_id: "o", state: "accepted",
           files: { pushed: 2, failed: [], skipped: [{ path: "big.bin", reason: "too_large" }] } });
    const r = await sendSyncSession("s1", "linux", true, true, false, false, true);
    expect(r.files?.pushed).toBe(2);
    expect(lastCall().body).toMatchObject({ files: true });

    reply({ ok: true, session_id: "s1", auto: true, to: "linux", files: true });
    expect((await setSyncAutoSend("s1", "d-linux", "follow", false, true)).files).toBe(true);
    expect(lastCall().body).toEqual({ session_id: "s1", to_device_id: "d-linux", access: "follow", files: true });
  });

  it("a handoff is a follow that hands the conversation over, and reports what it meant for us", async () => {
    reply({ ok: true, offer_id: "o", state: "accepted", handed_off: true, holder: "linux", demoted: [] });
    const r = await sendSyncSession("s1", "linux", false, false, true);
    expect(r.handed_off).toBe(true);
    expect(lastCall().body).toEqual({ session_id: "s1", to: "linux", follow: true, mirror: false, handoff: true, auto: false, files: false });
  });
});

describe("errors", () => {
  it("the runtime's error document becomes an Error carrying its code", async () => {
    reply({ ok: false, error: "NO_TAILSCALE", detail: "没有找到 Tailscale 地址" }, 400);
    await expectError(setSyncListener(true), "NO_TAILSCALE", "没有找到 Tailscale 地址");
  });

  it("ok:false on a 200 is still a failure, and a bare HTTP error falls back to the status", async () => {
    reply({ ok: false, error: "UNKNOWN_PEER", detail: "没有配对过" });
    await expectError(sendSyncSession("s", "x", false), "UNKNOWN_PEER", "没有配对过");

    reply({ detail: "Not Found" }, 404);
    await expectError(acceptSyncOffer("zzz"), "HTTP_404", "Not Found");

    reply({ ok: false }, 500);
    await expectError(unpairSyncDevice("d"), "HTTP_500", "HTTP 500");
  });

  it("a thrown network error propagates as-is (the page shows it verbatim)", async () => {
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(getSyncStatus()).rejects.toThrow("Failed to fetch");
  });
});
