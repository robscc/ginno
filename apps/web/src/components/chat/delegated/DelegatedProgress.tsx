"use client";

import { useTranslations } from "next-intl";
import { Check, Circle, Minus } from "lucide-react";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { delegatedProgress } from "./observeModel";
import { plain } from "./delegatedStyles";

/** One collapsible line under the top bar: ✓ done / ○ to-do steps. Hidden when the
 *  snapshot has no step data — progress is never fabricated. */
export function DelegatedProgress({ snapshot }: { snapshot: DelegatedSnapshot }) {
  const t = useTranslations("delegatedChat");
  const steps = delegatedProgress(snapshot);
  if (!steps) return null;
  const counted = steps.filter((step) => !step.skipped).length;
  const done = steps.filter((step) => step.done).length;
  return <details className="border-b border-line px-3 py-1.5 text-xs" data-delegated-progress>
    <summary className="cursor-pointer rounded text-muted hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
      {t("observe.progressSummary", { done, total: counted })}
    </summary>
    <ol className="mt-1.5 grid gap-1">
      {steps.map((step) => <li key={step.key} className={`${plain} flex items-start gap-1.5 ${step.skipped ? "text-faint line-through" : "text-txt"}`}
        data-delegated-step={step.done ? "done" : step.skipped ? "skipped" : "todo"}>
        {step.done ? <Check aria-hidden className="mt-0.5 size-3.5 shrink-0 text-green" />
          : step.skipped ? <Minus aria-hidden className="mt-0.5 size-3.5 shrink-0" />
          : <Circle aria-hidden className="mt-0.5 size-3.5 shrink-0 text-muted" />}
        <span>{step.text}</span>
        <span className="sr-only">{t(step.done ? "observe.progressDone" : step.skipped ? "observe.progressSkipped" : "observe.progressTodo")}</span>
      </li>)}
    </ol>
  </details>;
}
