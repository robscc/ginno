"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { kbWikiCitations, type CitingAnswer } from "@/lib/api/knowledge";

export function CitingAnswers({ path, vault, onOpen }: {
  path: string;
  vault: string;
  onOpen: (sessionId: string, messageId: string) => void;
}) {
  const t = useTranslations("kb.citations");
  const [answers, setAnswers] = useState<CitingAnswer[]>([]);
  const [total, setTotal] = useState<number>();
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);

  async function load(offset = 0) {
    if (loading) return;
    setLoading(true);
    setFailed(false);
    try {
      const result = await kbWikiCitations(path, vault, offset);
      if (!result.ok) { setFailed(true); return; }
      setAnswers(current => offset ? [...current, ...result.answers] : result.answers);
      setTotal(result.total);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }

  return (
    <details className="mb-4 rounded-lg border border-line px-3 py-2 text-sm"
      onToggle={event => { if (event.currentTarget.open && total === undefined && !failed) void load(); }}>
      <summary className="cursor-pointer font-medium text-txt">
        {total === undefined ? t("title") : t("titleCount", { count: total })}
      </summary>
      <div className="mt-2 space-y-2">
        {answers.length > 0 && <ul className="divide-y divide-line">
          {answers.map(answer => <li key={JSON.stringify([answer.session_id, answer.message_id])}>
            <button type="button" className="flex w-full flex-wrap items-center justify-between gap-x-3 rounded px-1 py-2 text-left hover:bg-card2"
              onClick={() => onOpen(answer.session_id, answer.message_id)}>
              <span className="break-words text-violet">{answer.title}</span>
              <time className="shrink-0 text-xs text-muted" dateTime={new Date(answer.timestamp * 1000).toISOString()}>
                {new Date(answer.timestamp * 1000).toLocaleString()}
              </time>
            </button>
          </li>)}
        </ul>}
        {loading && <p role="status" className="text-xs text-muted">{t("loading")}</p>}
        {!loading && total === 0 && <p className="text-xs text-muted">{t("empty")}</p>}
        {failed && <p role="alert" className="text-xs text-red">{t("failed")}</p>}
        {!loading && (failed || (total !== undefined && answers.length < total)) && (
          <button type="button" className="text-xs text-violet underline" onClick={() => void load(answers.length)}>
            {t(failed ? "retry" : "more")}
          </button>
        )}
      </div>
    </details>
  );
}
