"""Full report: read EVERY passage of the files in scope and write a complete
report from all of it.

A normal question is answered from the few passages that match best, which is
right for "what is X?" but cannot give "everything about this person" -- the
details sit in passages that do not match the words of the request. Here the
documents are read in full, in stages:

  1. map     -- each document is read in batches; the model notes down every
                fact relevant to the request (names, dates, numbers...).
  2. condense-- if the notes together are too long for one prompt, the longest
                ones are shortened (keeping every fact).
  3. reduce  -- the report is written from the notes, citing the documents,
                streamed like any other answer.

Events have the same shape as app/search/query.py:stream_query, plus "status"
events so the dashboard can show progress while the documents are read.
"""

from __future__ import annotations

import hashlib
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ChunkRecord, FileRecord
from app.search.pgvector_retrieval import file_filter_conditions
from app.search.query import StreamEvent, _stream_answer

logger = logging.getLogger(__name__)

# Reading is note-taking, not reasoning: switch a reasoning model's thinking off
# so each batch costs seconds, not a thinking session.
_NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}

NOTES_MAX_TOKENS = 1500
# A document's notes are only shortened on their own when longer than this (or than the budget
# shared out evenly, if that is more); beyond that many documents are merged together instead.
MIN_NOTES_PER_DOCUMENT = 1200
MAX_MERGE_LAYERS = 4

MAP_SYSTEM_PROMPT = (
    "You take notes from ONE document for a report.\n"
    "Use only the text you are given. List every fact that is relevant to the request as short bullet "
    "points, keeping exact names, dates, numbers, places, titles, contact details and quotes. "
    "Do not add anything that is not in the text and do not interpret. "
    "If the text has nothing relevant to the request, reply with exactly: NONE"
)

CONDENSE_SYSTEM_PROMPT = (
    "Shorten these notes without losing any fact. Keep every name, date, number, place, title and detail; "
    "remove repetition and wording only. Reply with the shortened bullet points and nothing else."
)

MERGE_SYSTEM_PROMPT = (
    "Combine these notes, each taken from documents numbered [n], into one set of bullet points without "
    "losing any fact. Keep every name, date, number, place, title and detail, merge repeated facts into "
    "one bullet, and after each fact keep the [n] numbers of the documents it comes from. "
    "Reply with the bullet points and nothing else."
)

REPORT_SYSTEM_PROMPT = (
    "You write a complete report for the user from notes taken from their documents.\n"
    "\n"
    "Rules:\n"
    "1. Use ONLY the notes below. No outside knowledge, no guessing; if something is not in the notes, "
    "it does not exist for you.\n"
    "2. Cite the document a fact comes from as [1] or [1][2] at the end of the sentence or bullet.\n"
    "3. Be thorough: include every relevant fact from the notes, not just the main ones.\n"
    "4. If documents disagree (different dates, spellings, figures), say so and cite both.\n"
    "5. End with a short \"Not covered\" list of what the documents do not say about the request "
    "(only things a reader would expect to find).\n"
    "\n"
    "Format: Markdown. Open with a two-sentence overview, then ### sections with headings that fit the "
    "material (for a person, for example: background, education, work history, skills, contact details, "
    "other notable details). Use bullets for lists of facts and a table where it compares several items."
)

REFINE_SYSTEM_PROMPT = (
    "You revise a report the user already has. Apply the user's instruction to the previous report, "
    "using the same notes it was written from.\n"
    "\n"
    "Rules:\n"
    "1. Use ONLY the notes. If the instruction asks for something the notes do not contain, say so in one "
    "sentence instead of inventing it.\n"
    "2. Keep the [n] citation numbers exactly as the notes number the documents.\n"
    "3. Keep everything the instruction does not ask to change.\n"
    "4. Reply with the complete revised report in Markdown, not a description of the changes."
)

NO_DOCUMENTS_MESSAGE = (
    "There are no readable documents to build a report from. Attach the files to this chat, or choose a "
    "folder under Scope, and wait until they show as ready."
)
NOTHING_RELEVANT_MESSAGE = (
    "I read all {count} of your documents and found nothing relevant to this request."
)
TOO_MANY_MESSAGE = (
    "A full report reads every selected document, and this selection is too large for that "
    "({detail}). Attach just the files you want covered, or choose a smaller folder under Scope, "
    "and ask again. Or name the person or topic the report is about, so that only the documents "
    "that mention it are read."
)


