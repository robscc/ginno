"use client";

// distillActions — 「沉淀为…」skill / KB / workflow 三个入口（自 ChatStream.tsx
// 机械拆出，行为逐字一致）。

import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import { pushNotice } from "@/lib/notice";
import type { SessionMeta } from "@/lib/types";
import type { DistillKind } from "../DistillMenu";

type ChatTc = ReturnType<typeof useTranslations<"chat">>;

export function createDistillActions({
  tc,
  router,
  session,
  distillBusy,
  setDistillBusy,
  openSummarize,
}: {
  tc: ChatTc;
  router: { push: (href: string) => void };
  session: SessionMeta | null;
  distillBusy: boolean;
  setDistillBusy: (busy: boolean) => void;
  openSummarize: (sid: string) => void | Promise<void>;
}) {
  /** Shared success/error surfacing for both distill entry points. The API
   *  returns `{detail:{error}}` on 4xx/5xx (FastAPI HTTPException body). */
  function reportDistill(
    r: { ok?: boolean; path?: string; page?: string; vault_id?: string; reused?: boolean; error?: string; detail?: { error?: string } },
    kind: "skill" | "kb",
  ) {
    if (r?.ok && r.path) {
      const page = r.page;
      const draft = page && new URLSearchParams({ page, vault: r.vault_id || "", draft: "1" });
      pushNotice(
        "success",
        tc(kind === "kb" ? (r.reused ? "distill.kbExisting" : "distill.kbDone") : "distill.skillDone", { path: r.path }),
        { source: "general", duration: 12000, ...(draft && {
          action: { label: tc("distill.openDraft"), onClick: () => router.push(`/kb?${draft}`) },
        }) },
      );
      return;
    }
    pushNotice("error", r?.detail?.error || r?.error || tc("distill.failed"), { source: "general" });
  }

  /** Skill / KB distillation (P1-2). Skill is deterministic server-side; KB
   *  fails cleanly when no knowledge vault is configured. */
  async function distillSessionTo(kind: "skill" | "kb") {
    const sid = session?.id;
    if (!sid || distillBusy) return;
    setDistillBusy(true);
    try {
      reportDistill(await api.distillSession(sid, kind), kind);
    } catch {
      pushNotice("error", tc("distill.failed"), { source: "general" });
    } finally {
      setDistillBusy(false);
    }
  }

  /** 「沉淀为…」 picker: workflow reuses the existing summarize-from-session
   *  flow (draft modal + create/run), not a separate implementation. */
  function pickDistill(kind: DistillKind) {
    if (kind === "workflow") {
      if (session) void openSummarize(session.id);
      return;
    }
    void distillSessionTo(kind);
  }

  return { pickDistill, reportDistill };
}
