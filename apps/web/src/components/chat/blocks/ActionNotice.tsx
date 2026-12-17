import { useLocale } from "next-intl";
import { receipt, snapshotSummary } from "../actionEvidence";

export function Impact({ name, action }: { name: string; action?: unknown }) {
  const zh = useLocale().startsWith("zh");
  const observe = ["browser_read_page", "browser_find", "browser_page_text", "browser_tabs_context"].includes(name)
    || (name === "browser_computer" && ["screenshot", "zoom", "wait"].includes(String(action)));
  let text;
  if (observe) text = zh ? "观察 · 不发送点击或输入，连接浏览器时可能出现调试提示。" : "Observe · No clicks or typing. Attaching may show a debugging banner.";
  else if (name === "browser_tabs_create") text = zh ? "可能切换前台 · 扩展会激活新标签。" : "May interrupt · The extension activates the new tab.";
  else if (name === "browser_resize_window") text = zh ? "影响窗口 · 会调整浏览器窗口大小。" : "Visible change · Resizes the browser window.";
  else if (name === "browser_tabs_close") text = zh ? "可能切换前台 · 关闭本会话标签可能丢失未保存内容。" : "May switch tabs · Closing this session’s tab may discard unsaved work.";
  else if (name === "browser_file_upload") text = zh ? "文件上传 · 网站可能立即收到所选文件。" : "Upload · The site may receive selected files immediately.";
  else if (name === "browser_handoff") text = zh ? "需要接管 · 只在浏览器内输入密码或验证码。" : "Take over · Enter secrets only in the browser.";
  else if (name === "browser_stop") text = zh ? "请求停止 · 已派发的动作无法撤回。" : "Stop request · Dispatched actions cannot be undone.";
  else if (name === "browser_console" || name === "browser_network") text = zh ? "诊断 · 读取日志，启用 clear 时会清空记录。" : "Diagnostics · Reads logs and clears them if clear is enabled.";
  else if (name.startsWith("browser_")) text = zh ? "可能改变页面或焦点 · 操作可能提交数据，请先核对目标。" : "May change page or focus · Check the target before data can be submitted.";
  else if (["edit_file", "write_file"].includes(name)) text = zh ? "后台写入 · 会更改磁盘内容，请核对路径。" : "Background write · Changes files on disk. Check the path.";
  return text ? <p data-action-impact className="my-1 font-sans text-xs leading-5 text-txt">{text}</p> : null;
}

export function ActionNotice({ evidence, hasDiagnostic = false }: { evidence: unknown; hasDiagnostic?: boolean }) {
  const zh = useLocale().startsWith("zh");
  const result = receipt(evidence);
  if (!result) return null;
  const { code, foreground } = result;
  const text = {
    VERIFIED: zh ? "已验证 · 回读一致" : "Verified · Readback matched",
    REJECTED: hasDiagnostic
      ? (zh ? "已阻止 · 未派发" : "Blocked · Not sent")
      : (zh ? "已阻止 · 未派发，请检查权限和目标。" : "Blocked · Not sent. Check permissions and target."),
    DISPATCHED: zh ? "已派发，待核验 · 先观察当前状态，再继续。" : "Sent, unverified · Inspect the current state before continuing.",
    VERIFY_UNAVAILABLE: zh ? "已派发，无法核验 · 请手动检查目标。" : "Sent, verification unavailable · Inspect the target manually.",
    VERIFY_FAILED: zh ? "核验不一致 · 请检查实际内容，不要重复写入。" : "Verification mismatch · Inspect the result. Do not write again.",
    OUTCOME_UNKNOWN: zh ? "结果未知 · 先查看目标，不要重复操作。" : "Outcome unknown · Inspect the target. Do not repeat the action.",
    TIMEOUT: zh ? "超时，结果未知 · 可能已生效，请先查看目标，不要重复操作。" : "Timed out, outcome unknown · It may have taken effect. Inspect first. Do not repeat.",
  }[code];
  const reason = result.reason;
  let guidance;
  if (reason === "USER_ACTIVE") guidance = zh ? "用户正在操作、接管或页面失焦。等待交回和焦点恢复，再只读观察。" : "User activity, takeover or focus loss. Wait for control and focus to return, then inspect only.";
  else if (["WINDOW_CHANGED", "STALE_SNAPSHOT", "CUA_STALE", "PREPARE_STALE"].includes(reason ?? "")) guidance = zh ? "目标、页面或权限已变化。核对标签，重新读取页面树或完整截图。" : "Target, page or access changed. Check the tab and get a fresh page tree or full screenshot.";
  else if (reason === "PREPARE_TIMEOUT") guidance = zh ? "派发前检查超时。检查 Prepare 钩子后重新核对目标。" : "Pre-dispatch check timed out. Inspect Prepare hooks and check the target again.";
  else if (reason === "PREPARE_DENIED") guidance = zh ? "Prepare 钩子否决。请检查规则，不要重复执行。" : "Vetoed by a Prepare hook. Review the rule and do not repeat.";
  else if (reason?.startsWith("PREPARE_")) guidance = zh ? "派发前检查未通过。请核对钩子和权限。" : "Pre-dispatch check failed. Review hooks and permissions.";
  else if (reason === "CUA_DENIED") guidance = zh ? "本机已拒绝。请在浏览器授权中检查持久设置。" : "Denied locally. Review persistent rules in Browser access.";
  else if (reason === "CUA_AUTH_REQUIRED") guidance = zh ? "需要浏览器授权。回合结束后检查授权对象。" : "Browser access required. Review resources after this turn.";
  else if (reason === "APP_APPROVAL_UNAVAILABLE") guidance = zh ? "请在已连接的本机根会话中处理。" : "Use the connected local root chat.";
  else if (reason === "CUA_IDENTITY_UNAVAILABLE") guidance = zh ? "请到连接器检查浏览器版本和连接。" : "Check the browser version and connection in Connectors.";
  return <p data-action-evidence={code} className="px-3 py-1 font-sans text-xs leading-5 text-txt">
    {text}{guidance && <span className="block" data-pause={reason}>{guidance}</span>}{foreground === true && (zh ? " · 观测到前台变化" : " · Foreground changed")}
    {foreground === false && (zh ? " · 未观测到前台变化" : " · No foreground change observed")}
  </p>;
}

export function SnapshotNotice({ snapshot }: { snapshot: unknown }) {
  const zh = useLocale().startsWith("zh");
  const info = snapshotSummary(snapshot);
  if (!info) return null;
  const { mode, full, sent, reason } = info;
  const reasons = new Map([
    ["baseline", zh ? "基线不可用" : "Baseline unavailable"],
    ["scope", zh ? "读取范围或目标变化" : "Scope or target changed"],
    ["continuity", zh ? "日志不连续" : "Log continuity lost"],
    ["size", zh ? "差分未节省字节" : "Delta would not save bytes"],
    ["history", zh ? "历史中缺少基线" : "Baseline missing from history"],
  ]);
  const label = mode === "full" ? (zh ? "全量" : "Full") : mode === "delta" ? (zh ? "差分" : "Delta")
    : (zh ? "重置为全量" : "Reset to full");
  return <p data-snapshot={mode} className="px-3 py-2 font-sans text-xs leading-5 text-txt">
    <strong>{label}</strong>{reason && reasons.has(reason) && ` · ${reasons.get(reason)}`}<br />
    {zh ? `全量 ${full} B → 本次 ${sent} B，节省 ${full - sent} B。历史不保留正文。`
      : `Full ${full} B → sent ${sent} B, saved ${full - sent} B. Content omitted from history.`}
  </p>;
}
