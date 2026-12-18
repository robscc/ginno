"use client";

// TeamTopics — 团队空间的「话题条 + 回执面板」（v1.3 P08–P09）。
//
// 话题 = 团队下的一条公共消息流（独立主会话、空上下文）。话题条负责：
//   · 切换 / 新建话题（新话题不带其它话题的工作记录）
//   · 讨论控制：停止（撤销待派发、取消在途、迟到结果只落记录）/ 续开（新一代 + 预算重置）
//   · 预算可见：成员响应 used/max、转交深度上限；触顶后显示原因与续开按钮
//   · 回执面板：逐人三态（已送达 / 等待审批未投递 / 待核实 / 排队 / 已停止），
//     **不提供盲重发**——stalled 只能先到成员工作台核实
//
// 判定逻辑全在 teamTopicHelpers.ts（纯函数、vitest 覆盖）；本文件只渲染。
// 可访问性：全部操作可达 44px 目标、可见焦点、状态带文字（不只靠颜色）。

import { useEffect, useRef, useState } from "react";
import { MessageSquare, Plus, Square, X } from "lucide-react";
import { useTranslations } from "next-intl";
import type { Team, TeamTopic } from "@/lib/types";
import { DEFAULT_TOPIC_ID, pausedReasonOf, receiptKind } from "./teamTopicHelpers";
import { useEscClose } from "./useEscClose";

const tabCls = (active: boolean) =>
  `flex min-h-9 max-w-[220px] items-center gap-1.5 rounded-md border px-2.5 text-xs transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet ${
    active
      ? "border-violet/60 bg-violet/10 text-violet"
      : "border-line text-muted hover:border-violet/50 hover:text-violet"
  }`;

const btnCls =
  "flex min-h-9 items-center gap-1.5 rounded-md border border-line px-2.5 text-xs text-muted transition-colors hover:border-violet/50 hover:text-violet focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet";