class LLMClient(Protocol):
    def chat(self, system: str, user: str, temperature: float = 0.2, **kwargs) -> str: ...
    def chat_stream(self, system: str, user: str, temperature: float = 0.2): ...


@dataclass(frozen=True)
class ReportDocument:
    path: str
    # (heading, text) in reading order -- the same sections the search runs over
    sections: list[tuple[str, str]]
    # the files row, so saved notes can be kept against it (None: never saved)
    file_id: int | None = None

    @property
    def name(self) -> str:
        return Path(self.path.replace("\\", "/")).name

    @property
    def chars(self) -> int:
        return sum(len(h) + len(t) for h, t in self.sections)

    @property
    def content_hash(self) -> str:
        """Identifies the exact text that notes were taken from: when the file
        is converted again and its text differs, saved notes no longer match."""
        digest = hashlib.sha256()
        for heading, text in self.sections:
            digest.update(f"{heading}\x00{text}\x00".encode("utf-8", "replace"))
        return digest.hexdigest()


@dataclass(frozen=True)
class ReportLimits:
    batch_chars: int  # how much of a document one note-taking call reads
    max_files: int
    max_chars: int  # all documents together
    notes_chars: int  # all notes together, before the report is written
    parallel: int = 1  # note-taking calls in flight at once (needs llama-server slots)


# Bump when the note-taking prompt changes, so notes saved with the old one are not reused.
NOTES_VERSION = 1


def request_key(request: str) -> str:
    """Saved notes are for one request: the same words (ignoring case and spacing)
    find them again."""
    normalized = " ".join(request.lower().split())
    return hashlib.sha256(f"{NOTES_VERSION}\n{normalized}".encode("utf-8")).hexdigest()


class NotesStore(Protocol):
    def get(self, file_id: int, request_key: str, content_hash: str) -> str | None:
        """The saved notes ("" = nothing relevant), or None when there are none."""

    def put(self, file_id: int, request_key: str, content_hash: str, notes: str) -> None: ...


# ---------- pure helpers ----------

def format_section(heading: str, text: str) -> str:
    return f"## {heading}\n{text}" if heading else text


