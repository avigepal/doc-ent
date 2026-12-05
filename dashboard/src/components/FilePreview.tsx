import { Download, Loader2, X } from "lucide-react";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { fetchFilePreview, type GeneratedFile } from "../api/client";
import { buttonSecondary, errorText, muted } from "../ui";

/** A made file shown in a window before it is downloaded. The server renders it as a static HTML page
 * (no scripts allowed); it is shown in a sandboxed frame, so nothing in the file can run here. */
export function FilePreview({
  file,
  onClose,
  onDownload,
}: {
  file: GeneratedFile;
  onClose: () => void;
  onDownload?: (file: GeneratedFile) => void;
}) {
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let made: string | null = null;
    let live = true;
    fetchFilePreview(file)
      .then((html) => {
        made = URL.createObjectURL(new Blob([html], { type: "text/html" }));
        if (live) setUrl(made);
        else URL.revokeObjectURL(made);
      })
      .catch((err) => live && setError(err instanceof Error ? err.message : String(err)));
    return () => {
      live = false;
      if (made) URL.revokeObjectURL(made);
    };
  }, [file]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 sm:p-6" onClick={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`Preview of ${file.name}`}
        onClick={(e) => e.stopPropagation()}
        className="flex h-full max-h-[90vh] w-full max-w-4xl flex-col overflow-hidden rounded-lg border border-[var(--line)] bg-[var(--surface)] shadow-xl"
      >
        <div className="flex items-center gap-3 border-b border-[var(--line)] px-4 py-2.5">
          <p className="min-w-0 flex-1 truncate text-[14px] font-medium" title={file.name}>
            {file.name}
          </p>
          {onDownload && (
            <button type="button" onClick={() => onDownload(file)} className={`${buttonSecondary} inline-flex items-center gap-1.5`}>
              <Download size={13} aria-hidden="true" /> Download
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close preview"
            className="cursor-pointer rounded p-1 text-[var(--ink-soft)] hover:text-[var(--ink)]"
          >
            <X size={16} />
          </button>
        </div>
        <div className="min-h-0 flex-1 bg-[var(--paper)]">
          {error ? (
            <p role="alert" className={`p-4 text-[14px] ${errorText}`}>
              {error}
            </p>
          ) : url ? (
            <iframe title={`Preview of ${file.name}`} src={url} sandbox="" className="h-full w-full border-0 bg-white" />
          ) : (
            <p className={`flex items-center gap-2 p-4 text-[14px] ${muted}`}>
              <Loader2 size={14} className="animate-spin" aria-hidden="true" /> Preparing the preview…
            </p>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}