export function TopicBar({
  team,
  topic,
  onActivate,
  onCreate,
  onStop,
  onResume,
  receiptsOpen,
  onToggleReceipts,
}: {
  team: Team;
  topic: TeamTopic | undefined;
  onActivate: (topicId: string) => void;
  onCreate: (title: string) => Promise<boolean>;
  onStop: () => Promise<void>;
  onResume: () => Promise<void>;
  receiptsOpen: boolean;
  onToggleReceipts: () => void;
}) {
  const tc = useTranslations("chat");
  const [creating, setCreating] = useState(false);
  const [title, setTitle] = useState("");
  const inputRef = useRef<HTMLInputElement | null>(null);
  const topics = team.topics ?? [];
  const isDefault = !topic || topic.topic_id === DEFAULT_TOPIC_ID;
  const stopped = topic?.state === "stopped";
  const paused = topic?.state === "paused";
  const reason = pausedReasonOf(topic);
  useEscClose(() => setCreating(false), creating);

  useEffect(() => {
    if (creating) inputRef.current?.focus();
  }, [creating]);

  const submit = async () => {
    const name = title.trim();
    if (!name) return;
    if (await onCreate(name)) {
      setTitle("");
      setCreating(false);
    }
  };

  return (
    <div className="border-b border-line bg-base/40 px-4 py-1.5">
      <div role="tablist" aria-label={tc("team.topic.tabsLabel")} className="flex flex-wrap items-center gap-1.5">
        {topics.map((tp) => {
          const active = tp.topic_id === topic?.topic_id;
          const dot =
            tp.state === "stopped" ? tc("team.topic.stateStopped")
            : tp.state === "paused" ? tc("team.topic.statePaused")
            : "";
          return (
            <button
              key={tp.topic_id}
              role="tab"
              aria-selected={active}
              onClick={() => onActivate(tp.topic_id)}
              className={tabCls(active)}
              title={tp.title}
            >
              <MessageSquare className="h-3.5 w-3.5 shrink-0" />
              <span className="min-w-0 truncate">{tp.title}</span>
              {dot && <span className="shrink-0 text-[10px] text-yellow-500">· {dot}</span>}
            </button>
          );
        })}
        <button
          onClick={() => setCreating(true)}
          className={btnCls}
          aria-label={tc("team.topic.newTopic")}
          title={tc("team.topic.newTopicHint")}
        >
          <Plus className="h-3.5 w-3.5" />
          <span className="hidden sm:inline">{tc("team.topic.newTopic")}</span>
        </button>
        {creating && (
          <div className="flex min-h-9 items-center gap-1.5">
            <input
              ref={inputRef}
              value={title}
              maxLength={80}
              placeholder={tc("team.topic.newTopicPlaceholder")}
              aria-label={tc("team.topic.newTopicPlaceholder")}
              onChange={(e) => setTitle(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void submit();
              }}
              className="h-9 w-44 rounded-md border border-line bg-card px-2 text-xs text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
            />
            <button onClick={() => void submit()} className={btnCls}>
              {tc("team.topic.create")}
            </button>
            <button onClick={() => setCreating(false)} className={btnCls} aria-label={tc("team.topic.cancel")}>
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}

        <div className="ml-auto flex items-center gap-1.5">
          <button
            onClick={onToggleReceipts}
            aria-pressed={receiptsOpen}
            className={`${btnCls} ${receiptsOpen ? "border-violet/60 bg-violet/10 text-violet" : ""}`}
            data-testid="topic-receipts-toggle"
          >
            {tc("team.topic.receiptsTitle")}
            {topic?.deliveries?.length ? (
              <span className="tabular-nums text-faint">{topic.deliveries.length}</span>
            ) : null}
          </button>
          {/* 预算可见（P09-02）：成员响应 used/max、转交深度。 */}
          {topic?.budget && !isDefault && (
            <span
              className="rounded-full border border-line px-2 py-0.5 text-[11px] text-faint"
              title={tc("team.topic.budgetHint")}
            >
              {tc("team.topic.budget", {
                used: topic.budget.used,
                max: topic.budget.max_responses,
                hop: topic.budget.max_hop,
              })}
            </span>
          )}
          {paused && (
            <span className="rounded-full border border-yellow-500/40 bg-yellow-500/10 px-2 py-0.5 text-[11px] text-yellow-500">
              {reason === "hop" ? tc("team.topic.pausedHop") : tc("team.topic.pausedBudget")}
            </span>
          )}
          {stopped && (
            <span className="rounded-full border border-yellow-500/40 bg-yellow-500/10 px-2 py-0.5 text-[11px] text-yellow-500">
              {tc("team.topic.stateStopped")}
            </span>
          )}
          {(stopped || paused) && (
            <button onClick={() => void onResume()} className={btnCls} data-testid="topic-resume">
              {tc("team.topic.resume")}
            </button>
          )}
          {topic && topic.state === "active" && !topic.implicit && (
            <button onClick={() => void onStop()} className={btnCls} data-testid="topic-stop">
              <Square className="h-3 w-3" />
              {tc("team.topic.stop")}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

/** 回执面板：逐人状态 + 原因。待核实 / 等待审批有独立文字说明；**没有自动重发**，
 *  只有 failed（确定没发）的行给用户一个显式「重试」——runtime 用新动作键投递并
 *  用 retry_of 关联旧记录（P09-03）；stalled / stopped / delivered 没有重试入口。 */
export function TopicDeliveries({
  topic,
  onClose,
  onRetry,
}: {
  topic: TeamTopic;
  onClose: () => void;
  onRetry?: (deliveryId: string) => Promise<boolean>;
}) {
  const tc = useTranslations("chat");
  useEscClose(onClose, true);
  const [retrying, setRetrying] = useState<string | null>(null);
  const rows = [...(topic.deliveries ?? [])].reverse();
  const retry = async (deliveryId: string) => {
    if (!onRetry || retrying) return;
    setRetrying(deliveryId);
    try {
      await onRetry(deliveryId);
    } finally {
      setRetrying(null);
    }
  };
  return (
    <section
      aria-label={tc("team.topic.receiptsTitle")}
      className="border-b border-line bg-card px-4 py-2 text-xs"
      data-testid="topic-deliveries"
    >
      <div className="mb-1.5 flex items-center gap-2">
        <span className="font-medium text-txt">{tc("team.topic.receiptsTitle")}</span>
        <span className="text-faint">{tc("team.topic.receiptsHint")}</span>
        <button
          onClick={onClose}
          className="ml-auto rounded-md p-1 text-faint hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
          aria-label={tc("team.topic.cancel")}
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
      {rows.length === 0 ? (
        <div className="text-faint">{tc("team.topic.noDeliveries")}</div>
      ) : (
        <ul className="space-y-1">
          {rows.map((d) => {
            const kind = receiptKind(d);
            return (
              <li key={d.delivery_id} className="flex flex-wrap items-center gap-2" data-receipt={kind}>
                <span className="min-w-0 max-w-[220px] truncate text-txt" title={d.target_instance}>
                  {d.target_label || d.target_instance}
                </span>
                <span
                  className={
                    kind === "delivered"
                      ? "rounded-full border border-green/40 px-1.5 py-0.5 text-green"
                      : kind === "blocked" || kind === "stopped" || kind === "failed"
                        ? "rounded-full border border-red/40 px-1.5 py-0.5 text-red"
                        : "rounded-full border border-yellow-500/40 px-1.5 py-0.5 text-yellow-500"
                  }
                >
                  {tc(`team.topic.state.${kind}`)}
                </span>
                {d.sender_label && d.sender !== "user" && (
                  <span className="text-[11px] text-faint">
                    {tc("team.topic.from", { name: d.sender_label })}
                    {d.hop > 0 ? ` · ${tc("team.topic.hop", { hop: d.hop })}` : ""}
                  </span>
                )}
                {(kind === "unconfirmed" || kind === "blocked") && (
                  <span className="text-[11px] text-muted">
                    {kind === "unconfirmed" ? tc("team.topic.unconfirmedHint") : tc("team.topic.blockedHint")}
                  </span>
                )}
                {kind === "stopped" && d.late_result && (
                  <span className="text-[11px] text-muted">{tc("team.topic.lateRecorded")}</span>
                )}
                {d.retry_of && (
                  <span className="text-[11px] text-faint">{tc("team.topic.retryOf")}</span>
                )}
                {kind === "failed" && !d.retried_by && onRetry && (
                  <button
                    onClick={() => void retry(d.delivery_id)}
                    disabled={retrying !== null}
                    data-testid="topic-retry"
                    className="min-h-7 rounded-md border border-line px-2 text-[11px] text-muted hover:border-violet/50 hover:text-violet focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet disabled:opacity-50"
                  >
                    {tc("team.topic.retry")}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
