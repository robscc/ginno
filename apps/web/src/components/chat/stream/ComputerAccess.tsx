"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useLocale } from "next-intl";
import { useRouter } from "next/navigation";
import { BASE, H } from "@/lib/api/core";
import { receipt } from "../actionEvidence";
import { ActionNotice } from "../blocks/ActionNotice";

const eventName = "ginno:computer-access";
const button = "min-h-11 rounded-lg border border-line2 bg-card px-3 text-xs text-txt hover:bg-hover focus-visible:ring-2 focus-visible:ring-violet disabled:opacity-50";
const field = "min-h-11 min-w-0 max-w-full rounded-lg border border-line2 bg-card px-2 text-txt focus-visible:ring-2 focus-visible:ring-violet";
type Backend = "native" | "dsh";
type Command = "status" | "enable" | "select" | "authorize" | "execute" | "stop" | "revoke" | "takeover";
type View = {
  stage: "off" | "probe" | "select" | "authorize" | "granted" | "executing" | "closed";
  backend?: Backend; generation?: string; busy?: boolean; code?: string; result?: string;
  windows?: { window: string; bounds: number[] }[]; window?: string; operation?: string;
  outcome?: string; evidence?: unknown;
};
const messages: Record<string, [string, string]> = {
  NOT_INSTALLED: ["安装包缺少 GinnoAX，请检查完整桌面包。", "GinnoAX is missing. Check the full desktop package."],
  UNSUPPORTED: ["原生需要 macOS 14.2 或更高版本。", "Native requires macOS 14.2 or later."],
  UNTRUSTED_PATH: ["宿主路径不受支持。请使用正式包内置运行时，开发热切换不可用。", "Unsupported host path. Use the bundled runtime. dev-swap is unsupported."],
  INVALID_SIGNATURE: ["宿主或 GinnoAX 签名无效，请核对安装包。", "Invalid host or GinnoAX signature. Check the package."],
  SIGNATURE_UNSUPPORTED: ["宿主和 GinnoAX 必须使用同一叶证书。CI 临时签名不支持。", "Host and GinnoAX must share a leaf certificate. CI ad-hoc signatures are unsupported."],
  AX_DENIED: ["辅助功能未通过。请在系统设置 → 隐私与安全性 → 辅助功能核对受信宿主。原生无需录屏。", "Check the trusted host in System Settings → Privacy & Security → Accessibility. Native needs no screen recording."],
  AX_READ: ["无法读取或核验文本编辑窗口的辅助功能结构。请检查目标窗口是否可见，是否有对话框等待处理。", "Could not read or verify the TextEdit accessibility tree. Check window visibility and any open dialogs."],
  TREE_LIMIT: ["窗口控件过多、层级过深或数量无法核对。请检查所选窗口的布局。", "The window has too many controls or levels, or the control count could not be verified. Check the window layout."],
  NO_GRANT: ["所选窗口或操作没有有效的一次性授权。请核对窗口和授权范围。", "No valid one-time grant for this window or operation. Check the window and scope."],
  IPC_FAILED: ["GinnoAX 通信中断、超时或响应无效。请人工核对窗口状态，不要重放。", "GinnoAX communication failed or timed out. Inspect the window manually. Do not replay."],
  BAD_REPLY: ["GinnoAX 回执未通过校验。请人工核对窗口状态，不要重放。", "Could not verify the GinnoAX reply. Inspect the window manually. Do not replay."],
  BAD_FRAME: ["GinnoAX 响应不完整或过大。请人工核对窗口状态，不要重放。", "The GinnoAX response was incomplete or too large. Inspect the window manually. Do not replay."],
  BAD_PREPARE: ["GinnoAX 的操作确认信息未通过校验，已停止。", "Stopped because the GinnoAX preparation check failed."],
  NATIVE_ERROR: ["GinnoAX 无法完成请求。请人工核对窗口状态，不要重放。", "GinnoAX could not complete the request. Inspect the window manually. Do not replay."],
  OFFSCREEN: ["目标区域超出可见屏幕，请检查窗口位置。", "The target is off screen. Check the window position."],
  NO_DISPLAY: ["没有找到可用显示器，请核对桌面状态。", "No display was found. Check the desktop."],
  STALE_PROCESS: ["无法核验 GinnoAX 或运行时进程。请检查安装包和运行状态。", "Could not verify the GinnoAX or runtime process. Check the app bundle and running processes."],
  STALE_PREPARE: ["原生操作的确认已失效。请人工核对窗口状态，不要重放。", "Native action confirmation expired. Inspect the window manually. Do not replay."],
  FAILED: ["未取得具体失败原因。请人工核对窗口和服务状态，不要重放。", "No specific failure reason is available. Inspect the window and service manually. Do not replay."],
  STALE_APP: ["请在活动监视器核对可见系统 TextEdit 的进程号。", "Check the visible system TextEdit PID in Activity Monitor."],
  NO_APP: ["未找到可见的文本编辑窗口。请打开一份非敏感的测试文档，再开启实验。", "Open a non-sensitive test document in TextEdit, then enable the experiment again."],
  MULTIPLE_APPS: ["发现多个文本编辑进程。请重新开启实验，展开「手动指定进程」选择目标。", "Multiple TextEdit processes found. Enable again and choose a process manually."],
  NO_WINDOW: ["无法唯一识别窗口，请检查可见性和窗口位置。", "No distinct window. Check visibility and window positions."],
  NO_SCROLL: ["窗口需要唯一可测量且支持向下翻页的滚动区。", "A single measurable scroll area supporting page down is required."],
  unsupported: ["无法验证 macOS DSH 版本、签名或启动器。", "Cannot verify the macOS DSH version, signature or launcher."],
  exit: ["DSH 进程异常退出，请人工核对目标状态。", "DSH exited unexpectedly. Inspect the target manually."],
  timeout: ["DSH 响应超时，请人工核对目标状态。", "DSH timed out. Inspect the target manually."],
  operation: ["DSH 未能完成请求，请核对桌面状态和应用授权。", "DSH could not complete the request. Check the desktop and app grant."],
  profile: ["请检查 $GINNO_HOME/cua-dsh-textedit 下的独立原版 cua-mcp 配置。", "Check the dedicated stock cua-mcp profile under $GINNO_HOME/cua-dsh-textedit."],
  grant: ["缺少 TextEdit 应用授权。请通过可信客户端在同一 cua-mcp 配置中确认 DSH 长期许可。", "TextEdit app access missing. Confirm a persistent DSH grant in the same cua-mcp profile via a trusted client."],
  TCC: ["请在系统设置 → 隐私与安全性核对 DSH 的辅助功能和录屏权限。", "Check DSH Accessibility and Screen Recording in System Settings → Privacy & Security."],
  LOCKED: ["桌面已锁定或状态不明。", "Desktop locked or state unknown."],
  protocol: ["无法核验 DSH 服务、工具或响应。", "Cannot verify the DSH service, tools or response."],
  STALE: ["目标或授权已变化或过期，请刷新状态。", "Target or access changed or expired. Refresh status."],
  BUSY: ["请求进行中，请刷新状态。", "Request in progress. Refresh status."],
  CONNECTION: ["状态未确认。请检查本机根会话连接，先停止并人工核对，不要重放。", "Status unknown. Check the local root chat connection. Stop and inspect manually. Do not replay."],
  IDLE: ["请等待本机根会话和委派任务结束后刷新。", "Wait for the local root chat and delegates to finish, then refresh."],
};

