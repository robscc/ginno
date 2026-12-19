"use client";

// NewAgentModal — 团队流程内联新建 Agent（2026-10-13 用户需求：New Team
// 界面允许新增一个独立配置的新 Agent）。
//
// P04-04：与 设置 → 智能体 复用同一个创建表单（NewAgentDialog：空白 / 模板 /
// 描述生成草稿），这里只追加团队流程需要的模型与颜色字段。创建本身不会把角色
// 加进任何团队——加入是调用方（NewTeamModal / AddMemberModal）之后的独立确认。

import { useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import { NewAgentDialog } from "@/components/settings/agents/AgentDialogs";
import { AGENT_HEX, agentHex } from "@/lib/theme";
import type { AgentConfig } from "@/lib/types";

export function NewAgentModal({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (agent: AgentConfig) => void;
}) {
  const g = useGinno();
  const tc = useTranslations("chat");
  const [binding, setBinding] = useState(""); // "provider|model"，空 = 跟随全局默认
  const [color, setColor] = useState("violet");

  // 与 AgentsSettings 同一套模型枚举：enabled provider × models[]。
  const modelGroups = useMemo(
    () =>
      Object.entries(g.providers)
        .filter(([, p]) => p.enabled)
        .map(([pid, p]) => ({
          pid,
          name: p.name || pid,
          models: (
            Array.isArray(p.models) && p.models.length
              ? p.models
              : [p.default_model || p.model || ""]
          ).filter((m): m is string => !!m),
        })),
    [g.providers],
  );

  const extraFields = (
    <>
      <label className="mt-2 block text-xs text-muted">{tc("team.agent.modelLabel")}</label>
      <select
        value={binding}
        onChange={(e) => setBinding(e.target.value)}
        data-team-agent-model
        className="field mt-1 min-h-11"
      >
        <option value="">{tc("team.agent.modelDefault")}</option>
        {modelGroups.map((grp) => (
          <optgroup key={grp.pid} label={grp.name}>
            {grp.models.map((m) => (
              <option key={`${grp.pid}|${m}`} value={`${grp.pid}|${m}`}>
                {m}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
      <label className="mt-2 block text-xs text-muted">{tc("team.agent.colorLabel")}</label>
      <div className="mt-1 flex flex-wrap gap-1.5" role="radiogroup" aria-label={tc("team.agent.colorLabel")}>
        {Object.keys(AGENT_HEX).map((c) => (
          <button
            key={c}
            type="button"
            role="radio"
            aria-checked={color === c}
            aria-label={c}
            onClick={() => setColor(c)}
            className="rounded-md border p-0.5"
            style={{ borderColor: color === c ? agentHex(c) : "transparent" }}
            title={c}
          >
            <span className="block h-4 w-4 rounded" style={{ background: agentHex(c) }} />
          </button>
        ))}
      </div>
    </>
  );

  return (
    <NewAgentDialog
      onClose={onClose}
      labels={{
        title: tc("team.agent.title"),
        hint: tc("team.agent.hint"),
        submit: tc("team.agent.create"),
        submitting: tc("team.agent.create"),
      }}
      extraFields={extraFields}
      buildBody={(base) => ({
        ...base,
        // provider_explicit：这里选了具体供应商就是刻意绑定；没选（custom）
        // 跟随全局默认。
        provider: binding ? binding.split("|")[0] : "custom",
        provider_explicit: !!binding,
        model: binding ? binding.split("|")[1] : "",
        color,
      })}
      onCreated={async (agent) => {
        await g.reloadAgents();
        onCreated(agent);
      }}
    />
  );
}
