import {
  Check,
  Copy,
  Download,
  FileEdit,
  FilePlus,
  GitCompare,
  Loader2,
  RefreshCw,
  ScrollText,
  Sparkles,
  Square,
  Table2,
  Upload,
  X,
} from "lucide-react";
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type DragEvent,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { useSearchParams } from "react-router-dom";
import {
  api,
  ApiError,
  downloadExport,
  downloadGeneratedFile,
  type ExportFormat,
  isAbortError,
  type ActionOffer,
  type GeneratedFile,
  type QueryHistoryDetail,
  type QueryResult,
} from "../api/client";
import { ModeToggle } from "../components/ModeToggle";
import type { SheetOptions } from "../sheetOptions";
import { SIDEBAR_LEFT, useSidebar } from "../sidebarState";
import { AttachmentTray, STAGE_LABEL, isPending, type Attachment } from "../components/AttachmentTray";
import { ResultCard, shortenSource } from "../components/ResultCard";
import { hasMarkdownTable } from "../tables";
import { UPLOAD_ACCEPT, UPLOAD_TYPES_TEXT, skippedMessage, splitSupportedFiles } from "../uploadTypes";
import { useNow } from "../time";
import { actionButton, button, buttonSecondary, errorText, formatButton, glass, input, muted } from "../ui";

/** The downloads an answer offers: PDF and Word always, and the spreadsheet formats when it holds a table. */
const exportFormats = (answer: string): ExportFormat[] =>
  hasMarkdownTable(answer) ? ["pdf", "docx", "xlsx", "csv"] : ["pdf", "docx"];

/** Replies that get related questions underneath: answers and reports from the
 * documents (not keyword listings, direct chats, file edits or library lookups). */
const SUGGEST_ROUTES = new Set(["search", "report", "report_refine"]);

/** The question box stops growing at about six lines (px) and scrolls instead. */
const QUESTION_MAX_HEIGHT = 168;

/** A file still "Queued" this long (seconds) is probably not being picked up. */
const QUEUED_HINT_AFTER_S = 60;

// Attachments are remembered per chat so a refresh (or switching back to the
// chat) still shows them. Only id, name and attach time are stored; the live status is
// re-fetched, which also drops files a new chat has since deleted.
const attachmentsKey = (conversationId: string) => `doc:attachments:${conversationId}`;

// The chat (and its scope) last open on Ask. Coming back to Ask from another page lands on a bare
// /ask, which reopens this chat -- with its attached files -- instead of starting a new one. Only
// "New chat" (/ask?new=1) starts a new chat and clears the uploads.
const LAST_ASK_KEY = "doc:last-ask";

function loadLastAsk(): URLSearchParams | null {
  try {
    const raw = localStorage.getItem(LAST_ASK_KEY);
    const params = raw ? new URLSearchParams(raw) : null;
    return params?.get("c") ? params : null;
  } catch {
    return null;
  }
}

function saveLastAsk(params: URLSearchParams) {
  try {
    localStorage.setItem(LAST_ASK_KEY, params.toString());
  } catch {
    // storage unavailable: coming back to Ask just starts a new chat
  }
}

function loadAttachments(conversationId: string): Attachment[] {
  try {
    const raw = localStorage.getItem(attachmentsKey(conversationId));
    const parsed = raw ? (JSON.parse(raw) as { id: number; name: string; addedAt?: number }[]) : [];
    return parsed.map((p) => ({
      id: p.id,
      name: p.name,
      stage: "queued" as const,
      detail: null,
      addedAt: p.addedAt ?? Date.now(),
    }));
  } catch {
    return [];
  }
}

function saveAttachments(conversationId: string, list: Attachment[]) {
  try {
    const key = attachmentsKey(conversationId);
    if (list.length === 0) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(list.map((a) => ({ id: a.id, name: a.name, addedAt: a.addedAt }))));
  } catch {
    // storage unavailable (private mode, quota) — attachments just won't survive a refresh
  }
}

/** What the next question will search, right above the input: the sidebar's
 * Scope is easy to miss, and asking against the wrong scope gives a confusing
 * answer. Shown only when no files are attached (attached files are searched
 * exclusively, and say so themselves). */
function ScopeBar({
  scopeAll,
  folders,
  onRemoveFolder,
  onClearAll,
  onSearchAll,
  trailing,
}: {
  scopeAll: boolean;
  folders: string[];
  onRemoveFolder: (name: string) => void;
  onClearAll: () => void;
  onSearchAll: () => void;
  /** Sits at the right end of the line (the Full report toggle). */
  trailing?: ReactNode;
}) {
  const chip = "inline-flex items-center gap-1 rounded border px-2 py-0.5 text-xs";
  const active = `${chip} border-[var(--index)] bg-[var(--index-soft)] text-[var(--index)]`;
  const remove = "cursor-pointer rounded-sm hover:text-[var(--danger)]";
  return (
    <div role="group" aria-label="Search scope" className="flex flex-wrap items-center gap-1.5 text-xs">
      {scopeAll || folders.length > 0 ? (
        <>
          <span className={muted}>Searching:</span>
          {scopeAll ? (
            <span className={active}>
              All documents
              <button type="button" onClick={onClearAll} aria-label="Stop searching all documents" title="Stop searching documents" className={remove}>
                <X size={11} />
              </button>
            </span>
          ) : (
            folders.map((name) => (
              <span key={name} className={active}>
                {name}
                <button type="button" onClick={() => onRemoveFolder(name)} aria-label={`Stop searching ${name}`} title={`Remove ${name} from the search`} className={remove}>
                  <X size={11} />
                </button>
              </span>
            ))
          )}
        </>
      ) : (
        <>
          <span className={`${chip} border-[var(--locator)] bg-[var(--locator-soft)] text-[var(--locator)]`}>
            Direct chat · no documents are searched
          </span>
          <button
            type="button"
            onClick={onSearchAll}
            className="cursor-pointer text-[var(--index)] underline underline-offset-2 hover:opacity-80"
          >
            Search all documents instead
          </button>
        </>
      )}
      {trailing && <span className="ml-auto max-w-full">{trailing}</span>}
    </div>
  );
}

/** Why a file failed, and a nudge when one has sat in the queue too long —
 * the chips alone only truncate the reason into a tooltip. */