export function ComputerAccessLink({ sid, connector = false }: { sid?: string | null; connector?: boolean }) {
  const zh = useLocale().startsWith("zh");
  const router = useRouter();
  return <button type="button" disabled={!sid} className="rounded-md px-2 py-1 text-xs text-muted hover:text-txt focus-visible:ring-2 focus-visible:ring-violet disabled:opacity-50"
    onClick={() => {
      if (connector) router.push("/");
      window.dispatchEvent(new CustomEvent(eventName, { detail: sid }));
    }}>
    {zh ? "电脑操作（实验）" : "Computer use (experimental)"}
    {connector && (!sid ? (zh ? " · 请先打开本机会话" : " · Open a local chat first") : (zh ? " · 当前会话" : " · Current chat"))}
  </button>;
}

export function ComputerAccess({ sid, running, parked }: { sid: string; running: boolean; parked: boolean }) {
  const zh = useLocale().startsWith("zh");
  const [open, setOpen] = useState(false);
  const [backend, setBackend] = useState<Backend>("native");
  const [view, setView] = useState<View>();
  const [pending, setPending] = useState<Command>();
  const [pid, setPid] = useState("");
  const [launch, setLaunch] = useState(false);
  const [target, setTarget] = useState("");
  const [scope, setScope] = useState("observe");
  const [error, setError] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  const previous = useRef<HTMLElement | null>(null);
  const revision = useRef(0);
  const generation = useRef<string>();
  const inFlight = useRef<Command>();
  const active = !!view && !["off", "closed"].includes(view.stage);
  const request = useCallback(async (command: Command, data = {}) => {
    // Only a cancellation may supersede a mutation. Ignore late replies after stop.
    const cancel = ["revoke", "stop", "takeover"].includes(command);
    if (inFlight.current && !(cancel || (inFlight.current === "status" && command !== "status"))) return;
    const token = ++revision.current;
    inFlight.current = command;
    if (command !== "status") setPending(command);
    if (command === "enable") setView({ stage: "off" });
    try {
      const response = await fetch(`${BASE}/sessions/${encodeURIComponent(sid)}/computer-use`, {
        method: "POST", headers: { ...H, "X-Cua-Session": sid }, body: JSON.stringify({ command, ...data }),
        signal: AbortSignal.timeout(50000),
      });
      if (!response.ok) throw new Error(response.status === 409 ? "IDLE" : "CONNECTION");
      const next: View = await response.json();
      if (revision.current !== token) return;
      if (!next.stage || next.code === "BUSY") throw new Error(next.code || "CONNECTION");
      if (!["off", "closed"].includes(next.stage) && (!next.generation || !next.backend ||
        (command !== "status" && "backend" in data && next.backend !== data.backend))) {
        throw new Error("CONNECTION");
      }
      if (next.backend) setBackend(next.backend);
      if (command !== "status" || next.generation !== generation.current) {
        setTarget(""); setScope("observe"); setLaunch(false); setPid("");
      }
      generation.current = next.generation;
      setError("");
      setView(next);
    } catch (e) {
      if (revision.current === token) setError(e instanceof Error && Object.hasOwn(messages, e.message) ? e.message : "CONNECTION");
    } finally {
      if (revision.current === token) {
        inFlight.current = undefined;
        setPending(undefined);
        if (command !== "status") heading.current?.focus();
      }
    }
  }, [sid]);
  useEffect(() => {
    const show = (event: Event) => {
      if ((event as CustomEvent).detail !== sid) return;
      previous.current = document.activeElement as HTMLElement;
      setOpen(true);
      if (!open) { setView(undefined); setError(""); void request("status"); }
      else heading.current?.focus();
    };
    window.addEventListener(eventName, show);
    return () => window.removeEventListener(eventName, show);
  }, [sid, request, open]);
  useEffect(() => { if (open && !parked) heading.current?.focus(); }, [open, parked]);
  useEffect(() => {
    if (!open || !active || pending || error) return;
    const timer = window.setInterval(() => void request("status"), 1500);
    return () => window.clearInterval(timer);
  }, [open, active, pending, error, request]);

  if (!open || parked) return null;
  const stage = view?.stage;
  const busy = !!pending || view?.busy || stage === "executing" || stage === "probe";
  const locked = !!(busy || running || error);
  const canClose = !busy && !active;
  function close() { if (canClose) { setOpen(false); previous.current?.focus(); } }
  const result = view?.result?.split(" ")[0];
  const code = error || view?.code || result;
  const evidence = receipt(view?.evidence);
  const warning = code && !code.startsWith("OBSERVED") && !code.startsWith("DISPATCHED_") && code !== "SCROLL_POSITION_INCREASED" && code !== "OUTCOME_UNKNOWN";
  const selected = view?.windows?.find(w => w.window === (view.window || target));
  const observe = zh ? "仅读取窗口结构" : "Observe window structure only";
  const scroll = zh ? "读取并向下滚动一次" : "Observe and scroll down once";
  const identity = { backend, generation: view?.generation };
  const cancel = (command: Command, label: string) => <button type="button" className={button}
    disabled={pending === "stop" || pending === "revoke" || pending === "takeover"} onClick={() => void request(command)}>{label}</button>;
  return <section data-computer-access={sid} aria-labelledby="computer-heading" onKeyDown={e => {
    if (e.key === "Escape") { e.stopPropagation(); close(); }
  }} className="mx-auto mb-2 max-h-[48vh] w-full min-w-0 max-w-3xl shrink-0 space-y-2 overflow-y-auto rounded-xl border border-line bg-card p-3 text-xs leading-5 text-txt [overflow-wrap:anywhere]">
    <div className="sticky top-0 z-10 flex flex-wrap items-center gap-2 bg-card">
      <h3 ref={heading} id="computer-heading" tabIndex={-1} className="mr-auto text-sm font-semibold focus-visible:ring-2 focus-visible:ring-violet">{zh ? "电脑操作（实验）" : "Computer use (experimental)"}</h3>
      {canClose && <button type="button" className={button} onClick={close}>{zh ? "收起" : "Close"}</button>}
      {(busy || error) && cancel("stop", zh ? "停止并撤销" : "Stop and revoke")}
      {active && !busy && !error && cancel("revoke", stage === "granted" ? (zh ? "撤销并关闭" : "Revoke and disable") : (zh ? "拒绝并关闭" : "Deny and disable"))}
      {(active || busy) && cancel("takeover", zh ? "我来接管" : "Take over")}
    </div>
    <p>{zh ? "本机会话" : "Local chat"} · <code>{sid}</code> · TextEdit · {backend === "native" ? (zh ? "原生" : "Native") : "DSH"}</p>
    <div role="status">
      {error ? null : busy ? (zh ? "请求进行中，停止无法撤回已派发的操作。" : "Request in progress. Stopping cannot undo dispatched actions.") :
        !view ? (zh ? "正在核对状态…" : "Checking status…") : active ? (zh ? "实验已开启 · 最长 3 分钟" : "Experiment enabled · Up to 3 minutes") : (zh ? "实验已关闭" : "Experiment disabled")}
      {view?.outcome === "unknown" || (stage === "closed" && !evidence)
        ? (zh ? " · 结果未知，请人工核对，禁止重放。" : " · Outcome unknown. Inspect manually. Do not replay.")
        : <ActionNotice evidence={view?.evidence} hasDiagnostic={!!warning} />}
      {result && !warning && <code>{result}</code>}
    </div>
    {warning && <p role="alert"><code>{code}</code> · {messages[code]?.[zh ? 0 : 1] || (zh ? "请核对目标和服务状态，不要重放。" : "Check the target and service. Do not replay.")}</p>}
    {error && <button type="button" className={button} onClick={() => void request("status")}>{zh ? "刷新状态" : "Refresh status"}</button>}
    {running && <p>{zh ? "等待会话和委派结束后再授权。" : "Wait for this turn and delegates before granting access."}</p>}
    {view && !active && !error && <fieldset disabled={locked} className="min-w-0">
      <legend>{zh ? "选择后端 · 不会自动切换" : "Choose backend · No automatic switching"}</legend>
      <div className="flex flex-wrap items-center gap-2">
        {(["native", "dsh"] as const).map(b => <label key={b} className="flex min-h-11 items-center gap-2"><input type="radio" name="computer-backend" checked={backend === b} onChange={() => setBackend(b)} />{b === "native" ? (zh ? "原生" : "Native") : "DSH"}</label>)}
        <button type="button" className={button} onClick={() => void request("enable", { backend })}>{zh ? "开启实验并检查可用性" : "Enable experiment and check availability"}</button>
      </div>
      <p>{backend === "native" ? (zh ? "需要 macOS 14.2+ 和同证书签名的内置 GinnoAX。" : "Requires macOS 14.2+ and bundled GinnoAX signed with the same certificate.") : (zh ? "需要 DSH 0.3.0-rc.2、独立 cua-mcp 配置及已有的 TextEdit 长期许可。" : "Requires DSH 0.3.0-rc.2, a dedicated cua-mcp profile and an existing persistent TextEdit grant.")}</p>
      <p>{zh ? "重新观察请重新开启、选择窗口并确认仅读取。不会自动重试。" : "To observe again, enable, select a window and confirm observe only. No automatic retries."}</p>
    </fieldset>}
    {stage === "select" && <fieldset disabled={locked} className="flex min-w-0 flex-wrap items-center gap-2">
      <legend>{zh ? "尚未授权应用窗口。仅选择系统 TextEdit 并读取窗口信息。" : "No window authorized. Select system TextEdit and read window metadata only."}</legend>
      {backend === "native" ? <>
        <button type="button" className={button} onClick={() => void request("select", identity)}>
          {zh ? "查找文本编辑窗口" : "Find TextEdit windows"}
        </button>
        <span className="text-muted">{zh ? "只查找已打开的窗口，不会启动应用。" : "Only open windows are listed. The app will not launch."}</span>
        <details className="w-full">
          <summary className="cursor-pointer py-2">{zh ? "手动指定进程" : "Choose a process manually"}</summary>
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex min-w-0 flex-wrap items-center gap-2">{zh ? "活动监视器中的 TextEdit 进程号" : "TextEdit PID from Activity Monitor"}<input className={field} inputMode="numeric" value={pid} onChange={e => setPid(e.target.value)} /></label>
            <button type="button" className={button} disabled={!/^[1-9]\d{0,8}$/.test(pid) || Number(pid) < 2} onClick={() => void request("select", { ...identity, pid: Number(pid) })}>{zh ? "按进程号列出窗口" : "List windows by PID"}</button>
          </div>
        </details>
      </> : <>
        <label className="flex min-h-11 items-center gap-2"><input type="checkbox" checked={launch} onChange={e => setLaunch(e.target.checked)} />{zh ? "允许 DSH 必要时在后台启动 TextEdit" : "Allow DSH to launch TextEdit in the background if needed"}</label>
        <button type="button" className={button} disabled={!launch} onClick={() => void request("select", { ...identity, allow_launch: true })}>{zh ? "选择 TextEdit 并列出窗口" : "Select TextEdit and list windows"}</button>
      </>}
    </fieldset>}
    {stage === "authorize" && <fieldset disabled={locked} className="flex min-w-0 flex-wrap items-center gap-2">
      <legend>{zh ? "按位置和大小确认窗口。本次授权可由聊天工具或下方按钮使用一次。" : "Identify by position and size. Chat tools or the button below can use this grant once."}</legend>
      <select className={field} aria-label={zh ? "窗口" : "Window"} value={target} onChange={e => { setTarget(e.target.value); setScope("observe"); }}>
        <option value="">{zh ? "选择窗口" : "Choose window"}</option>
        {view?.windows?.map(w => <option key={w.window} value={w.window}>{zh ? "左上角" : "Top left"} {w.bounds.slice(0, 2).join(", ")} · {zh ? "宽高" : "Size"} {w.bounds.slice(2).join(" × ")}</option>)}
      </select>
      <select className={field} aria-label={zh ? "作用域" : "Scope"} value={scope} onChange={e => setScope(e.target.value)}><option value="observe">{observe}</option><option value="scroll_down">{scroll}</option></select>
      <button type="button" className={button} disabled={!selected} onClick={() => void request("authorize", { ...identity, window: target, operation: scope })}>{zh ? "确认授权一次" : "Grant once"}</button>
    </fieldset>}
    {(stage === "granted" || stage === "executing") && <div className="flex flex-wrap items-center gap-2">
      <strong>{zh ? "一次授权" : "Single grant"} · {selected?.bounds.join(", ")} · {view?.operation === "observe" ? observe : scroll}</strong>
      {stage === "granted" && <button type="button" disabled={locked || !selected} className={button} onClick={() => void request("execute", identity)}>{zh ? "立即执行一次" : "Run once now"}</button>}
    </div>}
  </section>;
}
