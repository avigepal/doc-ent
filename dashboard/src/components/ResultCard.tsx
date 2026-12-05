import { ChevronDown, ChevronRight, CornerDownRight, Download, Eye, FileText, FileEdit, Library, Loader2, Mail, MessageSquare, ScrollText, Search, Sparkles, Table2, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { button, buttonSecondary, card, errorText, label, muted } from "../ui";
import type { ActionOffer, AgentStep, CrossDocFindings, FileChange, GeneratedFile, RelationGraph, StatisticalFindings } from "../api/client";
import { AgentChoices } from "./AgentChoices";
import { AgentSteps } from "./AgentSteps";
import { useViewer } from "./DocumentViewer";
import { FilePreview } from "./FilePreview";
import { Markdown } from "./Markdown";
import { RelationChart } from "./RelationChart";
import { CorrelationChart } from "./CorrelationChart";

export interface ResultCardData {
  question: string;
  answer: string;
  sources: string[];
  grounded: boolean;
  cross_doc: CrossDocFindings | null;
  statistical: StatisticalFindings | null;
  graph?: RelationGraph | null;
  files?: GeneratedFile[];
  steps?: AgentStep[];
}

/** Small badge saying how a reply was made, so a keyword lookup (matched in the
 * index, no model involved) is never mistaken for a generated answer. `route`
 * is what the backend decided: "keyword", "search", "chat", "edit", "catalog";
 * empty for older history rows, where it is inferred from the result. */
export function answerKind(route: string | undefined, chatOnly: boolean, grounded: boolean): string {
  return route || (chatOnly ? "chat" : grounded ? "search" : "");
}

export function AnswerBadge({
  route,
  chatOnly,
  grounded,
  sourceCount,
}: {
  route?: string;
  chatOnly: boolean;
  grounded: boolean;
  sourceCount: number;
}) {
  const kind = answerKind(route, chatOnly, grounded);
  const sources = sourceCount > 0 ? ` · ${sourceCount} ${sourceCount === 1 ? "source" : "sources"}` : "";
  let text: string;
  let title: string;
  let Icon = Sparkles;
  let tone = "border-[var(--index)] bg-[var(--index-soft)] text-[var(--index)]";
  switch (kind) {
    case "keyword":
      text = `Keyword matches${sourceCount > 0 ? ` · ${sourceCount} ${sourceCount === 1 ? "file" : "files"}` : ""}`;
      title = "Exact matches found in your documents' index. No AI model was used.";
      Icon = Search;
      tone = "border-[var(--locator)] bg-[var(--locator-soft)] text-[var(--locator)]";
      break;
    case "search":
      text = `AI answer${sources}`;
      title = "Written by the AI model from the passages found in your documents.";
      break;
    case "report":
    case "report_refine":
      text = `Full report${sources}`;
      title = "Written by the AI model after reading every passage of the selected documents.";
      Icon = ScrollText;
      break;
    case "chat":
      text = "AI chat · no documents searched";
      title = "Answered by the AI model on its own; your documents were not searched.";
      Icon = MessageSquare;
      break;
    case "edit":
      text = "File edit";
      title = "The AI model edited an attached file.";
      Icon = FileEdit;
      break;
    case "task":
      text = "File agent";
      title = "The AI model worked through your documents step by step. Values in a file it made were checked against their source.";
      Icon = FileText;
      break;
    case "task_plan":
      text = "Plan · nothing started yet";
      title = "This reads many documents. Nothing runs until you press the button below.";
      Icon = FileText;
      tone = "border-[var(--line)] text-[var(--ink-soft)]";
      break;
    case "task_question":
      text = "Question for you";
      title = "The answer changes what is made. Choose one, or type your own.";
      Icon = MessageSquare;
      tone = "border-[var(--line)] text-[var(--ink-soft)]";
      break;
    case "suggest":
      text = "Suggestion · nothing started yet";
      title = "This needs more than a normal answer. Nothing runs until you press the button below.";
      Icon = Sparkles;
      tone = "border-[var(--line)] text-[var(--ink-soft)]";
      break;
    case "compare":
      text = `AI comparison${sources}`;
      title = "Written by the AI model, comparing what your documents say.";
      break;
    case "catalog":
      text = "From your library";
      title = "Counted and listed from your document library. No AI model was used.";
      Icon = Library;
      tone = "border-[var(--line)] text-[var(--ink-soft)]";
      break;
    case "emails":
      text = `From your emails${sourceCount > 0 ? ` · ${sourceCount} ${sourceCount === 1 ? "file" : "files"}` : ""}`;
      title = "Counted from who wrote to whom in your emails. No AI model was used.";
      Icon = Mail;
      tone = "border-[var(--line)] text-[var(--ink-soft)]";
      break;
    default:
      return null;
  }
  return (
    <span
      title={title}
      className={`font-mono inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] uppercase tracking-wider ${tone}`}
    >
      <Icon size={11} className="shrink-0" /> {text}
    </span>
  );
}

/** Strips everything up to and including "/raw/" so citations show a
 * readable "contracts/q2_update.txt" instead of the full container path. */
export function shortenSource(path: string): string {
  const marker = "/raw/";
  const idx = path.indexOf(marker);
  return idx === -1 ? path : path.slice(idx + marker.length);
}

function SourceList({ sources, onOpen }: { sources: string[]; onOpen?: (source: string) => void }) {
  return (
    <ol className="mt-2 space-y-1.5">
      {sources.map((source, i) => {
        const text = (
          <>
            <span className="block break-words text-[14px] font-medium text-[var(--ink)]">
              {shortenSource(source).split("/").pop()}
            </span>
            <span className={`font-mono block break-all text-[11px] ${muted}`}>{shortenSource(source)}</span>
          </>
        );
        return (
          <li key={source} className="flex items-baseline gap-2.5">
            <span className={`font-mono text-[11px] tabular-nums ${muted}`}>[{i + 1}]</span>
            {onOpen ? (
              <button
                type="button"
                onClick={() => onOpen(source)}
                title="Open this document"
                className="min-w-0 cursor-pointer text-left hover:[&_span:first-child]:text-[var(--index)]"
              >
                {text}
              </button>
            ) : (
              <span className="min-w-0">{text}</span>
            )}
          </li>
        );
      })}
    </ol>
  );
}

/** Rendered into document.body (like the Ask help dialog) so it covers the
 * fixed header and isn't clipped by a card's stacking context. */
function SourcesModal({
  result,
  onClose,
  onOpen,
}: {
  result: ResultCardData;
  onClose: () => void;
  onOpen?: (source: string) => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const crossDocSources = result.cross_doc?.sources ?? [];

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 px-4" onClick={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="sources-title"
        onClick={(e) => e.stopPropagation()}
        className="max-h-[80vh] w-full max-w-lg overflow-y-auto rounded-lg border border-[var(--line)] bg-[var(--surface)] p-5 shadow-xl"
      >
        <div className="flex items-start justify-between gap-4">
          <h2 id="sources-title" className="font-display text-base font-semibold tracking-tight">
            Sources
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            autoFocus
            className="cursor-pointer rounded p-0.5 text-[var(--ink-soft)] hover:text-[var(--ink)]"
          >
            <X size={16} />
          </button>
        </div>
        <p className={`mt-1 text-xs ${muted}`}>Documents this answer was based on. [n] matches the citation numbers. Click one to read it.</p>

        {result.sources.length > 0 && (
          <div className="mt-4">
            <p className={label}>Answer</p>
            <SourceList sources={result.sources} onOpen={onOpen} />
          </div>
        )}

        {crossDocSources.length > 0 && (
          <div className="mt-4 border-t border-[var(--line)] pt-4">
            <p className={label}>Cross-document findings</p>
            <SourceList sources={crossDocSources} onOpen={onOpen} />
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}

/** Shown inside the card while the model is still working, so the box is
 * never just an empty frame. Before the sources arrive it is searching; after,
 * the model is reading them (a reasoning model can take a while before its
 * first word). */
/** "Writing section 12 of 30 (a.md)" -> 12 and 30, for a progress bar. */
function progressOf(text: string): { done: number; total: number } | null {
  const match = text.match(/(\d+) of (\d+)/);
  if (!match) return null;
  const done = Number(match[1]);
  const total = Number(match[2]);
  return total > 1 && done <= total ? { done, total } : null;
}

function Thinking({ label: text }: { label: string }) {
  const progress = progressOf(text);
  return (
    <div className="mt-3">
    <div role="status" aria-live="polite" className={`flex items-center gap-2.5 text-[14px] ${muted}`}>
      <span className="flex items-center gap-1" aria-hidden="true">
        {[0, 1, 2].map((i) => (
          <span
            key={i}
            className="size-1.5 rounded-full bg-[var(--index)] motion-safe:animate-pulse"
            style={{ animationDelay: `${i * 180}ms`, animationDuration: "1s" }}
          />
        ))}
      </span>
      {text}
    </div>
    {progress && (
      <div
        role="progressbar"
        aria-label="Progress"
        aria-valuemin={0}
        aria-valuemax={progress.total}
        aria-valuenow={progress.done}
        className="mt-2 h-1.5 w-full max-w-md overflow-hidden rounded-full bg-[var(--soft)]"
      >
        <div
          className="h-full rounded-full bg-[var(--index)] transition-[width] duration-300 motion-reduce:transition-none"
          style={{ width: `${Math.round((progress.done / progress.total) * 100)}%` }}
        />
      </div>
    )}
    </div>
  );
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** A file the assistant made. It is saved automatically as soon as it is
 * ready; the button is only there to save it again (or if the browser
 * blocked the automatic download). */
const PREVIEWABLE = new Set(["docx", "xlsx", "pdf", "md", "txt", "csv", "json"]);

function GeneratedFileCard({
  file,
  onDownload,
  onReview,
}: {
  file: GeneratedFile;
  onDownload?: (file: GeneratedFile) => void;
  /** Rebuilds the file with only these changes (their indices). Without it the list is read-only. */
  onReview?: (file: GeneratedFile, accepted: number[]) => Promise<void>;
}) {
  const [previewing, setPreviewing] = useState(false);
  return (
    <div className="rounded border border-[var(--line)] bg-[var(--index-soft)]">
      {previewing && <FilePreview file={file} onClose={() => setPreviewing(false)} onDownload={onDownload} />}
      <div className="flex items-center gap-3 px-3 py-2.5">
      <FileText size={18} className="shrink-0 text-[var(--index)]" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-[14px] font-medium" title={file.name}>
          {file.name}
        </p>
        <p className={`text-[11px] ${muted}`}>
          {formatSize(file.size_bytes)} · saved to your downloads{file.source ? ` · made from ${file.source}` : ""}
        </p>
      </div>
      {PREVIEWABLE.has(file.fmt.toLowerCase()) && (
        <button
          type="button"
          onClick={() => setPreviewing(true)}
          title="Preview"
          aria-label={`Preview ${file.name}`}
          className="inline-flex shrink-0 cursor-pointer items-center gap-1 rounded border border-[var(--line-strong)] bg-[var(--surface)] px-2 py-1.5 text-[12px] font-medium text-[var(--ink)] transition-colors hover:border-[var(--index)] hover:text-[var(--index)]"
        >
          <Eye size={14} aria-hidden="true" /> Preview
        </button>
      )}
      {onDownload && (
        <button
          type="button"
          onClick={() => onDownload(file)}
          title="Download again"
          aria-label={`Download ${file.name} again`}
          className="inline-flex shrink-0 cursor-pointer items-center rounded border border-[var(--line-strong)] bg-[var(--surface)] p-1.5 text-[var(--ink-soft)] transition-colors hover:border-[var(--index)] hover:text-[var(--index)]"
        >
          <Download size={14} />
        </button>
      )}
      </div>
      {file.changes && file.changes.length > 0 && <ChangeList file={file} onReview={onReview} />}
    </div>
  );
}

const CHANGE_NAMES: Record<string, string> = {
  replaced: "Changed",
  inserted: "Added",
  deleted: "Removed",
  cell: "Changed",
};

/** What an edit changed, change by change: old text struck through, new text
 * highlighted. Un-tick a change and press Update to get the file without it. */
function ChangeList({
  file,
  onReview,
}: {
  file: GeneratedFile;
  onReview?: (file: GeneratedFile, accepted: number[]) => Promise<void>;
}) {
  const changes = useMemo(() => file.changes ?? [], [file.changes]);
  const saved = useMemo(() => changes.filter((c) => c.accepted).map((c) => c.index), [changes]);
  const [open, setOpen] = useState(false);
  const [accepted, setAccepted] = useState<number[]>(saved);
  const [busy, setBusy] = useState(false);
  // a rebuilt file brings a fresh list: start from what it says
  useEffect(() => setAccepted(saved), [saved]);

  const dirty = accepted.length !== saved.length || accepted.some((i) => !saved.includes(i));
  const toggle = (change: FileChange) =>
    setAccepted((now) => (now.includes(change.index) ? now.filter((i) => i !== change.index) : [...now, change.index]));

  return (
    <div className="border-t border-[var(--line)] px-3 py-2">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="inline-flex cursor-pointer items-center gap-1 text-xs font-medium text-[var(--index)] hover:opacity-80"
      >
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
        Review {changes.length} change{changes.length === 1 ? "" : "s"}
      </button>
      {open && (
        <div className="mt-2 space-y-2">
          <ul className="space-y-2">
            {changes.map((change) => (
              <li key={change.index} className="rounded border border-[var(--line)] bg-[var(--surface)] p-2 text-[13px]">
                <label className="flex cursor-pointer items-start gap-2">
                  <input
                    type="checkbox"
                    checked={accepted.includes(change.index)}
                    disabled={!onReview || busy}
                    onChange={() => toggle(change)}
                    aria-label={`Keep this change: ${change.label}`}
                    className="mt-0.5"
                  />
                  <span className="min-w-0 flex-1">
                    <span className={`block text-[11px] ${muted}`}>
                      {CHANGE_NAMES[change.op] ?? "Changed"} · {change.label}
                    </span>
                    {change.before && (
                      <span className="mt-1 block whitespace-pre-wrap break-words rounded bg-[color-mix(in_srgb,var(--danger)_14%,transparent)] px-1.5 py-0.5 text-[var(--danger)] line-through">
                        {change.before}
                      </span>
                    )}
                    {change.after && (
                      <span className="mt-1 block whitespace-pre-wrap break-words rounded bg-[color-mix(in_srgb,var(--index)_14%,transparent)] px-1.5 py-0.5 text-[var(--ink)]">
                        {change.after}
                      </span>
                    )}
                  </span>
                </label>
              </li>
            ))}
          </ul>
          {onReview && (
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={!dirty || busy}
                onClick={async () => {
                  setBusy(true);
                  try {
                    await onReview(file, accepted);
                  } finally {
                    setBusy(false);
                  }
                }}
                className={`${buttonSecondary} inline-flex items-center gap-1.5 disabled:cursor-not-allowed disabled:opacity-50`}
              >
                {busy && <Loader2 size={12} className="animate-spin" />} Update file
              </button>
              <span className={`text-[11px] ${muted}`}>
                {dirty ? "Press Update, then download again." : "Un-tick a change to leave it out of the file."}
              </span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function ResultCard({
  result,
  actions,
  chatOnly = false,
  pending = false,
  statusText,
  onDownloadFile,
  onReviewChanges,
  route,
  stopped = false,
  failure,
  offer,
  onAcceptOffer,
  offerDisabled = false,
  choices,
  choicesDisabled = false,
  onChoose,
  suggestions,
  suggesting = false,
  suggestionsDisabled = false,
  onSuggestion,
}: {
  result: ResultCardData;
  /** Related questions to offer under the answer (only shown when `onSuggestion` is given). */
  suggestions?: string[];
  /** The related questions are still being thought of. */
  suggesting?: boolean;
  /** Greys the questions out while something else is being answered. */
  suggestionsDisabled?: boolean;
  /** Asks the clicked question. */
  onSuggestion?: (question: string) => void;
  /** The user stopped this reply before it finished. */
  stopped?: boolean;
  /** Why no reply could be written (no chat model, server unreachable, ...). */
  failure?: string;
  /** A full report, spreadsheet or edit offered instead of started, with its button. */
  offer?: ActionOffer;
  onAcceptOffer?: () => void;
  /** Greys the offer's button out while something else is being answered. */
  offerDisabled?: boolean;
  /** Answers the file agent offers to its question (only shown when `onChoose` is given). */
  choices?: string[];
  choicesDisabled?: boolean;
  onChoose?: (choice: string) => void;
  actions?: React.ReactNode;
  /** How the backend produced this reply (see AnswerBadge). */
  route?: string;
  /** What the app is doing right now ("Rewriting part 2 of 5…"); replaces the
   * generic loader text while pending. */
  statusText?: string;
  /** Saves a generated file again. */
  onDownloadFile?: (file: GeneratedFile) => void;
  /** Rebuilds an edited file with only the accepted changes. */
  onReviewChanges?: (file: GeneratedFile, accepted: number[]) => Promise<void>;
  /** True while this answer is still being generated: shows a loader instead
   * of an empty box and holds back the action buttons until it's done. */
  pending?: boolean;
  /** True when this answer came from a direct model chat with no corpus
   * scope selected — distinguishes "nothing was searched" from the
   * grounded-but-no-match case below, which otherwise look identical
   * (both have grounded: false). */
  chatOnly?: boolean;
}) {
  const [showSources, setShowSources] = useState(false);
  const viewer = useViewer();

  // Opens a document at the part that matches the question best; the answer's
  // [n] markers and the Sources list both use it.
  const openSource = useCallback(
    (source: string) => {
      setShowSources(false);
      viewer?.open({ path: source, q: result.question });
    },
    [viewer, result.question],
  );
  const openCitation = useCallback(
    (n: number) => {
      const source = result.sources[n - 1];
      if (source) openSource(source);
    },
    [openSource, result.sources],
  );

  // hovering a [n] badge previews the cited file; the cross-document findings number their own sources
  const crossSources = result.cross_doc?.sources;
  const citationPreview = useMemo(
    () => ({ sourceFor: (n: number) => result.sources[n - 1], question: result.question }),
    [result.sources, result.question],
  );
  const crossPreview = useMemo(
    () => ({ sourceFor: (n: number) => crossSources?.[n - 1], question: result.question }),
    [crossSources, result.question],
  );
  const openCrossCitation = useCallback(
    (n: number) => {
      const source = crossSources?.[n - 1];
      if (source) openSource(source);
    },
    [openSource, crossSources],
  );

  const sourceCount = new Set([...result.sources, ...(result.cross_doc?.sources ?? [])]).size;

  return (
    <div className={card}>
      <div className="flex flex-wrap items-center gap-2">
        <p className={label}>{route === "keyword" ? "Matches" : "Answer"}</p>
        <AnswerBadge route={route} chatOnly={chatOnly} grounded={result.grounded} sourceCount={sourceCount} />
      </div>
      {!chatOnly && !result.grounded && !pending && !failure && route !== "suggest" && !route?.startsWith("task") && (
        <p className={`font-mono mt-1 text-[11px] ${muted}`}>
          No matching document was found for this question.
        </p>
      )}
      {result.steps && result.steps.length > 0 && (
        <AgentSteps steps={result.steps} pending={pending && !result.answer} />
      )}
      {result.answer ? (
        <div className="mt-2">
          <Markdown
            onCitation={viewer && result.sources.length > 0 ? openCitation : undefined}
            preview={result.sources.length > 0 ? citationPreview : undefined}
          >
            {result.answer}
          </Markdown>
        </div>
      ) : pending ? (
        <Thinking
          label={
            statusText ||
            (chatOnly
              ? "Thinking…"
              : result.sources.length === 0
                ? "Searching your documents…"
                : "Reading the sources and writing the answer…")
          }
        />
      ) : failure ? (
        <p role="alert" className={`mt-2 text-[14px] ${errorText}`}>
          {failure}
        </p>
      ) : (
        <p className={`mt-2 text-[14px] ${muted}`}>
          {stopped ? "Stopped before an answer was written." : "No answer was generated. Try regenerating."}
        </p>
      )}
      {failure && result.answer && (
        <p role="alert" className={`mt-2 text-[13px] ${errorText}`}>
          {failure}
        </p>
      )}
      {offer && onAcceptOffer && !pending && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onAcceptOffer}
            disabled={offerDisabled}
            title={offerDisabled ? "Wait for the current reply to finish" : undefined}
            className={`${button} inline-flex items-center gap-1.5`}
          >
            {offer.mode === "report" ? <ScrollText size={13} /> : offer.mode === "edit" ? <FileEdit size={13} /> : <Table2 size={13} />}
            {offer.label}
          </button>
          <span className={`text-[12px] ${muted}`}>or rephrase your message for a normal answer</span>
        </div>
      )}
      {choices && onChoose && !pending && (
        <AgentChoices choices={choices} disabled={choicesDisabled} onChoose={onChoose} />
      )}
      {stopped && result.answer && (
        <p className={`font-mono mt-2 text-[11px] ${muted}`}>Stopped — this reply is incomplete and isn’t saved to History.</p>
      )}

      {result.files && result.files.length > 0 && (
        <div className="mt-3 space-y-2">
          {result.files.map((file) => (
            <GeneratedFileCard key={file.id} file={file} onDownload={onDownloadFile} onReview={onReviewChanges} />
          ))}
        </div>
      )}

      {result.cross_doc && (
        <div className="mt-5 border-t border-[var(--line)] pt-4">
          <p className={label}>Cross-document findings</p>
          <div className="mt-2">
            <Markdown onCitation={viewer ? openCrossCitation : undefined} preview={crossPreview}>
              {result.cross_doc.answer}
            </Markdown>
          </div>
        </div>
      )}

      {result.statistical && (
        <div className="mt-5 border-t border-[var(--line)] pt-4">
          <p className={label}>Statistical findings</p>
          <div className="mt-2">
            <Markdown>{result.statistical.answer}</Markdown>
          </div>
          {result.statistical.pairs && result.statistical.pairs.length > 0 && (
            <div className="mt-3">
              <CorrelationChart pairs={result.statistical.pairs} />
            </div>
          )}
          <pre className="font-mono mt-2 whitespace-pre-wrap rounded border border-[var(--line)] bg-[var(--locator-soft)] p-2.5 text-[11px]">
            {result.statistical.correlation_summary}
          </pre>
        </div>
      )}

      {result.graph && (
        <div className="mt-5 border-t border-[var(--line)] pt-4">
          <p className={label}>Relation chart</p>
          <div className="mt-2">
            <RelationChart graph={result.graph} />
          </div>
        </div>
      )}

      {!pending && (actions || sourceCount > 0) && (
        <div className="mt-5 flex items-center gap-2 border-t border-[var(--line)] pt-4">
          {actions}
          {sourceCount > 0 && (
            <button
              type="button"
              onClick={() => setShowSources(true)}
              className={`${buttonSecondary} ml-auto inline-flex items-center gap-1.5`}
            >
              <FileText size={13} /> Sources ({sourceCount})
            </button>
          )}
        </div>
      )}

      {/* Related questions: shown once the answer is done, and only where a click can ask them. */}
      {!pending && onSuggestion && (suggesting || (suggestions && suggestions.length > 0)) && (
        <div className="mt-4 border-t border-[var(--line)] pt-3">
          <p className={label}>Related questions</p>
          {suggesting && (!suggestions || suggestions.length === 0) ? (
            <p role="status" className={`mt-2 flex items-center gap-1.5 text-xs ${muted}`}>
              <Loader2 size={12} className="animate-spin" aria-hidden="true" /> Thinking of related questions…
            </p>
          ) : (
            <ul className="mt-2 flex flex-wrap gap-2">
              {suggestions?.map((text) => (
                <li key={text} className="max-w-full">
                  <button
                    type="button"
                    onClick={() => onSuggestion(text)}
                    disabled={suggestionsDisabled}
                    title="Ask this"
                    className="inline-flex max-w-full cursor-pointer items-center gap-1.5 rounded-full border border-[var(--line-strong)] px-3 py-1 text-left text-[13px] text-[var(--ink)] transition-colors hover:border-[var(--index)] hover:bg-[var(--index-soft)] hover:text-[var(--index)] disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    <CornerDownRight size={12} className="shrink-0 text-[var(--ink-soft)]" aria-hidden="true" />
                    <span className="min-w-0 break-words">{text}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {showSources && (
        <SourcesModal result={result} onClose={() => setShowSources(false)} onOpen={viewer ? openSource : undefined} />
      )}
    </div>
  );
}