function AttachmentNotes({ attachments, onRetry }: { attachments: Attachment[]; onRetry: (id: number) => void }) {
  const anyQueued = attachments.some((a) => a.stage === "queued");
  const now = useNow(anyQueued);
  const bad = attachments.filter((a) => a.stage === "failed" || a.stage === "unsupported");
  const stuck = attachments.some(
    (a) => a.stage === "queued" && now - a.addedAt > QUEUED_HINT_AFTER_S * 1000,
  );
  if (bad.length === 0 && !stuck) return null;
  return (
    <div className="mb-2 space-y-0.5 text-xs">
      {bad.map((a) => (
        <p key={a.id} className={`flex flex-wrap items-center gap-x-2 gap-y-1 ${errorText}`}>
          <span>
            <span className="font-medium">{a.name}</span> — {a.detail ?? STAGE_LABEL[a.stage]}
          </span>
          {a.stage === "failed" && (
            <button
              type="button"
              onClick={() => onRetry(a.id)}
              className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-[var(--line-strong)] bg-[var(--surface)] px-2 py-0.5 font-sans text-[12px] font-medium text-[var(--ink)] transition-colors hover:border-[var(--ink)]"
            >
              <RefreshCw size={12} aria-hidden="true" /> Retry
            </button>
          )}
        </p>
      ))}
      {stuck && (
        <p className={muted}>
          Still waiting to start — the processing worker may be busy or not running.
        </p>
      )}
    </div>
  );
}

function yamlEscape(s: string): string {
  return s.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
}

/** The backend formats correlation findings as lines like "A vs B: r=0.92"
 * (see backend/app/search/correlate.py:format_correlation_matrix). Parses
 * those into a real markdown table — which pandoc/weasyprint render as a
 * styled <table> in the exported report — instead of dumping the raw text
 * into a code block. Falls back to the original text unchanged if nothing
 * matches (e.g. the "No strong correlations found" message). */
function correlationTable(summary: string): string {
  const rowPattern = /^(.+?) vs (.+?): r=(-?\d+\.\d+)$/;
  const rows = summary
    .split("\n")
    .map((line) => line.match(rowPattern))
    .filter((m): m is RegExpMatchArray => m !== null);

  if (rows.length === 0) return `\n${summary}\n`;

  let table = "\n| Variable A | Variable B | r |\n|---|---|---|\n";
  table += rows.map((m) => `| ${m[1]} | ${m[2]} | ${m[3]} |`).join("\n");
  return `${table}\n`;
}

/** Builds the exported report's markdown source. A YAML front-matter
 * block (title/subtitle/date) drives the "Docent" styled title
 * block in both the PDF (report.html) and docx (reference.docx)
 * templates — see backend/app/export/templates/ — instead of a plain
 * H1, so the exported file reads as a generated report rather than a
 * raw markdown dump. */
function buildMarkdown(result: QueryResult): string {
  const modes = ["Grounded answer"];
  if (result.cross_doc) modes.push("Cross-document correlation");
  if (result.statistical) modes.push("Statistical findings");

  const generated = new Date().toLocaleString(undefined, { dateStyle: "long", timeStyle: "short" });

  let md = "---\n";
  md += `title: "${yamlEscape(result.question)}"\n`;
  md += `subtitle: "${yamlEscape(modes.join(" · "))}"\n`;
  md += `date: "${yamlEscape(generated)}"\n`;
  md += "---\n\n";

  md += `## Answer\n\n${result.answer}\n`;
  if (!result.grounded) {
    md += "\n> No matching documents were found for this question — treat the answer as unverified.\n";
  }

  if (result.sources.length > 0) {
    md += `\n### Sources\n\n${result.sources.map((s, i) => `${i + 1}. ${shortenSource(s)}`).join("\n")}\n`;
  }
  if (result.cross_doc) {
    md += `\n## Cross-document findings\n\n${result.cross_doc.answer}\n`;
    md += `\n### Sources\n\n${result.cross_doc.sources.map((s, i) => `${i + 1}. ${shortenSource(s)}`).join("\n")}\n`;
  }
  if (result.statistical) {
    md += `\n## Statistical findings\n\n${result.statistical.answer}\n`;
    md += correlationTable(result.statistical.correlation_summary);
  }
  return md;
}

function slugForFilename(question: string): string {
  return question.trim().slice(0, 60) || "query-result";
}

/** A stored history row has the same fields a fresh QueryResult does,
 * plus history bookkeeping (id, chat_only, filter_folders, ...) — this
 * strips it down to just what the thread needs to redisplay the turn. */
function historyDetailToEntry(
  d: QueryHistoryDetail,
): { id: string; result: QueryResult; chatOnly: boolean; folders: string[]; route?: string } {
  return {
    id: crypto.randomUUID(),
    result: {
      question: d.question,
      answer: d.answer,
      sources: d.sources,
      grounded: d.grounded,
      cross_doc: d.cross_doc,
      statistical: d.statistical,
      graph: d.graph ?? null,
      files: d.files ?? [],
      history_id: d.id,
      suggestions: d.suggestions ?? [],
      steps: d.steps ?? [],
    },
    chatOnly: d.chat_only,
    folders: d.filter_folders,
    route: d.route || undefined,
  };
}

