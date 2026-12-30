// 03-store-reload — 弹层请求与 store 侧 reload 类事件。等价迁移自 handle()
// switch（批次 6-2），case 体逐字一致。

import { approvalAnswered, readCodeModeApproval } from "../../codeModeApproval";
import type { EngineCtx } from "../ctx";
import type { ServerEvent } from "./types";
import { pushNotice } from "@/lib/notice";
import type { SessionMeta } from "@/lib/types";

export function onPermissionRequest(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  const target = readCodeModeApproval(ev);
  if (target === null || (target && (ctx.permsRef.current[sid]?.target?.approvalId === target.approvalId ||
    approvalAnswered(ctx.socketsRef.current[sid], target)))) return;
  const resources = ev.browserResources;
  ctx.permsRef.current[sid] = { tool: ev.tool as string, args: ev.args, ...(target && { target }),
    ...(typeof ev.decisionId === "string" && { decisionId: ev.decisionId }),
    ...(typeof ev.cuaWaitId === "string" && { cuaWaitId: ev.cuaWaitId }),
    ...(Array.isArray(resources) && resources.every(r => typeof r === "string") && { browserResources: resources }),
  };
}

export function onVersionPropose(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  ctx.proposeRef.current[sid] = {
    ...(typeof ev.decisionId === "string" && { decisionId: ev.decisionId }),
    workflow_id: ev.workflow_id as string,
    from_version: (ev.from_version as number) ?? 0,
    diff: (ev.diff as string) ?? "",
    rationale: (ev.rationale as string) ?? "",
  };
}

export function onSkillsChanged(ctx: EngineCtx, sid: string) {
  // A turn (install_skills tool, bash) or the Settings page mutated
  // ~/.ginno/skills — refresh the slash menu's skill list live (reloads under
  // the conversation's current scope).
  void ctx.g.reloadSkills();
}

export function onMemoryChanged(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  // Memory refinery transition (auto-draft ready, applied, discarded) —
  // refresh the Memory tab badge; the panel itself refetches on open.
  ctx.g.reloadMemoryBadge();
  // 记忆 P1（docs/memory-p1/contract.md §5）：不新增事件类型，转发给 window，
  // 由设置页面板与聊天内联「已记住」各自监听。
  window.dispatchEvent(new CustomEvent("ginno:memory-changed", { detail: ev }));
}

export function onAgentsChanged(ctx: EngineCtx, sid: string) {
  // Agent CRUD in Settings — keep the picker/mention list in sync. A saved
  // skill policy (Settings → Agents → Skills) changes the slash menu too:
  // reload under the conversation's current scope.
  void ctx.g.reloadAgents();
  void ctx.g.reloadSkills();
}

export function onProvidersChanged(ctx: EngineCtx) {
  void ctx.g.reloadProviders();
}

export function onSessionModelChanged(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  // 模型热切回流（model-assignment-design.md §3.2）：服务端已原地换掉
  // 会话条目的模型对象，下一个 superstep 生效。发起端等服务端确认，这里
  // 兜底其它视图（回放页/另一窗口）并给一条轻提示。applySessionPatch
  // 是裸 spread，未携带的键不能以 undefined 进 patch（会清字段）。
  const patch: Partial<SessionMeta> = {};
  const tier = ev.service_tier;
  if (tier === "follow" || tier === "default" || tier === "priority" || tier === "ultrafast") patch.service_tier = tier;
  if (ev.effective === "next_turn" && patch.service_tier) {
    if (typeof ev.provider === "string" && typeof ev.model === "string") {
      ctx.g.applySessionPatch(sid, patch, { provider: ev.provider, model: ev.model });
    }
    return;
  }
  if (typeof ev.provider === "string") patch.provider = ev.provider;
  if (typeof ev.model === "string") patch.model = ev.model;
  // 思考档位随事件同步（thinking-effort-design §6）。
  const evEffort = (ev as Record<string, unknown>).thinking_effort;
  if (typeof evEffort === "string") {
    patch.thinking_effort = evEffort as SessionMeta["thinking_effort"];
  }
  if (ev.reasoning_mode === "persistent" || ev.reasoning_mode === "standard") {
    patch.reasoning_mode = ev.reasoning_mode;
    if (ev.reasoning_mode === "persistent") patch.thinking_effort = "auto";
  }
  if (patch.provider || patch.model || patch.thinking_effort || patch.service_tier || patch.reasoning_mode) {
    ctx.g.applySessionPatch(sid, patch);
  }
  // 轻提示走**公共通知层**（notice-center-design.md）：旧实现借用
  // chat/mod 的右下角 toast 宿主，语义错位且 mods 未挂载时帧直接丢弃。
  // dedupeKey 按会话去重——多窗口/回放页收到同一事件只弹一条。
  // inbox:false（2026-11-08 用户反馈「切换模型没必要进通知面板」）：
  // 操作确认类反馈——toast 几秒即逝，不进通知中心不留档。
  {
    const { tr } = ctx.i18nRef.current;
    const reset = ev.effort_reset === true;
    const message = reset ? tr("model.thinkingReset")
      : patch.model ? tr("model.switchToast", { model: patch.model }) : tr("model.switchToastNoModel");
    pushNotice("success", message, {
      source: "model",
      dedupeKey: `model:${sid}`,
      inbox: false,
    });
  }
}

export function onWorkflowsChanged(ctx: EngineCtx, sid: string) {
  ctx.g.reloadWorkflows();
  ctx.g.reloadWorkflowRuns();
}

export function onSynthesisEvent(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  // Background summarization progressed — refresh the 总结 panel list
  // (started/attempt/finished all change what it shows). If THIS is the
  // case the summarize button is waiting on, resolve the wait (the ref
  // guard inside finishSynthesisWait dedupes vs the polling fallback).
  void ctx.g.reloadSynthesisCases();
  if (ev.kind === "finished" && ev.synthesis_id === ctx.sumPendingRef.current) {
    void ctx.finishSynthesisWait(ev.synthesis_id as string);
  }
}
