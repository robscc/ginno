import { useLocale } from "next-intl";
import { receipt } from "../actionEvidence";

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

export function ActionNotice({ evidence }: { evidence: unknown }) {
  const zh = useLocale().startsWith("zh");
  const result = receipt(evidence);
  if (!result) return null;
  const { code, foreground } = result;
  const text = {
    VERIFIED: zh ? "已验证 · 回读一致" : "Verified · Readback matched",
    REJECTED: zh ? "已阻止 · 未派发，请检查权限和目标。" : "Blocked · Not sent. Check permissions and target.",
    DISPATCHED: zh ? "已派发，待核验 · 先观察当前状态，再继续。" : "Sent, unverified · Inspect the current state before continuing.",
    VERIFY_UNAVAILABLE: zh ? "已派发，无法核验 · 请手动检查目标。" : "Sent, verification unavailable · Inspect the target manually.",
    VERIFY_FAILED: zh ? "核验不一致 · 请检查实际内容，不要重复写入。" : "Verification mismatch · Inspect the result. Do not write again.",
    OUTCOME_UNKNOWN: zh ? "结果未知 · 先查看目标，不要重复操作。" : "Outcome unknown · Inspect the target. Do not repeat the action.",
    TIMEOUT: zh ? "超时，结果未知 · 可能已生效，请先查看目标，不要重复操作。" : "Timed out, outcome unknown · It may have taken effect. Inspect first. Do not repeat.",
  }[code];
  return <p data-action-evidence={code} className="px-3 py-1 font-sans text-xs leading-5 text-txt">
    {text}{foreground === true && (zh ? " · 观测到前台变化" : " · Foreground changed")}
    {foreground === false && (zh ? " · 未观测到前台变化" : " · No foreground change observed")}
  </p>;
}