/** The search term(s) of a keyword lookup, without the quotes the user may have typed. */
function keywordTerm(question: string): string {
  return question.trim().replace(/^["“'‘`](.+?)["”'’`]$/, "$1");
}

export function Ask() {
  const { collapsed: collapsedSidebar } = useSidebar();
  const [question, setQuestion] = useState("");
  // Scope (All/folders) and which chat this is live in the URL, not
  // local state — Sidebar.tsx owns the Scope UI and the chat list now
  // (they're siblings of this page under Layout, see App.tsx), so the
  // URL is the shared channel between them instead of a prop/context.
  const [searchParams, setSearchParams] = useSearchParams();
  const conversationId = searchParams.get("c");
  const scopeAll = searchParams.get("all") === "1";
  const selectedFolders = (searchParams.get("folders") ?? "").split(",").filter(Boolean);

  // ChatGPT-style thread: every answered question stays on screen, oldest
  // first, instead of being replaced by the next one — only the question
  // input itself clears after a submit. `folders` is the scope each turn
  // actually ran with, kept per-entry (not read from current state) so
  // Regenerate replays the same scope even if Scope has changed since.
  const [thread, setThread] = useState<
    {
      id: string;
      result: QueryResult;
      chatOnly: boolean;
      folders: string[];
      fileIds?: number[];
      statusText?: string;
      /** How the backend made this reply: "keyword", "search", "chat", "edit", "catalog". */
      route?: string;
      /** The user pressed Stop before the reply finished. */
      stopped?: boolean;
      /** Why no reply could be written (no chat model, server unreachable, ...), shown on the card. */
      failure?: string;
      /** A full report, spreadsheet or edit the assistant offers; started with one click. */
      offer?: ActionOffer;
      /** The offer was started (its button is then hidden). */
      offerTaken?: boolean;
      /** Answers offered to the file agent's question. */
      choices?: string[];
      /** Related questions for this answer are being thought of. */
      suggesting?: boolean;
    }[]
  >(
    [],
  );
  const [loading, setLoading] = useState(false);
  // Cancels the reply being streamed (the Stop button, or Escape in the input).
  const abortRef = useRef<AbortController | null>(null);
  // The report job a worker is running for the reply being streamed (Stop cancels it too).
  const jobIdRef = useRef<string | null>(null);
  const questionRef = useRef<HTMLTextAreaElement>(null);
  const [downloading, setDownloading] = useState<{ id: string; fmt: ExportFormat } | null>(null);
  const [regeneratingId, setRegeneratingId] = useState<string | null>(null);
  const [comparingId, setComparingId] = useState<string | null>(null);
  // a reply is being written: a new question, or a regenerate
  const busy = loading || regeneratingId !== null;
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  // The Full report toggle: the next message reads every document in scope.
  const [reportMode, setReportMode] = useState(false);
  // The Edit file toggle: the next message is an instruction for the attached file.
  const [editMode, setEditMode] = useState(false);
  // The Correlate toggle: the next message's answer also compares the documents it drew on, across each other.
  const [correlateMode, setCorrelateMode] = useState(false);
  // The Make file toggle: the file agent makes a Word, PDF or Excel file from the next message.
  const [documentMode, setDocumentMode] = useState(false);
  // something to read: files attached to this chat, or a folder / everything under Scope
  const hasDocuments = attachments.length > 0 || scopeAll || selectedFolders.length > 0;
  // Mirror of `attachments` for the status poll, which outlives renders.
  const attachmentsRef = useRef<Attachment[]>([]);
  // Bumped to cancel an in-flight status poll (new upload, chat switch, unmount).
  const uploadPollRef = useRef(0);
  const [dragging, setDragging] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const threadEndRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLDivElement>(null);
  const [composerHeight, setComposerHeight] = useState(0);

  // The composer is position:fixed, so it's taken out of normal document
  // flow — a static padding guess doesn't track its real height, which
  // changes (upload notice, drag-over hint). Measured directly so the
  // thread always gets exactly the clearance it needs above it.
  useEffect(() => {
    const composer = composerRef.current;
    if (!composer) return;
    // offsetHeight, not entry.contentRect — contentRect excludes an
    // element's own padding/border, under-reporting its true rendered
    // height by exactly that much, which previously left a ~30px gap
    // where content was still hidden behind the composer at full scroll.
    const observer = new ResizeObserver(() => setComposerHeight(composer.offsetHeight));
    observer.observe(composer);
    return () => observer.disconnect();
  }, []);

  // A fresh visit to /ask (no ?c=) gets a new conversation id right
  // away — generated client-side, no server round-trip needed to
  // "start" a chat, it just becomes real the moment the first question
  // is recorded under it. Sidebar.tsx's "New chat" link is just a link
  // to bare /ask, which lands here again and repeats this.
  const startNewChat = searchParams.get("new") === "1";
  useEffect(() => {
    if (conversationId && !startNewChat) {
      saveLastAsk(searchParams);
      return;
    }
    if (!startNewChat) {
      // back on Ask from another page: reopen the chat that was open, attachments and all
      const last = loadLastAsk();
      if (last) {
        setSearchParams(last, { replace: true });
        return;
      }
    }
    // "New chat": starts with no attachments. Uploads belong to the chat they were
    // added in, so the uploads folder is emptied here (and only here).
    if (startNewChat) api.clearUploads().catch(() => {});
    const next = new URLSearchParams(searchParams);
    next.delete("new");
    next.set("c", crypto.randomUUID());
    setSearchParams(next, { replace: true });
  }, [conversationId, startNewChat, searchParams, setSearchParams]);

  // Restore this conversation's thread from server-side history —
  // otherwise it's only in-memory and would vanish on every refresh or
  // every switch between chats in the sidebar, even though every turn
  // is already recorded via record_query.
  useEffect(() => {
    if (!conversationId) return;
    setThread([]);
    api.listQueryHistoryDetail(100, conversationId).then(
      (r) => setThread(r.queries.map(historyDetailToEntry).reverse()),
      () => {}, // history is a nice-to-have on load; a failure here shouldn't block Ask
    );
  }, [conversationId]);

  useEffect(() => {
    // "smooth" here would re-trigger on every token while an answer
    // streams in (thread updates once per token — see streamInto below),
    // and overlapping smooth-scroll animations cancel each other out
    // before reaching the bottom, leaving the view stuck mid-answer.
    // Instant scroll has no animation to interrupt, so it reliably lands
    // at the true bottom on every update.
    threadEndRef.current?.scrollIntoView({ behavior: "instant", block: "end" });
  }, [thread]);

  useEffect(() => {
    attachmentsRef.current = attachments;
  }, [attachments]);

  // The chat on screen now; an upload that finishes after a switch must not land in the new chat.
  const conversationRef = useRef(conversationId);
  useEffect(() => {
    conversationRef.current = conversationId;
  }, [conversationId]);

  // Every change goes through here so it is also saved for this chat.
  const updateAttachments = (change: (prev: Attachment[]) => Attachment[]) => {
    setAttachments((prev) => {
      const next = change(prev);
      attachmentsRef.current = next;
      if (conversationId) saveAttachments(conversationId, next);
      return next;
    });
  };

  // Polls the status of ALL of this chat's attachments (queued -> reading ->
  // indexing -> ready) until none are pending. Files that no longer exist on
  // the server (cleared by a new chat) are dropped from the list.
  const followAttachments = async () => {
    const myPoll = ++uploadPollRef.current;
    for (let attempt = 0; attempt < 400; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, attempt === 0 ? 600 : 1500));
      if (uploadPollRef.current !== myPoll) return;
      const ids = attachmentsRef.current.map((a) => a.id);
      if (ids.length === 0) return;
      try {
        const status = await api.uploadStatus(ids);
        if (uploadPollRef.current !== myPoll) return;
        const byId = new Map(status.files.map((f) => [f.id, f]));
        updateAttachments((prev) =>
          prev
            .filter((a) => byId.has(a.id))
            .map((a) => ({ ...a, stage: byId.get(a.id)!.stage, detail: byId.get(a.id)!.detail })),
        );
        if (status.done) return;
      } catch {
        // transient (server restarting, network blip) — keep polling
      }
    }
  };

  // Switching to (or reloading) a chat: restore its attachments and refresh
  // their status. Also stops any poll that belonged to the previous chat.
  useEffect(() => {
    uploadPollRef.current += 1;
    setUploadError(null);
    // a mode belongs to the chat it was chosen in
    setReportMode(false);
    setEditMode(false);
    setCorrelateMode(false);
    setDocumentMode(false);
    if (!conversationId) {
      setAttachments([]);
      attachmentsRef.current = [];
      return;
    }
    const stored = loadAttachments(conversationId);
    setAttachments(stored);
    attachmentsRef.current = stored;
    if (stored.length > 0) void followAttachments();
    // followAttachments only reads refs and conversationId (this effect's own dependency)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationId]);

  useEffect(() => {
    const poll = uploadPollRef;
    return () => {
      poll.current += 1;
    };
  }, []);

  // A failed upload is sent through conversion again (after the cause is fixed, such as a converter
  // that was down); its chip goes back to "queued" and is followed like a new upload.
  const retryAttachment = async (id: number) => {
    setUploadError(null);
    try {
      await api.reprocessDocuments([id]);
    } catch (err) {
      setUploadError(err instanceof ApiError ? err.message : String(err));
      return;
    }
    updateAttachments((prev) =>
      prev.map((a) => (a.id === id ? { ...a, stage: "queued", detail: null, addedAt: Date.now() } : a)),
    );
    void followAttachments();
  };

  const removeAttachment = (id: number) => {
    updateAttachments((prev) => prev.filter((a) => a.id !== id));
    api.deleteUpload(id).catch(() => {});
  };

  // Removes every file attached to this chat. Deletes exactly this chat's
  // files (not the whole uploads folder), so another open chat keeps its own.
  const clearAttachments = () => {
    const ids = attachmentsRef.current.map((a) => a.id);
    updateAttachments(() => []);
    setUploadError(null);
    void Promise.allSettled(ids.map((id) => api.deleteUpload(id)));
  };

  const handleFilesPicked = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    const { supported: files, skipped } = splitSupportedFiles(Array.from(fileList));
    if (fileInputRef.current) fileInputRef.current.value = "";
    // dropped files bypass the picker's filter, so unsupported ones are left out here
    if (files.length === 0) {
      setUploadError(skippedMessage(skipped));
      return;
    }

    const chatId = conversationId;
    setUploading(true);
    setUploadError(skipped.length > 0 ? skippedMessage(skipped) : null);
    try {
      const r = await api.uploadFiles(files);
      if (r.file_ids.length === 0) {
        setUploadError("None of those files could be added.");
        return;
      }
      // the status call gives each new file's name and first stage
      const status = await api.uploadStatus(r.file_ids);
      const added: Attachment[] = status.files.map((f) => ({
        id: f.id,
        name: f.name,
        stage: f.stage,
        detail: f.detail,
        addedAt: Date.now(),
      }));
      const merge = (prev: Attachment[]) => {
        const known = new Set(prev.map((a) => a.id));
        return [...prev, ...added.filter((a) => !known.has(a.id))];
      };
      // Saved for the chat the files were added in straight away: if the user has gone to another
      // page (or chat) meanwhile, the files are still there when they come back.
      if (chatId) saveAttachments(chatId, merge(loadAttachments(chatId)));
      if (conversationRef.current !== chatId) return;
      updateAttachments(merge);
      void followAttachments();
    } catch (err) {
      setUploadError(err instanceof ApiError ? `${err.status}: ${err.message}` : String(err));
    } finally {
      setUploading(false);
    }
  };

  // Shared by both a fresh question and a regenerate: streams tokens
  // into whichever entry already exists at entryId, updating it in
  // place as meta/token/extra/done events arrive (see client.ts's
  // queryStream and backend app/main.py:query_stream_endpoint).
  const streamInto = async (
    entryId: string,
    question: string,
    folders: string[],
    chatOnly: boolean,
    fileIds: number[] = [],
    beforeHistoryId?: number,
    mode?: "report" | "edit" | "spreadsheet" | "correlate" | "document" | "report_confirmed" | "task_confirmed",
    sheet?: SheetOptions,
  ) => {
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      await runStream(entryId, question, folders, chatOnly, fileIds, beforeHistoryId, controller.signal, mode, sheet);
    } catch (err) {
      // Stop is not a failure: keep what was written so far and say it was cut short
      if (isAbortError(err)) {
        setThread((prev) => prev.map((t) => (t.id === entryId ? { ...t, stopped: true, statusText: undefined } : t)));
        return;
      }
      // Anything else is shown on this reply's card, where the user is looking -- not at the top
      // of a long chat, scrolled out of view.
      const failure = err instanceof Error ? err.message : String(err);
      setThread((prev) => prev.map((t) => (t.id === entryId ? { ...t, failure, statusText: undefined } : t)));
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      jobIdRef.current = null;
    }
  };

  const runStream = async (
    entryId: string,
    question: string,
    folders: string[],
    chatOnly: boolean,
    fileIds: number[],
    beforeHistoryId: number | undefined,
    signal: AbortSignal,
    mode?: "report" | "edit" | "spreadsheet" | "correlate" | "document" | "report_confirmed" | "task_confirmed",
    sheet?: SheetOptions,
  ) => {
    // what the finished reply turned out to be, for the related questions asked for afterwards
    const got = { answer: "", sources: [] as string[], route: "", historyId: undefined as number | undefined };
    await api.queryStream(
      question,
      { folders, chatOnly, fileIds, conversationId: conversationId ?? undefined, beforeHistoryId, mode, sheet },
      {
        onMeta: (meta) => {
          got.sources = meta.sources;
          setThread((prev) =>
            prev.map((t) =>
              t.id === entryId ? { ...t, result: { ...t.result, sources: meta.sources, grounded: meta.grounded } } : t,
            ),
          );
        },
        onToken: (text) => {
          got.answer += text;
          setThread((prev) =>
            prev.map((t) => (t.id === entryId ? { ...t, result: { ...t.result, answer: t.result.answer + text } } : t)),
          );
        },
        onExtra: (extra) =>
          setThread((prev) =>
            prev.map((t) =>
              t.id === entryId
                ? {
                    ...t,
                    result: { ...t.result, cross_doc: extra.cross_doc, statistical: extra.statistical, graph: extra.graph ?? null },
                  }
                : t,
            ),
          ),
        onDone: (historyId) => {
          got.historyId = historyId;
          setThread((prev) =>
            prev.map((t) => (t.id === entryId ? { ...t, result: { ...t.result, history_id: historyId } } : t)),
          );
        },
        // what the app decided to do, and its progress (shown in the loader)
        onRoute: (route) => {
          got.route = route.action;
          setThread((prev) =>
            prev.map((t) => (t.id === entryId ? { ...t, statusText: route.label || undefined, route: route.action } : t)),
          );
        },
        onStatus: (text) =>
          setThread((prev) => prev.map((t) => (t.id === entryId ? { ...t, statusText: text } : t))),
        onJob: (jobId) => {
          jobIdRef.current = jobId;
        },
        // the file agent's progress: a step is updated in place when it ends
        onStep: (step) =>
          setThread((prev) =>
            prev.map((t) => {
              if (t.id !== entryId) return t;
              const steps = t.result.steps ?? [];
              const known = steps.some((s) => s.id === step.id);
              return {
                ...t,
                result: { ...t.result, steps: known ? steps.map((s) => (s.id === step.id ? step : s)) : [...steps, step] },
              };
            }),
          ),
        onChoices: (asked) =>
          setThread((prev) => prev.map((t) => (t.id === entryId ? { ...t, choices: asked.choices } : t))),
        // a file the assistant created: show its card and save it right away
        onFile: (file) => {
          setThread((prev) =>
            prev.map((t) =>
              t.id === entryId ? { ...t, result: { ...t.result, files: [...(t.result.files ?? []), file] } } : t,
            ),
          );
          saveGeneratedFile(file);
        },
        onOffer: (offer) =>
          setThread((prev) => prev.map((t) => (t.id === entryId ? { ...t, offer, offerTaken: false } : t))),
      },
      signal,
    );
    // The reply is complete (a Stop or an error never gets here). Related questions are
    // asked for separately, so they never hold up the answer.
    if (SUGGEST_ROUTES.has(got.route) && got.answer.trim() && got.sources.length > 0) {
      void offerFollowUps(entryId, question, got.answer, got.sources, got.historyId);
    }
  };

  // Five related questions under a finished answer. A failure just means none are shown.
  const offerFollowUps = async (
    entryId: string,
    question: string,
    answer: string,
    sources: string[],
    historyId: number | undefined,
  ) => {
    const update = (patch: { suggesting?: boolean; suggestions?: string[] }) =>
      setThread((prev) =>
        prev.map((t) =>
          t.id === entryId
            ? {
                ...t,
                suggesting: patch.suggesting ?? t.suggesting,
                result: patch.suggestions ? { ...t.result, suggestions: patch.suggestions } : t.result,
              }
            : t,
        ),
      );
    update({ suggesting: true });
    try {
      const r = await api.suggestFollowUps(question, answer, sources, historyId);
      update({ suggesting: false, suggestions: r.suggestions });
    } catch {
      update({ suggesting: false });
    }
  };

  const handleStop = () => {
    abortRef.current?.abort();
    // a report running in a worker would carry on without the tab, so tell it to stop
    const jobId = jobIdRef.current;
    jobIdRef.current = null;
    if (jobId) void api.cancelReportJob(jobId).catch(() => {});
  };

  // Browsers may ask before the first automatic download; the file card's button covers that.
  // Rebuilds an edited file with only the changes the user kept, and swaps the new card in.
  const reviewChanges = async (entryId: string, file: GeneratedFile, accepted: number[]) => {
    try {
      const updated = await api.updateFileChanges(file.id, accepted);
      setThread((prev) =>
        prev.map((t) =>
          t.id === entryId
            ? { ...t, result: { ...t.result, files: (t.result.files ?? []).map((f) => (f.id === updated.id ? updated : f)) } }
            : t,
        ),
      );
    } catch (err) {
      setError(err instanceof ApiError ? `${err.status}: ${err.message}` : "Couldn't update the file.");
    }
  };

  const saveGeneratedFile = (file: GeneratedFile) => {
    downloadGeneratedFile(file).catch((err) =>
      setError(err instanceof ApiError ? `${err.status}: ${err.message}` : "Couldn't save the generated file."),
    );
  };

  // Adds a new turn to the thread and streams its reply.
  const askNew = async (
    askedQuestion: string,
    folders: string[],
    chatOnly: boolean,
    fileIds: number[],
    mode?: "report" | "edit" | "spreadsheet" | "correlate" | "document" | "report_confirmed" | "task_confirmed",
    sheet?: SheetOptions,
  ) => {
    const entryId = crypto.randomUUID();

    setLoading(true);
    setError(null);
    setThread((prev) => [
      ...prev,
      {
        id: entryId,
        result: { question: askedQuestion, answer: "", sources: [], grounded: false, cross_doc: null, statistical: null },
        chatOnly,
        folders,
        fileIds,
      },
    ]);

    try {
      await streamInto(entryId, askedQuestion, folders, chatOnly, fileIds, undefined, mode, sheet);
    } catch (err) {
      setError(err instanceof ApiError ? `${err.status}: ${err.message}` : String(err));
    } finally {
      setLoading(false);
    }
  };

  // The input grows with what is typed (up to ~6 lines, then scrolls) and
  // shrinks back after sending.
  const fitQuestionBox = () => {
    const el = questionRef.current;
    if (!el) return;
    // Empty: the minimum height. Measuring would count a placeholder that wraps in a
    // narrow box, and leave the box tall once it is wide again.
    if (!el.value) {
      el.style.height = "";
      return;
    }
    el.style.height = "auto";
    const borders = el.offsetHeight - el.clientHeight; // scrollHeight leaves them out
    el.style.height = `${Math.min(el.scrollHeight + borders, QUESTION_MAX_HEIGHT)}px`;
  };
  useLayoutEffect(fitQuestionBox, [question]);
  // text wraps differently when the window is resized (or first laid out narrow)
  useEffect(() => {
    const el = questionRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    let width = el.clientWidth;
    const observer = new ResizeObserver(() => {
      if (el.clientWidth === width) return;
      width = el.clientWidth;
      fitQuestionBox();
    });
    observer.observe(el);
    return () => observer.disconnect();
    // fitQuestionBox only reads the textarea through its ref
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Enter sends, Shift+Enter starts a new line, Escape stops a reply in progress.
  // (Enter while an input method is composing text must stay with the input method.)
  const handleQuestionKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (question.trim() && !busy) e.currentTarget.form?.requestSubmit();
    } else if (e.key === "Escape" && busy) {
      handleStop();
    }
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!question.trim()) return;
    if (attachments.some(isPending)) {
      setError("Your files are still being processed — ask again in a moment.");
      return;
    }
    const askedQuestion = question;
    // With files attached, the question searches exactly those files.
    const fileIds = attachments.filter((a) => a.stage === "ready").map((a) => a.id);
    const chatOnly = fileIds.length === 0 && !scopeAll && selectedFolders.length === 0;
    // the chosen mode stays on for the next messages until it is switched off (or the chat changes)
    const mode =
      documentMode
        ? "document"
        : editMode && fileIds.length > 0
        ? "edit"
          : reportMode && hasDocuments
            ? "report"
            : correlateMode && hasDocuments
              ? "correlate"
              : undefined;
    setQuestion("");
    await askNew(askedQuestion, selectedFolders, chatOnly, fileIds, mode);
  };

  // A keyword lookup lists where a term appears without a model. This asks the
  // model to write up what those documents say about it, in the same scope the
  // lookup ran with. The sentence has more than two words, so it is routed as a
  // question and not read as another keyword lookup.
  // Asks a new question in the same scope (folders or files) as an earlier turn.
  const askInSameScope = (entryId: string, question: string) => {
    const entry = thread.find((t) => t.id === entryId);
    if (!entry) return;
    const fileIds =
      entry.fileIds ??
      (entry.chatOnly || entry.folders.length > 0
        ? []
        : attachments.filter((a) => a.stage === "ready").map((a) => a.id));
    void askNew(question, entry.folders, entry.chatOnly, fileIds);
  };

  // Starts what the assistant offered (a full report, a spreadsheet, an edit) on the same files or folders
  // the offer was made for, as a new turn -- the same as sending the message with that toggle on.
  const acceptOffer = (entryId: string) => {
    const entry = thread.find((t) => t.id === entryId);
    const offer = entry?.offer;
    if (!entry || !offer || entry.offerTaken) return;
    const fileIds =
      entry.fileIds ??
      (entry.chatOnly || entry.folders.length > 0 ? [] : attachments.filter((a) => a.stage === "ready").map((a) => a.id));
    setThread((prev) => prev.map((t) => (t.id === entryId ? { ...t, offerTaken: true } : t)));
    const sheet =
      offer.mode === "spreadsheet" ? { columns: offer.columns, rows: offer.rows ?? undefined } : undefined;
    void askNew(offer.question, entry.folders, entry.chatOnly, fileIds, offer.mode, sheet);
  };

  const handleSummarize = (entryId: string) => {
    const entry = thread.find((t) => t.id === entryId);
    if (!entry) return;
    askInSameScope(entryId, `Summarize what the documents say about "${keywordTerm(entry.result.question)}"`);
  };

  const handleRegenerate = async (entryId: string) => {
    const entry = thread.find((t) => t.id === entryId);
    if (!entry) return;
    setRegeneratingId(entryId);
    setError(null);
    setThread((prev) =>
      prev.map((t) =>
        t.id === entryId
          ? { ...t, statusText: undefined, route: undefined, stopped: false, failure: undefined, offer: undefined, choices: undefined, suggesting: false, result: { ...t.result, answer: "", sources: [], grounded: false, cross_doc: null, statistical: null, files: [], steps: [], suggestions: [] } }
          : t,
      ),
    );
    try {
      // entries restored from history don't remember their files: if they were
      // asked against the chat's attachments (no folders, not chat-only), use
      // the current ones
      const fileIds =
        entry.fileIds ??
        (entry.chatOnly || entry.folders.length > 0
          ? []
          : attachments.filter((a) => a.stage === "ready").map((a) => a.id));
      // an edit continues from the reply before this one, never from this reply's own file
      // a regenerated report is a report again, whatever its wording
      // a report (or the plan shown before one) is regenerated as a confirmed report: the user already saw the plan
      const mode =
        entry.route === "report" || entry.route === "report_plan"
          ? "report_confirmed"
          : entry.route === "edit"
            ? "edit"
            : entry.route === "task_plan"
              ? "task_confirmed"
              : undefined;
      await streamInto(entryId, entry.result.question, entry.folders, entry.chatOnly, fileIds, entry.result.history_id, mode);
    } catch (err) {
      setError(err instanceof ApiError ? `${err.status}: ${err.message}` : String(err));
    } finally {
      setRegeneratingId(null);
    }
  };

  // Cross-document findings on request: how the matching documents relate to
  // each other. Saved with the stored reply, so a restored chat still shows it.
  const handleCompare = async (entryId: string) => {
    const entry = thread.find((t) => t.id === entryId);
    if (!entry) return;
    setComparingId(entryId);
    setError(null);
    try {
      const fileIds =
        entry.fileIds ??
        (entry.chatOnly || entry.folders.length > 0
          ? []
          : attachments.filter((a) => a.stage === "ready").map((a) => a.id));
      const r = await api.compareAcrossDocuments(entry.result.question, {
        folders: entry.folders,
        fileIds,
        historyId: entry.result.history_id,
      });
      if (!r.cross_doc) {
        setError("Fewer than two documents matched this question closely enough to compare.");
        return;
      }
      const crossDoc = r.cross_doc;
      setThread((prev) => prev.map((t) => (t.id === entryId ? { ...t, result: { ...t.result, cross_doc: crossDoc } } : t)));
    } catch (err) {
      setError(err instanceof ApiError ? `${err.status}: ${err.message}` : String(err));
    } finally {
      setComparingId(null);
    }
  };

  const handleCopy = async (entryId: string, answer: string) => {
    try {
      await navigator.clipboard.writeText(answer);
      setCopiedId(entryId);
      setTimeout(() => setCopiedId((id) => (id === entryId ? null : id)), 1500);
    } catch {
      // clipboard permission denied or unavailable — not worth surfacing an error for
    }
  };

  const handleDragOver = (e: DragEvent) => {
    e.preventDefault();
    if (e.dataTransfer.types.includes("Files")) setDragging(true);
  };

  const handleDragLeave = (e: DragEvent) => {
    e.preventDefault();
    if (e.currentTarget === e.target) setDragging(false);
  };

  const handleDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragging(false);
    handleFilesPicked(e.dataTransfer.files);
  };

  // The scope lives in the URL (?all=1, ?folders=a,b) so the sidebar and this
  // page share it; these change it from the chips above the input.
  const changeScope = (change: (next: URLSearchParams) => void) => {
    const next = new URLSearchParams(searchParams);
    change(next);
    setSearchParams(next, { replace: true });
  };
  const removeFolderFromScope = (name: string) =>
    changeScope((next) => {
      const remaining = selectedFolders.filter((f) => f !== name);
      if (remaining.length > 0) next.set("folders", remaining.join(","));
      else next.delete("folders");
    });
  const clearScope = () =>
    changeScope((next) => {
      next.delete("all");
      next.delete("folders");
    });
  const searchAllDocuments = () =>
    changeScope((next) => {
      next.delete("folders");
      next.set("all", "1");
    });

  const handleDownload = async (entryId: string, result: QueryResult, fmt: ExportFormat) => {
    setDownloading({ id: entryId, fmt });
    setError(null);
    try {
      await downloadExport(buildMarkdown(result), slugForFilename(result.question), fmt, result.history_id);
    } catch (err) {
      setError(err instanceof ApiError ? `${err.status}: ${err.message}` : String(err));
    } finally {
      setDownloading(null);
    }
  };

  // The Full report toggle sits at the right end of the line above the input: beside
  // the scope chips, or beside "Questions search only these files" when files are attached.
  const hasFiles = attachments.some((a) => a.stage === "ready");
  const reportToggle = (
    <div className="flex flex-wrap items-center gap-1.5">
      <ModeToggle
        label="Make file"
        tone="edit"
        Icon={FilePlus}
        help="Make a Word, PDF or Excel file, styled as your message asks, from the text you give or the documents in scope"
        on={documentMode}
        disabled={busy}
        disabledReason="Wait for the current reply to finish"
        onToggle={() => {
          setDocumentMode((v) => !v);
          setEditMode(false);
          setReportMode(false);
          setCorrelateMode(false);
        }}
      />
      <ModeToggle
        label="Edit file"
        tone="edit"
        Icon={FileEdit}
        help="Change the attached file as your message says (its wording, its look, or both) and get a new file to download"
        on={editMode && hasFiles}
        disabled={!hasFiles || busy}
        disabledReason={busy ? "Wait for the current reply to finish" : "Attach a file to edit"}
        onToggle={() => {
          setEditMode((v) => !v);
          setDocumentMode(false);
          setReportMode(false);
          setCorrelateMode(false);
          setDocumentMode(false);
        }}
      />
      <ModeToggle
        label="Full report"
        tone="report"
        Icon={ScrollText}
        help="Read every passage of the documents in scope and write a complete report (takes longer than a normal answer)"
        on={reportMode && hasDocuments}
      disabled={!hasDocuments || busy}
      disabledReason={
        busy
          ? "Wait for the current reply to finish"
          : "Choose a folder under Scope, or attach files, to write a report from"
      }
      onToggle={() => {
        setReportMode((v) => !v);
        setDocumentMode(false);
        setEditMode(false);
        setCorrelateMode(false);
        setDocumentMode(false);
      }}
    />
    <ModeToggle
      label="Correlate"
      tone="correlate"
      Icon={GitCompare}
      help="Answer as usual, then compare the documents that answer drew on: how they relate, where they contradict each other, what trends run through them"
      on={correlateMode && hasDocuments}
      disabled={!hasDocuments || busy}
      disabledReason={
        busy
          ? "Wait for the current reply to finish"
          : "Choose a folder under Scope, or attach files, to correlate"
      }
      onToggle={() => {
        setCorrelateMode((v) => !v);
        setDocumentMode(false);
        setEditMode(false);
        setReportMode(false);
      }}
    />
    </div>
  );

  return (
    <>
      <div style={{ paddingBottom: composerHeight + 24 }}>
        <div className="min-w-0 space-y-5">
          {error && <p className={errorText}>{error}</p>}

          {thread.map((entry, index) => (
            // The question sits on the right as a chat bubble; the answer card below stays on the left
            // (its width is capped by the [&>:last-child] rule so the two sides read as different speakers).
            <div key={entry.id} className="space-y-3 [&>:last-child]:max-w-4xl">
              <div className="group flex items-center justify-end gap-1.5">
                <button
                  title="Copy prompt"
                  aria-label="Copy prompt"
                  onClick={() => handleCopy(`${entry.id}:prompt`, entry.result.question)}
                  className="rounded-md p-1.5 text-[var(--ink-soft)] opacity-0 transition-opacity group-hover:opacity-100 hover:text-[var(--ink)] focus-visible:opacity-100 [@media(hover:none)]:opacity-100"
                >
                  {copiedId === `${entry.id}:prompt` ? <Check size={13} /> : <Copy size={13} />}
                </button>
                <p className="max-w-[85%] rounded-2xl rounded-br-md bg-[var(--index-soft)] px-4 py-2.5 text-[14px] leading-relaxed break-words whitespace-pre-wrap text-[var(--ink)] sm:max-w-[70%]">
                  {entry.result.question}
                </p>
              </div>
              <ResultCard
                result={entry.result}
                chatOnly={entry.chatOnly}
                pending={(loading && index === thread.length - 1) || regeneratingId === entry.id}
                statusText={entry.statusText}
                route={entry.route}
                stopped={entry.stopped}
                failure={entry.failure}
                offer={entry.offerTaken ? undefined : entry.offer}
                onAcceptOffer={() => acceptOffer(entry.id)}
                offerDisabled={busy}
                // only the newest question can be answered
                choices={index === thread.length - 1 ? entry.choices : undefined}
                choicesDisabled={busy}
                onChoose={(choice) => askInSameScope(entry.id, choice)}
                // related questions only under the newest answer: older ones are stale noise
                suggestions={index === thread.length - 1 ? entry.result.suggestions : undefined}
                suggesting={index === thread.length - 1 && !!entry.suggesting}
                suggestionsDisabled={busy}
                onSuggestion={index === thread.length - 1 ? (text) => askInSameScope(entry.id, text) : undefined}
                onDownloadFile={saveGeneratedFile}
                onReviewChanges={(file, accepted) => reviewChanges(entry.id, file, accepted)}
                actions={
                  <>
                    {entry.route === "report_plan" && (
                      <button
                        title="Read the documents that mention it and write the full report"
                        onClick={() => handleRegenerate(entry.id)}
                        disabled={loading || regeneratingId !== null}
                        className={`${buttonSecondary} inline-flex items-center gap-1.5`}
                      >
                        <ScrollText size={12} /> Read them all
                      </button>
                    )}
                    {entry.route === "task_plan" && index === thread.length - 1 && (
                      <button
                        title="Read these documents and build the file"
                        onClick={() => handleRegenerate(entry.id)}
                        disabled={busy}
                        className={`${buttonSecondary} inline-flex items-center gap-1.5`}
                      >
                        <Table2 size={12} /> Build it
                      </button>
                    )}
                    {entry.route === "keyword" && (
                      <button
                        title="Ask the AI model to summarize what these documents say about this term"
                        onClick={() => handleSummarize(entry.id)}
                        disabled={loading || regeneratingId !== null}
                        className={`${buttonSecondary} inline-flex items-center gap-1.5`}
                      >
                        <Sparkles size={12} /> Summarize these
                      </button>
                    )}
                    {!entry.chatOnly &&
                      (entry.route === "search" || (!entry.route && entry.result.grounded)) &&
                      !entry.result.cross_doc &&
                      entry.result.sources.length >= 2 && (
                        <button
                          title="Ask the AI model how these documents relate to each other"
                          onClick={() => handleCompare(entry.id)}
                          disabled={comparingId !== null || loading || regeneratingId !== null}
                          className={`${buttonSecondary} inline-flex items-center gap-1.5`}
                        >
                          {comparingId === entry.id ? (
                            <Loader2 size={12} className="animate-spin" />
                          ) : (
                            <GitCompare size={12} />
                          )}
                          {comparingId === entry.id ? "Comparing…" : "Compare across documents"}
                        </button>
                      )}
                    <button
                      title="Copy answer"
                      onClick={() => handleCopy(entry.id, entry.result.answer)}
                      className={`${buttonSecondary} ${actionButton}`}
                    >
                      {copiedId === entry.id ? <Check size={12} /> : <Copy size={12} />}
                    </button>
                    <button
                      title="Regenerate"
                      onClick={() => handleRegenerate(entry.id)}
                      disabled={regeneratingId !== null}
                      className={`${buttonSecondary} ${actionButton}`}
                    >
                      {regeneratingId === entry.id ? (
                        <Loader2 size={12} className="animate-spin" />
                      ) : (
                        <RefreshCw size={12} />
                      )}
                    </button>
                    {/* an edit already made its own file (shown above), so exporting the reply is pointless */}
                    {!entry.result.files?.length && exportFormats(entry.result.answer).map((fmt) => (
                      <button
                        key={fmt}
                        title={`Download as ${fmt.toUpperCase()}`}
                        onClick={() => handleDownload(entry.id, entry.result, fmt)}
                        disabled={downloading !== null}
                        className={`${formatButton[fmt]} ${actionButton}`}
                      >
                        {downloading?.id === entry.id && downloading.fmt === fmt ? (
                          <Loader2 size={12} className="animate-spin" />
                        ) : (
                          <Download size={12} />
                        )}
                        {fmt.toUpperCase()}
                      </button>
                    ))}
                  </>
                }
              />
            </div>
          ))}
          <div ref={threadEndRef} style={{ scrollMarginBottom: composerHeight + 24 }} />
        </div>
      </div>

      {/* Composer pinned to the bottom of the viewport, ChatGPT/Gemini-style
          — everything above (the answer) scrolls normally in the page;
          this bar stays put so you can always ask the next question
          without scrolling back down. Offset matches Sidebar's
          lg:w-[220px] desktop column so it doesn't run under it. */}
      <div
        ref={composerRef}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        className={`fixed right-0 bottom-0 left-0 border-t py-4 transition-[left,color,background-color,border-color] duration-200 ease-in-out motion-reduce:transition-none ${collapsedSidebar ? SIDEBAR_LEFT.closed : SIDEBAR_LEFT.open} ${
          dragging ? "border-[var(--index)] bg-[var(--index-soft)]" : `border-[var(--line)] ${glass}`
        }`}
      >
        {/* px-6 inside mx-auto max-w-7xl, same reasoning as the header above. */}
        <div className="mx-auto max-w-7xl px-6">
          {dragging && (
            <p className={`mb-2 flex items-center gap-1.5 text-xs font-medium text-[var(--index)]`}>
              <Upload size={13} /> Drop to attach to this chat
            </p>
          )}
          {attachments.length === 0 && !dragging && (
            <div className="mb-2">
              <ScopeBar
                scopeAll={scopeAll}
                folders={selectedFolders}
                onRemoveFolder={removeFolderFromScope}
                onClearAll={clearScope}
                onSearchAll={searchAllDocuments}
              />
            </div>
          )}
          {attachments.length > 0 && !dragging && (
            <AttachmentTray
              attachments={attachments}
              onRemove={removeAttachment}
              onClearAll={clearAttachments}
              trailing={null}
            />
          )}
          {!dragging && <AttachmentNotes attachments={attachments} onRetry={retryAttachment} />}
          {uploadError && !dragging && <p className={`mb-2 text-xs ${errorText}`}>{uploadError}</p>}

          <form onSubmit={handleSubmit} className="relative flex items-end gap-3">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept={UPLOAD_ACCEPT}
              className="hidden"
              onChange={(e) => handleFilesPicked(e.target.files)}
            />
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={uploading}
              title={`Attach files to this chat (${UPLOAD_TYPES_TEXT}) — they're cleared when you start a new chat`}
              className="flex h-[42px] w-[42px] shrink-0 cursor-pointer items-center justify-center rounded-md border border-[var(--line-strong)] hover:border-[var(--index)] hover:text-[var(--index)] disabled:cursor-not-allowed disabled:opacity-50"
            >
              {uploading ? <Loader2 size={18} className="animate-spin" /> : <Upload size={18} />}
            </button>
            <div className="relative flex-1">
              <textarea
                ref={questionRef}
                rows={1}
                placeholder={
                  editMode && hasFiles
                    ? "What should change? e.g. Shorten the intro and make the headings dark blue"
                    : reportMode && hasDocuments
                    ? "What should the report cover? e.g. Everything about this person"
                    : correlateMode && hasDocuments
                    ? "What should be compared? e.g. How do these contracts differ on payment terms?"
                    : attachments.length > 0
                      ? "Ask about your attached files, or tell me how to change them…"
                      : "e.g. Summarize the Q1 contracts, or how do these numbers relate?"
                }
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                onKeyDown={handleQuestionKeyDown}
                aria-label="Your question"
                title="Enter to send · Shift+Enter for a new line"
                autoFocus
                // padding set inline so a single line sits centered in the 42px minimum height
                style={{ paddingTop: 10, paddingBottom: 10 }}
                className={`${input} block min-h-[42px] w-full resize-none leading-[1.4]`}
              />
            </div>
            {busy ? (
              <button
                type="button"
                onClick={handleStop}
                title="Stop this reply (Esc)"
                className="flex h-[42px] shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded border border-[var(--danger)] px-3 text-[14px] font-medium text-[var(--danger)] transition-colors hover:bg-[var(--danger)] hover:text-[var(--paper)]"
              >
                <Square size={12} className="fill-current" /> Stop
              </button>
            ) : (
              <button
                type="submit"
                disabled={!question.trim()}
                className={`${button} flex h-[42px] shrink-0 items-center justify-center gap-1.5`}
              >
                Ask
              </button>
            )}
          </form>
          {!dragging && <div className="mt-2 flex justify-end">{reportToggle}</div>}
        </div>
      </div>
    </>
  );
}
