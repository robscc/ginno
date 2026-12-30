"use client";

// ComposerAttachmentRows — composer 内的图片与文件附件芯片两行（自
// ChatStream.tsx 机械拆出，渲染逐字一致）。

import { Loader2, X } from "lucide-react";
import { FileTypeIcon } from "../blocks/FileTypeIcon";
import { useTranslations } from "next-intl";
import { type Attachment, type FileAttachment } from "../streamCore";

export function ComposerAttachmentRows({
  attachments,
  fileAttachments,
  selectedImageIndex = null,
  selectedFileIndex = null,
  uploadingLabel,
  onRemoveImage,
  onRemoveFile,
}: {
  attachments: Attachment[];
  fileAttachments: FileAttachment[];
  /** 空输入 Backspace 第一下选中的附件下标（色块垫在背后，第二下才删）。 */
  selectedImageIndex?: number | null;
  selectedFileIndex?: number | null;
  /** 上传中芯片的说明文案（会话内即时上传 vs 首页随首条消息上传）。 */
  uploadingLabel: string;
  onRemoveImage: (i: number) => void;
  onRemoveFile: (i: number) => void;
}) {
  const tc = useTranslations("chat");
  return (
    <>
      {attachments.length > 0 && (
        <div className="mb-2 flex flex-wrap gap-2">
          {attachments.map((a, i) => {
            const selected = selectedImageIndex === i;
            return (
            <div
              key={i}
              className="group relative"
              data-attachment-selected={selected ? "true" : undefined}
            >
              {selected && (
                <span
                  aria-hidden="true"
                  data-testid="attachment-selected-block"
                  className="pointer-events-none absolute -inset-1.5 rounded-xl bg-violet/30"
                />
              )}
              <img
                src={a.preview}
                alt={a.name}
                title={a.name}
                className={`relative h-14 w-14 rounded-lg border object-cover ${
                  selected ? "border-violet ring-2 ring-violet/70" : "border-line"
                }`}
              />
              <button
                onClick={() => onRemoveImage(i)}
                aria-label={tc("composer.removeNamed", { name: a.name })}
                className="absolute -right-1.5 -top-1.5 flex h-[18px] w-[18px] items-center justify-center rounded-full bg-red text-white opacity-0 shadow transition-opacity group-hover:opacity-100"
              >
                <X className="h-3 w-3" />
              </button>
            </div>
            );
          })}
        </div>
      )}
      {fileAttachments.length > 0 && (
        <div className="mb-2 flex flex-wrap gap-2">
          {fileAttachments.map((f, i) => {
            const selected = selectedFileIndex === i;
            return (
            <div
              key={f.id}
              data-attachment-selected={selected ? "true" : undefined}
              className={`group relative flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs text-txt ${
                selected ? "border-violet bg-violet/25 ring-2 ring-violet/60" : "border-line bg-card2"
              }`}
            >
              <span>
                <FileTypeIcon name={f.name} kind={f.kind} className="h-3.5 w-3.5" />
              </span>
              <span className="max-w-[180px] truncate" title={f.name}>
                {f.name}
              </span>
              {f.uploading && (
                <span className="text-faint">{uploadingLabel}</span>
              )}
              <button
                onClick={() => onRemoveFile(i)}
                aria-label={tc("composer.removeNamed", { name: f.name })}
                className="absolute -right-1.5 -top-1.5 flex h-[18px] w-[18px] items-center justify-center rounded-full bg-red text-white opacity-0 shadow transition-opacity group-hover:opacity-100"
              >
                <X className="h-3 w-3" />
              </button>
            </div>
            );
          })}
        </div>
      )}
    </>
  );
}

// imagesReading 行（读取/压缩中的可见反馈）与本文件同属附件渲染，一并落这里。
export function ImagesReadingRow() {
  const tc = useTranslations("chat");
  return (
    <div className="mb-2 flex items-center gap-1.5 text-xs text-faint">
      <Loader2 className="h-3.5 w-3.5 animate-spin" />
      <span>{tc("composer.processingImages")}</span>
    </div>
  );
}
