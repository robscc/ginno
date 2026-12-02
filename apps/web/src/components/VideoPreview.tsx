"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";

export function VideoPreview({ src, name }: { src: string; name: string }) {
  const t = useTranslations("composer.sheet");
  const [failed, setFailed] = useState(false);
  const [retryAt, setRetryAt] = useState(0);
  // Media engines can reuse a failed resource after the element is remounted.
  const mediaUrl = retryAt ? `${src}${src.includes("?") ? "&" : "?"}retry=${retryAt}` : src;

  return (
    <div className="flex h-full min-h-0 items-center justify-center p-4">
      {failed ? (
        <div className="flex flex-col items-center gap-2 text-center text-sm text-muted">
          <p role="alert">{t("videoPlaybackFailed")}</p>
          <button
            type="button"
            className="rounded-lg border border-line px-3 py-1.5 text-txt hover:bg-card focus-visible:outline-violet"
            onClick={() => {
              setRetryAt(Date.now());
              setFailed(false);
            }}
          >
            {t("videoRetry")}
          </button>
        </div>
      ) : (
        <video
          src={mediaUrl}
          aria-label={name}
          controls
          playsInline
          preload="metadata"
          tabIndex={0}
          onError={() => setFailed(true)}
          className="max-h-full max-w-full rounded-lg bg-black focus-visible:outline-violet"
        />
      )}
    </div>
  );
}
