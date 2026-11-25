"""Unified query: one question in, everything the corpus can say about it
out — grounded answer, cross-document findings, and statistical findings,
whichever apply. This is what the dashboard's single Ask box calls,
instead of making the user pick "Ask" vs "Correlate" up front.

Pure orchestration over already-tested pieces (answer_grounded, correlate)
— chunks/tables are retrieved once by the caller (see app/tasks/
correlate.py:query) and reused for both, rather than retrieving twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Protocol, TypedDict

import pandas as pd

from app.config import settings
from app.search.answer_spec import AnswerSpec
from app.search.ask import (
    GROUNDED_SYSTEM_PROMPT,
    NOT_FOUND_MESSAGE,
    answer_grounded,
    build_context,
    with_conversation,
)
from app.search.correlate import (
    COMPARE_MIN_SCORE,
    CorrelationReport,
    CrossDocResult,
    StatisticalResult,
    compare_documents,
    correlate,
    statistical_correlate,
    cross_doc_to_dict,
    best_passages_per_file,
    statistical_to_dict,
    wants_cross_document,
)
from app.search.retrieval import RetrievedChunk
from app.search.sectioned import plan_sections, section_events, should_write_in_sections


class LLMClient(Protocol):
    def chat(self, system: str, user: str, temperature: float = 0.2) -> str: ...
    def chat_stream(self, system: str, user: str, temperature: float = 0.2) -> Iterator[str]: ...


# Sent when the model streams back no text at all (it spent its output on
# hidden reasoning, or the request was cut off). Without it the answer card
# stays blank and the empty answer is saved to history.
EMPTY_ANSWER_MESSAGE = "The model didn't return an answer. Please try again."

# Below this best-passage score a folder or library search says "not found" (attached files never do,
# see app/search/scoped_retrieval.py).
SIMILARITY_THRESHOLD = 0.3


def _stream_answer(llm: LLMClient, system: str, user: str) -> "Iterator[StreamEvent]":
    produced = False
    for piece in llm.chat_stream(system=system, user=user):
        produced = True
        yield {"event": "token", "data": {"text": piece}}
    if not produced:
        yield {"event": "token", "data": {"text": EMPTY_ANSWER_MESSAGE}}


CHAT_SYSTEM_PROMPT = (
    "You are a helpful assistant. Answer directly and conversationally — "
    "there is no document corpus attached to this question."
)

# DOCUMENTS_ONLY (the default): Docent works with the user's documents and nothing else.
DOCUMENTS_ONLY_CHAT_PROMPT = (
    "You are Docent, an assistant that works only with the user's own documents. No documents were "
    "searched for this message.\n"
    "- Reply briefly and warmly to greetings, thanks and questions about how to use Docent (choose a "
    "folder under Scope or attach files, then ask; the toggles above the input build a full report, a "
    "spreadsheet, a comparison of documents, or edit a file).\n"
    "- Never answer factual, general-knowledge or current-events questions from your own knowledge, and "
    "never claim to search the web. Say that you answer only from the user's documents, and ask them to "
    "choose a folder under Scope or attach the files to search.\n"
    "- Never invent the contents of a document."
)


def chat_system_prompt() -> str:
    return DOCUMENTS_ONLY_CHAT_PROMPT if settings.documents_only else CHAT_SYSTEM_PROMPT


@dataclass(frozen=True)
class QueryResult:
    question: str
    answer: str
    sources: list[str]
    grounded: bool
    cross_doc: CrossDocResult | None
    statistical: StatisticalResult | None


def run_query(
    question: str,
    chunks: list[RetrievedChunk],
    tables: dict[str, pd.DataFrame],
    llm: LLMClient,
    similarity_threshold: float = 0.3,
) -> QueryResult:
    ask_result = answer_grounded(question, chunks, llm, similarity_threshold=similarity_threshold)
    report = correlate(question, chunks, tables, llm, cross_doc_enabled=wants_cross_document(question))

    return QueryResult(
        question=question,
        answer=ask_result.answer,
        sources=ask_result.sources,
        grounded=ask_result.grounded,
        cross_doc=report.cross_doc,
        statistical=report.statistical,
    )


class StreamEvent(TypedDict):
    event: str  # "meta" | "token" | "extra"
    data: dict


def stream_query(
    question: str,
    chunks: list[RetrievedChunk],
    tables: dict[str, pd.DataFrame],
    llm: LLMClient,
    chat_only: bool = False,
    similarity_threshold: float = SIMILARITY_THRESHOLD,
    spec: AnswerSpec | None = None,
    compare: bool = False,
    compare_chunks: list[RetrievedChunk] | None = None,
    conversation: str = "",
) -> Iterator[StreamEvent]:
    """Streaming counterpart to run_query/run_chat — yields events instead
    of returning one QueryResult, so a caller (see app/main.py's
    /query/stream) can forward each piece to the client as it's produced.

    Only the main answer actually streams. Statistical findings (when they
    apply) come from correlate(), which makes its own separate LLM call
    with a different prompt shape, so they arrive as one blocking "extra"
    event after the main answer finishes. Cross-document findings are NOT
    produced here: on an ordinary question they only restate the answer, so
    the dashboard asks for them on demand (see compare_documents and
    POST /query/compare). "cross_doc" is therefore None here unless `compare`
    is set: the Correlate toggle compares the passages behind this answer.

    Event order is always: one "meta" (sources + grounded, known before
    any generation starts), then zero or more "token" (answer text
    pieces, concatenate in order for the full answer), then exactly one
    "extra" (cross_doc/statistical, both None for chat_only or an
    ungrounded answer).

    `conversation`: the chat so far as text (app/conversation/context.py), so the answer can resolve
    what a follow-up refers to."""
    if chat_only:
        yield {"event": "meta", "data": {"sources": [], "grounded": False}}
        yield from _stream_answer(llm, *with_conversation(conversation, chat_system_prompt(), question))
        yield {"event": "extra", "data": {"cross_doc": None, "statistical": None}}
        return

    if not chunks or max(c.score for c in chunks) < similarity_threshold:
        yield {"event": "meta", "data": {"sources": [], "grounded": False}}
        yield {"event": "token", "data": {"text": NOT_FOUND_MESSAGE}}
        # the numbers come from the spreadsheets in scope, not from the passages, so statistics still apply
        statistical = statistical_correlate(question, tables, llm) if tables else None
        yield {"event": "extra", "data": {"cross_doc": None, "statistical": statistical_to_dict(statistical)}}
        return

    context, sources = build_context(chunks)
    yield {"event": "meta", "data": {"sources": sources, "grounded": True}}
    prompt = f"Question: {question}\n\nSources:\n{context}"
    sections = (
        plan_sections(question, context, llm)
        if should_write_in_sections(
            spec, context, enabled=settings.sectioned_answers, min_chars=settings.sectioned_min_chars
        )
        else []
    )
    if sections:
        written = False
        for event in section_events(question, context, spec, sections, llm, conversation=conversation):
            written = written or event["event"] == "token"
            yield event
        if not written:
            yield {"event": "token", "data": {"text": EMPTY_ANSWER_MESSAGE}}
    else:
        system = GROUNDED_SYSTEM_PROMPT + (spec.instructions() if spec else "")
        yield from _stream_answer(llm, *with_conversation(conversation, system, prompt))

    if compare:
        # the Correlate toggle: compare the passages that matched this answer, across their documents
        # wider retrieval (compare_chunks) gives many documents; one passage from each keeps the prompt small
        pool = compare_chunks if compare_chunks is not None else chunks
        passages = best_passages_per_file(pool, settings.correlate_max_files)
        statistical = statistical_correlate(question, tables, llm) if tables else None
        # attached files (threshold 0) are compared however weakly a passage matched; see scoped_retrieval
        cross_doc = compare_documents(question, passages, llm, min_score=min(similarity_threshold, COMPARE_MIN_SCORE))
        report = CorrelationReport(question, cross_doc, statistical)
    else:
        report = correlate(question, chunks, tables, llm, cross_doc_enabled=False)
    yield {
        "event": "extra",
        "data": {
            "cross_doc": cross_doc_to_dict(report.cross_doc),
            "statistical": statistical_to_dict(report.statistical),
        },
    }


def run_chat(question: str, llm: LLMClient) -> QueryResult:
    """No retrieval at all — used when the dashboard's Scope has nothing
    selected (neither "All" nor a folder), so the user is talking to the
    model directly rather than asking about the corpus. Same QueryResult
    shape as run_query so the dashboard's result card doesn't need a
    special case: grounded is always False here and sources/cross_doc/
    statistical are always empty, since there's nothing to cite."""
    answer = llm.chat(system=chat_system_prompt(), user=question)
    return QueryResult(
        question=question,
        answer=answer,
        sources=[],
        grounded=False,
        cross_doc=None,
        statistical=None,
    )
