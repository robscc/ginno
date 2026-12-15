"use client";

import { Zap } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ServiceTier } from "@/lib/types";
import { ChoicePicker, type PickerProps } from "./Picker";

export function ServiceTierButton({ tiers, ...props }: PickerProps<ServiceTier> & { tiers: readonly ServiceTier[] }) {
  const t = useTranslations("chat.serviceTier");
  const { value } = props;
  return <ChoicePicker {...props} testId="service-tier-button" label={t("label")} hint={t("nextTurn")}
    icon={<Zap className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
    tone={value === "ultrafast" ? "!border-amber-500/40 !bg-amber-500/10 !text-amber-300 [.light_&]:!text-amber-800" : value === "priority" ? "!border-violet/40 !bg-violet/10 !text-violet-300 [.light_&]:!text-violet-700" : ""}
    tooltip={t("tooltip", { speed: t(value) })} footer={t("providerHint")}
    options={tiers.map((id) => ({ id, name: t(id), description: t(`${id}Hint`) }))} />;
}
