import { memoryCatalog } from "@/lib/memoryP1Panel";

export const P1_STR = { zh: memoryCatalog.zh.panel, en: memoryCatalog.en.panel };

export type P1Text = Record<keyof (typeof P1_STR)["zh"], string>;
export const p1t = (lang: "zh" | "en"): P1Text => (lang === "en" ? P1_STR.en : P1_STR.zh);

/** 简单占位替换：t("selected", {n: 3}) */
export function fmt(template: string, vars: Record<string, string | number>): string {
  return template.replace(/\{(\w+)\}/g, (_, k: string) => String(vars[k] ?? ""));
}
