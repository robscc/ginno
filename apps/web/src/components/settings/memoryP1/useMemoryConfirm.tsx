"use client";
import { useState } from "react";
import { ConfirmModal } from "@/components/ConfirmModal";

type Decision = { label: string; message: string; proceed: () => void };

/** Keep the exact reviewed action and revision until the user decides. */
export function useMemoryConfirm() {
  const [decision, ask] = useState<Decision | null>(null);
  const modal = decision && <ConfirmModal title={decision.label} message={decision.message} confirmLabel={decision.label}
    onCancel={() => ask(null)} onConfirm={() => { ask(null); decision.proceed(); }}/>;
  return { ask, modal };
}
