// 创建代聊表单的会话级草稿 + 模式授权说明。
//
// 草稿沿用仓库里「未提交内容走 localStorage」的既有做法（见 chat/streamCore.ts 的
// SUMMARIZE_DRAFT_KEY 与 useSummarizeFlow），键按宿主会话维度切分，切换 Session
// 后各自的草稿互不干扰；提交成功后清除。
import type { DelegatedBinding, DelegatedFeedbackPolicy, DelegatedHost, DelegatedMode, DelegatedProfile } from "@/lib/api/delegatedChat";

export const CREATE_DRAFT_PREFIX = "ginno-delegated-create-draft:";
// Version 1 could persist a new binding with the previous recipient's authority. A v1
// record cannot prove which recipient the user approved, even if its binding still exists.
const CREATE_DRAFT_VERSION = 2;
const CREATE_DRAFT_TTL = 7 * 24 * 3600 * 1000;

export interface CreateDraft {
  version: typeof CREATE_DRAFT_VERSION;
  selected: string;
  goal: string;
  scope: string;
  deadline: string;
  resources: string[];
  path: string;
  mode: DelegatedMode;
  enableFeedback: boolean;
  feedback: DelegatedFeedbackPolicy;
  profile: DelegatedProfile;
  moreOpen: boolean;
  savedAt: number;
}

export const EMPTY_DRAFT: CreateDraft = {
  version: CREATE_DRAFT_VERSION, selected: "", goal: "", scope: "", deadline: "", resources: [], path: "", mode: "review",
  enableFeedback: false, feedback: { report: "all", adjust_plan: false, calendar_read: false },
  profile: { name: "", traits: "", samples: "" }, moreOpen: false, savedAt: 0,
};

export const emptyDraft = (): CreateDraft => ({ ...EMPTY_DRAFT, resources: [], feedback: { ...EMPTY_DRAFT.feedback }, profile: { ...EMPTY_DRAFT.profile } });

export function bindingKey({ instance_id, binding_ref }: Pick<DelegatedBinding, "instance_id" | "binding_ref">) {
  return JSON.stringify([instance_id, binding_ref]);
}

/** 只保留当前收件人的授权。取消选择也丢弃旧授权，切回不能复活。 */
export function selectRecipient(draft: CreateDraft, selected: string): CreateDraft {
  return draft.selected === selected ? draft : { ...emptyDraft(), selected, moreOpen: draft.moreOpen };
}

export function createDraftKey(host: DelegatedHost) {
  return `${CREATE_DRAFT_PREFIX}${JSON.stringify([host.project_slug, host.session_id])}`;
}

export function isEmptyDraft(draft: CreateDraft) {
  return !draft.selected && !draft.goal && !draft.scope && !draft.deadline && !draft.resources.length
    && !draft.path && draft.mode === "review" && !draft.enableFeedback
    && !draft.feedback.adjust_plan && !draft.feedback.calendar_read && draft.feedback.report === "all"
    && ![draft.profile.name, draft.profile.traits, draft.profile.samples].some((part) => part.trim());
}

/** 读取草稿；损坏 / 过期 / 空白一律回空白草稿。 */
export function readCreateDraft(host: DelegatedHost, storage: Pick<Storage, "getItem"> | undefined = safeStorage()): CreateDraft {
  try {
    const raw = storage?.getItem(createDraftKey(host));
    if (!raw) return emptyDraft();
    const parsed = JSON.parse(raw) as Partial<CreateDraft>;
    if (parsed?.version !== CREATE_DRAFT_VERSION || typeof parsed.savedAt !== "number" || Date.now() - parsed.savedAt > CREATE_DRAFT_TTL) return emptyDraft();
    return { ...emptyDraft(), ...parsed, resources: Array.isArray(parsed.resources) ? parsed.resources.filter((item) => typeof item === "string") : [],
      feedback: { ...EMPTY_DRAFT.feedback, ...(parsed.feedback ?? {}) }, profile: { ...EMPTY_DRAFT.profile, ...(parsed.profile ?? {}) },
      mode: parsed.mode === "auto" || parsed.mode === "full_auto" ? parsed.mode : "review" };
  } catch {
    return emptyDraft();
  }
}

export function writeCreateDraft(host: DelegatedHost, draft: CreateDraft, storage: Pick<Storage, "setItem" | "removeItem"> | undefined = safeStorage()) {
  try {
    if (!storage) return;
    if (isEmptyDraft(draft)) storage.removeItem(createDraftKey(host));
    else storage.setItem(createDraftKey(host), JSON.stringify({ ...draft, savedAt: Date.now() }));
  } catch { /* 配额 / 隐私模式：留在内存里即可 */ }
}

export function clearCreateDraft(host: DelegatedHost, storage: Pick<Storage, "removeItem"> | undefined = safeStorage()) {
  try { storage?.removeItem(createDraftKey(host)); } catch { /* ignore */ }
}

function safeStorage(): Storage | undefined {
  try {
    return typeof localStorage !== "undefined" && typeof localStorage.getItem === "function" ? localStorage : undefined;
  } catch {
    return undefined;
  }
}

/** 三种发送模式的人话标签键（取值与后端 mode 一一对应，仅文案变化）。 */
export const modeLabelKey = { review: "modeReview", auto: "modeAuto", full_auto: "modeFullAuto" } as const;
export const modeHelpKey = { review: "modeReviewHelp", auto: "modeAutoHelp", full_auto: "modeFullAutoHelp" } as const;
export const recommendedMode: DelegatedMode = "auto";

/**
 * 由「可决定」范围拼出一行具体的授权说明。范围为空时给兜底文案。
 * 返回 i18n 键 + 插值，由调用方交给 next-intl。
 */
export type BoundaryKey = "boundaryEmpty" | "boundaryReview" | "boundaryAuto" | "boundaryFullAuto";
export type BoundaryValues = { scope?: string };

export function modeBoundary(mode: DelegatedMode, scope: string): { key: BoundaryKey; values: BoundaryValues } {
  const trimmed = scope.trim();
  if (!trimmed) return { key: "boundaryEmpty", values: {} };
  return { key: `boundary${mode === "review" ? "Review" : mode === "auto" ? "Auto" : "FullAuto"}`, values: { scope: trimmed } };
}

/**
 * 从 prepare_delegated_chat 的工具结果里取回委托 id。
 * 运行时返回 ``代聊委托 <id> 已准备，联系人为「<peer>」。…``（owner_tool.py），
 * 失败分支是不含 id 的纯文案 / JSON，这里只会命中成功分支。
 */
const PREPARED = /^代聊委托\s+(\S+)\s+已准备/;
export function preparedMandateId(content: string | undefined): string | undefined {
  if (!content) return undefined;
  const match = PREPARED.exec(content.trim());
  return match ? match[1] : undefined;
}
