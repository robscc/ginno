"use client";

/** 设置 › 数据 › 设备与同步：通过 Tailscale 把会话发到另一台机器并继续聊。
 *
 *  后端：packages/runtime/src/ginno_runtime/api/sync.py（本机 8787）；对远端
 *  暴露的是 session_sync 自己的 mTLS 监听。界面只做四件事：启停监听、配对、
 *  处理收件箱、把某个会话发给某台设备。文案 key 由 syncNotice.ts 的纯函数
 *  决定，JSX 里不散落判断。页面按需加载，不轮询（配对进行中除外）。 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useId } from "react";
import { MonitorSmartphone } from "lucide-react";
import * as api from "@/lib/api/sync";
import { copyText } from "@/lib/errorReport";
import {
  SettingsCard,
  SettingsGroup,
  SettingsRow,
  SettingsSwitchRow,
} from "./GeneralSettingsLayout";
import { errorKey, importNotice, sendNotice, type SyncNotice, type WithMirror } from "./syncNotice";

const PAIR_POLL_MS = 2000;

export function DeviceSyncSettings() {
  const t = useTranslations("settings.devices");
  const [status, setStatus] = useState<api.SyncStatus | null>(null);
  /** Tailscale 地址单独探测；undefined = 还在探测，null = 本机没有。 */
  const [tailscaleIp, setTailscaleIp] = useState<string | null | undefined>(undefined);
  const [sessions, setSessions] = useState<api.SyncSessionRow[]>([]);
  const [inbox, setInbox] = useState<api.SyncOffer[]>([]);
  const [notice, setNotice] = useState<(SyncNotice & WithMirror) | null>(null);
  const [error, setError] = useState<{ key: ReturnType<typeof errorKey>; detail: string } | null>(null);
  const [busy, setBusy] = useState<string>("");
  const [joinCode, setJoinCode] = useState("");
  const [sessionId, setSessionId] = useState("");
  const [peerId, setPeerId] = useState("");
  const [copied, setCopied] = useState(false);
  /** 一句话的交接结果（「已交给 X」/「等对方接受」）：与导入回执是两种话。 */
  const [handoffNote, setHandoffNote] = useState<string | null>(null);
  /** 这次（以及之后的每次）发送之后，每回合结束都自动同步给对方。 */
  const [autoOn, setAutoOn] = useState(false);
  /** 连同这个会话的上传附件（只有 uploads 目录，有大小上限）。 */
  const [filesOn, setFilesOn] = useState(false);
  const [filesNote, setFilesNote] = useState<string | null>(null);
  const joinId = useId();
  const sessionSelId = useId();
  const peerSelId = useId();
  const noticeRef = useRef<HTMLParagraphElement>(null);
  const alive = useRef(true);

  const load = useCallback(async () => {
    try {
      const [s, rows, offers] = await Promise.all([
        api.getSyncStatus(),
        api.listSyncSessions(),
        api.listSyncInbox(),
      ]);
      if (!alive.current) return;
      setStatus(s);
      setSessions(rows);
      setInbox(offers);
      setError(s.error ? { key: "generic", detail: s.error } : null);
    } catch {
      /* 旧 sidecar 没有这些接口：页面保持空白态，不弹错 */
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    void load();
    return () => {
      alive.current = false;
    };
  }, [load]);

  // /status 不再探测 Tailscale：地址走单独接口，探测期间不把整页卡住。
  useEffect(() => {
    let cancelled = false;
    api
      .getSyncAddress()
      .then((r) => {
        if (!cancelled) setTailscaleIp(r.tailscale_ip ?? null);
      })
      .catch(() => {
        if (!cancelled) setTailscaleIp(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // 配对进行中才轮询；结束后停。
  const pairing = status?.pairing?.active ?? false;
  useEffect(() => {
    if (!pairing) return;
    const timer = window.setInterval(() => void load(), PAIR_POLL_MS);
    return () => window.clearInterval(timer);
  }, [pairing, load]);

  // 结果提示变化时读给屏幕阅读器（不抢焦点）。
  useEffect(() => {
    if (notice && noticeRef.current) noticeRef.current.textContent = text(notice);
  }); // eslint-disable-line react-hooks/exhaustive-deps -- 读的是渲染后的同一句话

  function text(n: SyncNotice & WithMirror): string {
    const base = baseText(n);
    // "mirror" is extra presentation state on top of a notice, not a new outcome.
    return "mirror" in n && n.mirror ? `${base}${t("noticeMirrorSuffix")}` : base;
  }

  function baseText(n: SyncNotice): string {
    switch (n.key) {
      case "sent":
        return t("noticeSent");
      case "pending":
        return t("noticePending");
      case "updated":
        return t("noticeUpdated", { count: n.count });
      case "imported":
        return t("noticeImported", { count: n.count });
      case "fallback":
        return t("noticeFallback", { source: n.source, local: n.local });
      case "fallbackDisabled":
        return t("noticeFallbackDisabled", { source: n.source, local: n.local });
      default:
        return "";
    }
  }

  function fail(e: unknown, fallbackKey: "generic" = "generic") {
    const err = e as { code?: string; message?: string };
    const key = errorKey(err?.code) === "generic" ? fallbackKey : errorKey(err?.code);
    setError({ key, detail: err?.message || "" });
  }

  async function run(id: string, fn: () => Promise<void>) {
    setBusy(id);
    setError(null);
    setNotice(null);
    setHandoffNote(null);
    setFilesNote(null);
    try {
      await fn();
    } catch (e) {
      fail(e);
    } finally {
      setBusy("");
      await load();
    }
  }

  const setListener = (next: boolean) =>
    run("listener", async () => {
      await api.setSyncListener(next);
    });

  const setAutoAccept = (next: boolean) =>
    run("auto", async () => {
      await api.setSyncAutoAccept(next);
    });

  const startInvite = () =>
    run("invite", async () => {
      await api.startSyncPairInvite();
    });

  const join = () =>
    run("join", async () => {
      await api.joinSyncPair(joinCode.trim());
      setJoinCode("");
    });

  const accept = (offer: api.SyncOffer) =>
    run(`accept-${offer.offer_id}`, async () => {
      const r = await api.acceptSyncOffer(offer.offer_id);
      const n = importNotice(r.result);
      setNotice(n);
      // 自动接收已处理过的投递：同样如实转述它的模型结论。
      if (!n || n.key === "none") setNotice(importNotice(offer.result));
    });

  const reject = (offer: api.SyncOffer) =>
    run(`reject-${offer.offer_id}`, async () => {
      await api.rejectSyncOffer(offer.offer_id);
    });

  const unpair = (peer: api.SyncPeer) =>
    run(`unpair-${peer.device_id}`, async () => {
      if (window.confirm(t("unpairConfirm", { name: peer.name }))) await api.unpairSyncDevice(peer.device_id);
    });

  const autoTarget = sessions.find((s) => s.id === sessionId) || null;
  const autoName = autoTarget?.auto_to || "";
  const send = (mode: "copy" | "follow" | "mirror" | "handoff") =>
    run(mode, async () => {
      const r = await api.sendSyncSession(
        sessionId, peerId, mode !== "copy", mode === "mirror", mode === "handoff",
        autoOn && mode !== "handoff", filesOn);
      // Attachments have their own outcome: what came across, what was left behind.
      setFilesNote(
        r.files
          ? r.files.skipped?.length
            ? t("filesNoteSkipped", { pushed: r.files.pushed, skipped: r.files.skipped.length })
            : t("filesNote", { pushed: r.files.pushed })
          : null,
      );
      void load(); // the session may now have an automatic target
      // A handoff means something for THIS device: say it instead of "N messages".
      if (r.handed_off) {
        setHandoffNote(t("noticeHandedOff", { name: r.holder || peerId }));
        setNotice(null);
        return;
      }
      setHandoffNote(mode === "handoff" && r.state === "pending" ? t("noticeHandoffPending") : null);
      const n = sendNotice(r);
      setNotice(n.key === "imported" || n.key === "updated" ? { ...importNotice(r.result), mirror: !!r.result?.readonly } : n);
    });

  const peers = status?.peers ?? [];
  const pending = inbox.filter((o) => o.state === "pending");
  const code = status?.pairing?.code ?? "";
  const addressPending = tailscaleIp === undefined;
  const address = tailscaleIp || status?.tailscale_ip || status?.ip || null;
  const noTailscale = !!status && !addressPending && !address;
  const tailscaleBlocked = addressPending || noTailscale;
  const errorText =
    error &&
    (error.key === "noTailscale"
      ? t("noTailscale")
      : error.key === "busy"
        ? t("busy")
        : error.key === "unpaired"
          ? t("unpaired")
          : t("errorGeneric", { error: error.detail || t("unknownError") }));

  return (
    <div className="mx-auto max-w-2xl px-8 py-8">
      <div className="mb-6 flex items-center gap-2">
        <MonitorSmartphone className="h-5 w-5 text-blue" aria-hidden />
        <h2 className="text-[1rem] font-semibold">{t("title")}</h2>
      </div>
      <p className="mb-6 text-sm text-muted">{t("description")}</p>

      <p ref={noticeRef} role="status" aria-live="polite" className="sr-only">
        {notice ? text(notice) : ""}
      </p>
      {notice && notice.key !== "none" && (
        <div className="mb-4 rounded-md border border-line bg-line2/30 px-3 py-2 text-sm">
          {text(notice)}
        </div>
      )}
      {handoffNote && (
        <div role="status" className="mb-4 rounded-md border border-line bg-line2/30 px-3 py-2 text-sm">
          {handoffNote}
        </div>
      )}
      {errorText && (
        <div role="alert" className="mb-4 rounded-md border border-red/40 px-3 py-2 text-sm text-red">
          {errorText}
        </div>
      )}
      {noTailscale && (
        <div role="alert" className="mb-4 rounded-md border border-amber/50 px-3 py-2 text-sm">
          {t("noTailscale")}
        </div>
      )}

      <div className="flex flex-col gap-5">
        <SettingsGroup id="sync-this" title={t("thisDevice")}>
          <SettingsCard>
            <SettingsRow label={<span className="text-sm">{t("device")}</span>}>
              <span className="text-sm text-txt">{status?.device.name || "…"}</span>
            </SettingsRow>
            <SettingsRow label={<span className="text-sm">{t("tailscale")}</span>}>
              <span className="text-sm text-txt">
                {address || (addressPending ? "…" : t("tailscaleMissing"))}
              </span>
            </SettingsRow>
            <SettingsSwitchRow
              id="sync-listener"
              label={t("listener")}
              description={t("listenerHint")}
              checked={!!status?.listening}
              disabled={!status || busy === "listener" || tailscaleBlocked}
              onChange={setListener}
            />
            <SettingsSwitchRow
              id="sync-auto-accept"
              label={t("autoAccept")}
              description={t("autoAcceptHint")}
              checked={!!status?.auto_accept}
              disabled={!status || busy === "auto"}
              onChange={setAutoAccept}
            />
          </SettingsCard>
        </SettingsGroup>

        <SettingsGroup id="sync-pair" title={t("pairTitle")} description={t("pairHint")}>
          <SettingsCard>
            <SettingsRow
              label={<span className="text-sm">{t("pairInvite")}</span>}
              description={t("pairInviteHint")}
            >
              <button
                type="button"
                className="btn-sm"
                disabled={!status || busy === "invite" || pairing || tailscaleBlocked}
                onClick={startInvite}
              >
                {t("pairCreate")}
              </button>
            </SettingsRow>
            {pairing && code && (
              <div className="flex flex-col gap-2 px-4 pb-3">
                <code className="break-all rounded bg-line2/40 px-2 py-1.5 text-xs">{code}</code>
                <div className="flex items-center gap-3 text-xs text-muted">
                  <button
                    type="button"
                    className="rounded px-1.5 py-0.5 hover:bg-line2/40"
                    onClick={async () => {
                      if (await copyText(code)) {
                        setCopied(true);
                        window.setTimeout(() => setCopied(false), 2000);
                      }
                    }}
                  >
                    {copied ? t("copied") : t("copy")}
                  </button>
                  <span>{t("pairWaiting", { seconds: status?.pairing?.expires_in_s ?? 0 })}</span>
                </div>
              </div>
            )}
            <SettingsRow
              label={<label htmlFor={joinId} className="text-sm">{t("pairJoin")}</label>}
              description={t("pairJoinHint")}
            >
              <div className="flex items-center gap-2">
                <input
                  id={joinId}
                  className="field min-w-0 flex-1"
                  value={joinCode}
                  onChange={(e) => setJoinCode(e.target.value)}
                  placeholder={t("joinPlaceholder")}
                  autoComplete="off"
                  spellCheck={false}
                />
                <button
                  type="button"
                  className="btn-sm shrink-0"
                  disabled={!joinCode.trim() || busy === "join" || !status || tailscaleBlocked}
                  onClick={join}
                >
                  {t("join")}
                </button>
              </div>
            </SettingsRow>
          </SettingsCard>
        </SettingsGroup>

        <SettingsGroup id="sync-devices" title={t("devicesTitle")}>
          <SettingsCard>
            {peers.length === 0 ? (
              <p className="px-4 py-3 text-sm text-muted">{t("noDevices")}</p>
            ) : (
              peers.map((peer) => (
                <SettingsRow
                  key={peer.device_id}
                  label={
                    <span className="text-sm">
                      {peer.name}
                      <span className="ml-2 text-xs text-faint">
                        {peer.ip}:{peer.port}
                      </span>
                    </span>
                  }
                >
                  <button
                    type="button"
                    className="btn-sm"
                    disabled={busy === `unpair-${peer.device_id}`}
                    onClick={() => unpair(peer)}
                  >
                    {t("unpair")}
                  </button>
                </SettingsRow>
              ))
            )}
          </SettingsCard>
        </SettingsGroup>

        <SettingsGroup id="sync-inbox" title={t("inboxTitle")}>
          <SettingsCard>
            {pending.length === 0 ? (
              <p className="px-4 py-3 text-sm text-muted">{t("inboxEmpty")}</p>
            ) : (
              pending.map((offer) => (
                <SettingsRow
                  key={offer.offer_id}
                  label={
                    <span className="text-sm">
                      {offer.title}
                      <span className="ml-2 text-xs text-faint">{t("from", { name: offer.from_name })}</span>
                    </span>
                  }
                >
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      className="btn-sm"
                      disabled={!!busy}
                      onClick={() => accept(offer)}
                    >
                      {t("accept")}
                    </button>
                    <button
                      type="button"
                      className="btn-sm"
                      disabled={!!busy}
                      onClick={() => reject(offer)}
                    >
                      {t("reject")}
                    </button>
                  </div>
                </SettingsRow>
              ))
            )}
          </SettingsCard>
        </SettingsGroup>

        <SettingsGroup id="sync-send" title={t("sendTitle")} description={t("sendHint")}>
          <SettingsCard>
            <SettingsRow label={<label htmlFor={sessionSelId} className="text-sm">{t("session")}</label>}>
              <select
                id={sessionSelId}
                className="field min-w-0"
                value={sessionId}
                onChange={(e) => setSessionId(e.target.value)}
              >
                <option value="">{t("sessionPlaceholder")}</option>
                {sessions.map((s) => (
                  <option key={`${s.project || "default"}/${s.id}`} value={s.id}>
                    {s.title || s.id}
                  </option>
                ))}
              </select>
            </SettingsRow>
            <SettingsRow label={<label htmlFor={peerSelId} className="text-sm">{t("toDevice")}</label>}>
              <select
                id={peerSelId}
                className="field min-w-0"
                value={peerId}
                onChange={(e) => setPeerId(e.target.value)}
              >
                <option value="">{t("devicePlaceholder")}</option>
                {peers.map((p) => (
                  <option key={p.device_id} value={p.name}>
                    {p.name}
                  </option>
                ))}
              </select>
            </SettingsRow>
            <SettingsRow label={<span className="text-sm">{t("action")}</span>} description={t("followHint") + " " + t("handoffHint")}>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  className="btn-sm"
                  disabled={!sessionId || !peerId || !!busy}
                  onClick={() => send("copy")}
                >
                  {t("sendCopy")}
                </button>
                <button
                  type="button"
                  className="btn-sm"
                  disabled={!sessionId || !peerId || !!busy}
                  onClick={() => send("follow")}
                >
                  {t("sendFollow")}
                </button>
                <button
                  type="button"
                  className="btn-sm"
                  disabled={!sessionId || !peerId || !!busy}
                  onClick={() => send("mirror")}
                >
                  {t("sendMirror")}
                </button>
                <button
                  type="button"
                  className="btn-sm"
                  disabled={!sessionId || !peerId || !!busy}
                  onClick={() => send("handoff")}
                >
                  {t("sendHandoff")}
                </button>
              </div>
              <label className="flex items-start gap-2 text-xs text-muted-foreground" data-testid="sync-auto-toggle">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={autoOn}
                  disabled={!sessionId || !peerId || !!busy}
                  onChange={(e) => setAutoOn(e.target.checked)}
                />
                <span>{t("autoToggle")}</span>
              </label>
              <label className="flex items-start gap-2 text-xs text-muted-foreground" data-testid="sync-files-toggle">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={filesOn}
                  disabled={!sessionId || !peerId || !!busy}
                  onChange={(e) => setFilesOn(e.target.checked)}
                />
                <span>{t("filesToggle")}</span>
              </label>
              {filesNote && (
                <div role="status" className="text-xs" data-testid="sync-files-note">
                  {filesNote}
                </div>
              )}
              {autoName && (
                <div role="status" className="flex flex-wrap items-center gap-2 text-xs" data-testid="sync-auto-status">
                  <span>{t("autoStatus", { name: autoName })}{autoTarget?.auto_files ? ` ${t("autoStatusFiles")}` : ""}</span>
                  <button
                    type="button"
                    className="btn-sm"
                    disabled={!!busy}
                    onClick={() => run("auto-off", async () => {
                      await api.setSyncAutoSend(sessionId, "", "follow", true);
                      setHandoffNote(null);
                      setNotice(null);
                      await load();
                    })}
                  >
                    {t("autoOff")}
                  </button>
                </div>
              )}
            </SettingsRow>
          </SettingsCard>
        </SettingsGroup>
      </div>
    </div>
  );
}
