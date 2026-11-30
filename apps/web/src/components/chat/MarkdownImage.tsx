"use client";

import { createContext, useContext, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslations } from "next-intl";
import { fileInlineUrl, resolveSessionImage } from "@/lib/api/workspace";
import { Lightbox } from "./blocks/media";
import { useDesktopImageActions } from "./blocks/useDesktopImageActions";

type ImageScope = {
  sessionId: string;
  streaming: boolean;
  trackLoaded: (fileId: string) => () => void;
};

export const MarkdownImageScope = createContext<ImageScope | null>(null);

const imageClass = "my-2 max-w-full max-h-72 rounded-lg border border-line";

function ImageLabel({ text }: { text: string }) {
  const t = useTranslations("composer.markdown");
  return (
    <span className="my-1 inline-flex items-center gap-1 rounded-md border border-line2 bg-card px-2 py-1 text-xs text-muted">
      {text || t("imageUnavailable")}
    </span>
  );
}

function SessionImage({ src, alt, scope }: { src: string; alt: string; scope: ImageScope }) {
  const { sessionId, streaming, trackLoaded } = scope;
  const [file, setFile] = useState<Awaited<ReturnType<typeof resolveSessionImage>>>(null);
  const [loadedUrl, setLoadedUrl] = useState("");
  const [failedUrl, setFailedUrl] = useState("");
  const [preview, setPreview] = useState(false);
  const decoded = useRef(false);

  useEffect(() => {
    // A file that wasn't ready in the stream gets one more lookup on completion.
    if (decoded.current) return;
    let active = true;
    void resolveSessionImage(sessionId, src).then(result => {
      if (!active) return;
      setFile(result);
      setFailedUrl("");
    });
    return () => { active = false; };
  }, [sessionId, src, streaming]);

  const url = file ? fileInlineUrl(file.fileId, file.mtime) : "";
  const loaded = !!url && loadedUrl === url && failedUrl !== url;
  const fileId = file?.fileId;
  useEffect(() => {
    if (fileId && loaded) return trackLoaded(fileId);
  }, [fileId, loaded, trackLoaded]);

  const image = file ? { url, name: file.name, fileId: file.fileId } : null;
  const actions = useDesktopImageActions(loaded ? image : null, () => setPreview(true));
  const label = alt || file?.name || src.split("/").at(-1) || "";
  if (!image || failedUrl === url) return <ImageLabel text={label} />;

  return (
    <>
      <img
        key={url}
        src={url}
        alt={label}
        tabIndex={loaded ? 0 : undefined}
        className={`${imageClass}${loaded ? " cursor-zoom-in focus-visible:outline-violet" : ""}`}
        {...actions.menuProps}
        onClick={event => {
          if (loaded && !event.currentTarget.closest("a")) setPreview(true);
        }}
        onKeyDown={event => {
          actions.menuProps.onKeyDown?.(event);
          if (loaded && !event.defaultPrevented && !event.currentTarget.closest("a") && (event.key === "Enter" || event.key === " ")) {
            event.preventDefault();
            setPreview(true);
          }
        }}
        onLoad={event => {
          if (event.currentTarget.naturalWidth > 0) {
            decoded.current = true;
            setLoadedUrl(url);
            setFailedUrl("");
          }
        }}
        onError={() => {
          decoded.current = false;
          setFailedUrl(url);
        }}
      />
      {actions.overlays}
      {preview && createPortal(
        <Lightbox images={[image]} index={0} onClose={() => setPreview(false)} onNav={() => {}} />,
        document.body,
      )}
    </>
  );
}

export function MarkdownImage({ src, alt }: { src?: string; alt?: string }) {
  const scope = useContext(MarkdownImageScope);
  if (!src) return alt ? <ImageLabel text={alt} /> : null;
  if (/^(https?:|data:|blob:|\/\/|\/(?:api|_next)\/)/i.test(src) || (!scope && src.startsWith("/"))) {
    return <img src={src} alt={alt || ""} className={imageClass} />;
  }
  return scope ? (
    <SessionImage key={JSON.stringify([scope.sessionId, src])} src={src} alt={alt || ""} scope={scope} />
  ) : <ImageLabel text={alt || src} />;
}
