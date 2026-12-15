"use client";

import { Brain } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ThinkingEffort } from "@/lib/types";
import { menuEfforts, normalizeHomeEffort } from "../modelEfforts";
import { ChoicePicker, type PickerProps } from "./Picker";

type Choice = ThinkingEffort | "persistent";
export function ThinkingButton({ levels, persistentAvailable, value, ...props }: PickerProps<Choice> & {
  levels: Parameters<typeof menuEfforts>[0]; persistentAvailable: boolean;
}) {
  const t = useTranslations("chat.model");
  const current = value === "persistent" && persistentAvailable ? value : normalizeHomeEffort(value, levels);
  const choices: Choice[] = [...menuEfforts(levels)];
  if (current === "off") choices.push("off");
  if (persistentAvailable) choices.push("persistent");
  const disabled = choices.length === 1;
  return <ChoicePicker<Choice> {...props} value={current} testId="thinking-button" label={t("thinkingTitle")}
    icon={current === "persistent" ? null : <Brain className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
    disabled={disabled} tone={current === "persistent" ? "!border-violet/40 !text-violet-300 [.light_&]:!text-violet-700" : ""}
    tooltip={disabled ? t("thinkingUnsupported") : `${t("thinkingTitle")} · ${t(`level.${current}`)}`} footer={t("usage")}
    options={choices.map((id) => ({ id, name: t(`level.${id}`), description: t(`hint.${id}`),
      badge: id === "persistent" ? t("experimental") : undefined }))} />;
}