def batch_sections(sections: list[tuple[str, str]], max_chars: int) -> list[str]:
    """Groups consecutive sections into pieces of at most max_chars (a single
    section longer than that is cut at the last space before the limit)."""
    batches: list[str] = []
    current = ""
    for heading, text in sections:
        block = format_section(heading, text)
        while len(block) > max_chars:
            cut = block.rfind(" ", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            if current:
                batches.append(current)
                current = ""
            batches.append(block[:cut])
            block = block[cut:].lstrip()
        if not block:
            continue
        if current and len(current) + len(block) + 2 > max_chars:
            batches.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        batches.append(current)
    return batches


_NONE_REPLY = re.compile(r"^\W*none\W*$", re.IGNORECASE)


def is_nothing(notes: str) -> bool:
    """The note-taking reply that means "nothing relevant here"."""
    return not notes.strip() or bool(_NONE_REPLY.match(notes.strip()))


def scope_problem(documents: list[ReportDocument], limits: ReportLimits) -> str | None:
    """A message to show instead of a report when the selection is empty or too big."""
    if not documents:
        return NO_DOCUMENTS_MESSAGE
    total = sum(d.chars for d in documents)
    if len(documents) > limits.max_files:
        return TOO_MANY_MESSAGE.format(detail=f"{len(documents)} documents, the limit is {limits.max_files}")
    if total > limits.max_chars:
        return TOO_MANY_MESSAGE.format(detail=f"about {total // 1000}k characters, the limit is {limits.max_chars // 1000}k")
    return None


def notes_prompt(request: str, notes: dict[str, str], empty: list[str], merged: str | None = None) -> str:
    """With `merged` (notes combined across many documents) the [n] numbers in
    it are the numbers in the document list that follows."""
    if merged is not None:
        parts = [f"Request: {request}", "", "Notes from the documents (the [n] numbers are listed below):", merged]
        parts.append("\nDocuments:")
        parts.extend(f"[{i}] {name}" for i, name in enumerate(notes, start=1))
    else:
        parts = [f"Request: {request}", "", "Notes from each document:"]
        for i, (name, text) in enumerate(notes.items(), start=1):
            parts.append(f"\n[{i}] {name}\n{text}")
    if empty:
        parts.append("\nDocuments read that had nothing relevant: " + ", ".join(empty))
    return "\n".join(parts)


# ---------- the report ----------

def _status(text: str) -> StreamEvent:
    return {"event": "status", "data": {"text": text}}


READ_ATTEMPTS = 2


def unread_note(unread: list[str]) -> str:
    """The line added under a report when part of some documents could not be read."""
    if not unread:
        return ""
    shown = ", ".join(unread[:5]) + (f" and {len(unread) - 5} more" if len(unread) > 5 else "")
    return f"\n\n_Part of {shown} could not be read by the model, so this report may miss what it says. Regenerate to try again._"


def _nothing_to_report(message: str) -> Iterator[StreamEvent]:
    yield {"event": "meta", "data": {"sources": [], "grounded": False}}
    yield {"event": "token", "data": {"text": message}}
    yield {"event": "extra", "data": {"cross_doc": None, "statistical": None}}


def _gather_notes(
    request: str,
    documents: list[ReportDocument],
    llm: LLMClient,
    limits: ReportLimits,
    store: NotesStore | None,
) -> Iterator[StreamEvent]:
    """Notes from every document for this request, as (notes by path, names by
    path, names of documents with nothing relevant); the return value of the
    generator, so callers use `yield from`. Documents already read for this
    exact request and text come from the store; the rest are read, up to
    `limits.parallel` pieces at a time, and saved as each finishes."""
    key = request_key(request)
    failures: list[Exception] = []
    unread: list[str] = []  # documents with a part the model could not read
    notes: dict[str, str] = {}  # path -> notes ("" = nothing relevant)
    saved = 0
    pieces: list[tuple[int, int, str]] = []  # (document, part, text) still to read
    parts_needed: dict[int, int] = {}

    for index, doc in enumerate(documents):
        if store is not None and doc.file_id is not None:
            cached = store.get(doc.file_id, key, doc.content_hash)
            if cached is not None:
                notes[doc.path] = cached
                saved += 1
                continue
        batches = batch_sections(doc.sections, limits.batch_chars)
        parts_needed[index] = len(batches)
        pieces.extend((index, part, batch) for part, batch in enumerate(batches))

    if saved:
        yield _status(f"Using saved notes for {saved} of {len(documents)} documents…")

    if pieces:
        replies: dict[int, dict[int, str]] = {index: {} for index in parts_needed}

        def read(piece: tuple[int, int, str]) -> tuple[int, int, str | None]:
            # One failed call (a timeout, a busy server) must not lose the whole report: try again
            # once, then give up on this part only. None marks a part that could not be read.
            index, part, batch = piece
            for attempt in range(READ_ATTEMPTS):
                try:
                    reply = llm.chat(
                        MAP_SYSTEM_PROMPT,
                        f"Request: {request}\n\nDocument: {documents[index].name}\n\n{batch}",
                        temperature=0.1,
                        max_tokens=NOTES_MAX_TOKENS,
                        extra_body=_NO_THINKING,
                    )
                    return index, part, reply
                except Exception as err:
                    logger.warning("report: reading %s part %d failed (attempt %d)", documents[index].name, part, attempt + 1, exc_info=True)
                    failures.append(err)
            return index, part, None

        executor = ThreadPoolExecutor(max_workers=max(1, min(limits.parallel, len(pieces))))
        try:
            futures = [executor.submit(read, piece) for piece in pieces]
            for done, future in enumerate(as_completed(futures), start=1):
                index, part, reply = future.result()
                replies[index][part] = reply or ""
                doc = documents[index]
                if reply is None and doc.name not in unread:
                    unread.append(doc.name)
                yield _status(f"Reading your documents… {done} of {len(pieces)} parts done ({doc.name})")
                if len(replies[index]) == parts_needed[index]:
                    ordered = [r.strip() for _, r in sorted(replies[index].items()) if r and not is_nothing(r)]
                    notes[doc.path] = "\n".join(ordered)
                    # saved here, in this thread: the database session isn't shared with the readers
                    # (not when a part failed: the next run must read it again)
                    if store is not None and doc.file_id is not None and doc.name not in unread:
                        store.put(doc.file_id, key, doc.content_hash, notes[doc.path])
        finally:
            # a stopped report must not keep starting new reads
            executor.shutdown(wait=False, cancel_futures=True)

    if pieces and len(unread) == len(parts_needed) and not saved and failures:
        raise failures[-1]  # nothing could be read at all: report the model's error, not an empty report

    with_notes: dict[str, str] = {}
    names: dict[str, str] = {}
    empty: list[str] = []
    for doc in documents:  # document order, so the [n] numbers are the same every time
        if notes.get(doc.path):
            with_notes[doc.path] = notes[doc.path]
            names[doc.path] = doc.name
        elif doc.name not in unread:
            empty.append(doc.name)

    # Too much for one prompt: shorten the longest notes, keeping every fact...
    merged: str | None = None
    if with_notes:
        per_document = max(limits.notes_chars // len(with_notes), MIN_NOTES_PER_DOCUMENT)
        if sum(len(t) for t in with_notes.values()) > limits.notes_chars:
            for path, text in list(with_notes.items()):
                if len(text) > per_document:
                    yield _status(f"Condensing notes from {names[path]}…")
                    with_notes[path] = llm.chat(
                        CONDENSE_SYSTEM_PROMPT,
                        f"Keep it under about {per_document} characters.\n\n{text}",
                        temperature=0.1,
                        max_tokens=NOTES_MAX_TOKENS,
                        extra_body=_NO_THINKING,
                    ).strip() or text
        # ...and when many documents together are still too much, merge them in layers
        if sum(len(t) for t in with_notes.values()) > limits.notes_chars:
            blocks = [f"[{i}] {names[path]}\n{text}" for i, (path, text) in enumerate(with_notes.items(), start=1)]
            merged = yield from _merge_layers(blocks, llm, limits)
    return with_notes, names, empty, merged, unread


def group_blocks(blocks: list[str], max_chars: int) -> list[list[str]]:
    """Consecutive blocks in groups of at most max_chars (a longer block is a group of its own)."""
    groups: list[list[str]] = []
    size = 0
    for block in blocks:
        if groups and size + len(block) + 2 <= max_chars:
            groups[-1].append(block)
            size += len(block) + 2
        else:
            groups.append([block])
            size = len(block)
    return groups


def _merge_layers(blocks: list[str], llm: LLMClient, limits: ReportLimits) -> Iterator[StreamEvent]:
    """Notes from many documents boiled down to `limits.notes_chars`: groups of
    notes are merged into one set of bullets each (keeping the [n] document
    numbers), and the results are merged again until they fit. A layer that
    does not shrink the text ends the loop; what is left is cut, not repeated."""
    for layer in range(1, MAX_MERGE_LAYERS + 1):
        total = sum(len(b) for b in blocks)
        if total <= limits.notes_chars:
            break
        groups = group_blocks(blocks, max(limits.batch_chars, 1000))

        def merge(group: list[str]) -> str:
            joined = "\n\n".join(group)
            return llm.chat(
                MERGE_SYSTEM_PROMPT,
                joined,
                temperature=0.1,
                max_tokens=NOTES_MAX_TOKENS,
                extra_body=_NO_THINKING,
            ).strip() or joined

        executor = ThreadPoolExecutor(max_workers=max(1, min(limits.parallel, len(groups))))
        try:
            futures = {executor.submit(merge, group): i for i, group in enumerate(groups)}
            results: dict[int, str] = {}
            for done, future in enumerate(as_completed(futures), start=1):
                results[futures[future]] = future.result()
                yield _status(f"Combining the notes… step {layer}, {done} of {len(groups)}")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        merged_blocks = [results[i] for i in range(len(groups))]
        shrank = sum(len(b) for b in merged_blocks) < total
        blocks = merged_blocks
        if not shrank:
            break

    text = "\n\n".join(blocks)
    if len(text) > limits.notes_chars:  # still over after the last layer: cut, don't fail the report
        text = text[: limits.notes_chars].rsplit("\n", 1)[0]
    return text


def report_events(
    request: str,
    documents: list[ReportDocument],
    llm: LLMClient,
    limits: ReportLimits,
    store: NotesStore | None = None,
    prompt_extra: str = "",
) -> Iterator[StreamEvent]:
    problem = scope_problem(documents, limits)
    if problem:
        yield from _nothing_to_report(problem)
        return

    notes, names, empty, merged, unread = yield from _gather_notes(request, documents, llm, limits, store)
    if not notes:
        yield from _nothing_to_report(NOTHING_RELEVANT_MESSAGE.format(count=len(documents)) + unread_note(unread))
        return

    yield _status("Writing the report…")
    yield {"event": "meta", "data": {"sources": list(notes), "grounded": True}}
    prompt = notes_prompt(request, {names[p]: t for p, t in notes.items()}, empty, merged)
    yield from _stream_answer(llm, REPORT_SYSTEM_PROMPT + prompt_extra, prompt)
    if unread:
        yield {"event": "token", "data": {"text": unread_note(unread)}}
    yield {"event": "extra", "data": {"cross_doc": None, "statistical": None}}


PREVIOUS_REPORT_CHARS = 12000


def refine_events(
    request: str,
    instruction: str,
    previous_report: str,
    documents: list[ReportDocument],
    llm: LLMClient,
    limits: ReportLimits,
    store: NotesStore | None = None,
) -> Iterator[StreamEvent]:
    """A follow-up to a full report ("add a section on education", "make it
    shorter"): the same notes (saved ones are reused, so no document is read
    again unless it changed) and the new instruction applied to the report."""
    problem = scope_problem(documents, limits)
    if problem:
        yield from _nothing_to_report(problem)
        return

    notes, names, empty, merged, unread = yield from _gather_notes(request, documents, llm, limits, store)
    if not notes:
        yield from _nothing_to_report(NOTHING_RELEVANT_MESSAGE.format(count=len(documents)) + unread_note(unread))
        return

    yield _status("Updating the report…")
    yield {"event": "meta", "data": {"sources": list(notes), "grounded": True}}
    prompt = (
        f"Instruction: {instruction}\n\n"
        f"Previous report:\n{previous_report[:PREVIOUS_REPORT_CHARS]}\n\n"
        + notes_prompt(request, {names[p]: t for p, t in notes.items()}, empty, merged)
    )
    yield from _stream_answer(llm, REFINE_SYSTEM_PROMPT, prompt)
    if unread:
        yield {"event": "token", "data": {"text": unread_note(unread)}}
    yield {"event": "extra", "data": {"cross_doc": None, "statistical": None}}


# ---------- reading the documents from the database ----------

def load_report_documents(
    session: Session,
    raw_dir: str,
    folders: list[str] | None,
    author: str | None,
    title: str | None,
    file_ids: list[int] | None,
) -> list[ReportDocument]:
    """Every indexed file in the scope, with all its sections in reading order.
    Files that have no sections yet (still being processed) are left out."""
    conditions = file_filter_conditions(raw_dir, folders, author, title, file_ids)
    files = session.execute(select(FileRecord.id, FileRecord.path).where(*conditions).order_by(FileRecord.path)).all()
    if not files:
        return []

    by_file: dict[int, list[tuple[str, str]]] = {file_id: [] for file_id, _ in files}
    rows = session.execute(
        select(ChunkRecord.file_id, ChunkRecord.heading, ChunkRecord.text)
        .where(ChunkRecord.file_id.in_(list(by_file)))
        .order_by(ChunkRecord.file_id, ChunkRecord.chunk_index)
    ).all()
    for file_id, heading, text in rows:
        by_file[file_id].append((heading or "", text))

    return [ReportDocument(path, by_file[file_id], file_id) for file_id, path in files if by_file[file_id]]
