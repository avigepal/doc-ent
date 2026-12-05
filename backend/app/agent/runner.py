"""Runs one request through the file agent and turns the outcome into chat events.

The scope is settled first (asking which documents, without the model, when nothing is selected), then the
tool loop runs, with the planner as its fallback. A question or a plan is kept in the chat's state, so the
next message can answer it.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Iterator

from sqlalchemy.orm import Session

from app.agent.fallback import CANT_WORK_OUT_MESSAGE, run_fallback, user_message
from app.agent.intent import carries_text, is_question, is_work_request, mentions_files, output_format_named
from app.agent.loop import Outcome, begin_step, end_step, finished, run_loop
from app.agent.scope import AgentScope, resolve_scope, scope_from_answer, scope_question
from app.agent.tools import AgentRun, made_text, run_tool, save_markdown, write_from_message
from app.agent.compose import safe_markdown
from app.agent.types import Built
from app.export.adhoc import safe_filename
from app.config import settings
from app.conversation.context import conversation_context
from app.conversation.state import ChatState, load_state, save_state
from app.history.store import record_export
from app.models import ExportHistoryRecord
from app.routing.router import ROUTE_LABELS
from app.search.ask import NOT_FOUND_MESSAGE, source_names
from app.search.catalog import is_catalog_question
from app.search.query import StreamEvent
from app.search.report_runner import report_limits, report_stream

# the only tools a stored plan may start
PLANNED_TOOLS = ("build_spreadsheet", "write_from_files")
TABLE_FORMATS = ("xlsx", "csv")

_NEVER_MIND = re.compile(r"^\W*(?:cancel|never ?mind|forget (?:it|that)|stop|no thanks|thanks|thank you|hi|hello|hey)\W*$", re.I)


# ---------- a message that answers the agent ----------


def pending_answer(state: ChatState, message: str) -> dict | None:
    """What the agent is waiting on, when this message answers it; None when it is something else."""
    pending = state.pending
    if not isinstance(pending, dict) or pending.get("kind") not in ("question", "scope"):
        return None
    text = message.strip()
    if pending["kind"] == "scope":
        return pending if text and scope_from_answer(text) is not None else None
    if text in (pending.get("choices") or []):
        return pending
    if not text or _NEVER_MIND.match(text) or is_question(text) or is_work_request(text) or is_catalog_question(text):
        return None
    return pending


# ---------- events ----------


def _route(action: str, query: str) -> StreamEvent:
    label = ROUTE_LABELS.get(action, "")
    return {"event": "route", "data": {"action": action, "label": label, "query": query, "source": "agent"}}


def _reply(text: str, choices: dict | None = None) -> Iterator[StreamEvent]:
    yield {"event": "meta", "data": {"sources": [], "grounded": False}}
    yield {"event": "token", "data": {"text": text}}
    if choices:
        yield {"event": "choices", "data": choices}
    yield {"event": "extra", "data": {"cross_doc": None, "statistical": None}}


# ---------- setting up ----------


def _publisher(session: Session) -> Callable[[Built], dict]:
    def publish(built: Built) -> dict:
        export_id = record_export(
            session,
            query_history_id=None,
            filename=built.path.stem,
            fmt=built.fmt,
            stored_path=built.path,
            source_name=built.source,
        )
        return {
            "id": export_id,
            "name": built.path.name,
            "fmt": built.fmt,
            "size_bytes": built.path.stat().st_size,
            "source": built.source,
            "download_path": f"/history/exports/{export_id}/download",
        }

    return publish


def _searcher(session: Session, scope: AgentScope):
    def search(query: str, k: int, file_ids: list[int] | None):
        from app.search.pgvector_retrieval import retrieve_top_k
        from app.tasks.correlate import _embedder

        [embedding] = _embedder.embed([query])
        return retrieve_top_k(
            session,
            embedding,
            k=k,
            raw_dir=scope.raw_dir,
            folders=list(scope.folders),
            author=scope.author,
            title=scope.title,
            query_text=query,
            file_ids=file_ids or list(scope.file_ids) or None,
        )

    return search


def _last_task_text(session: Session, state: ChatState, before_id: int | None) -> str:
    """What the last file was made with, so "add the phone number" can build it again. Left out when its
    turn was deleted, or is the one being regenerated."""
    last = state.last_task
    if not last:
        return ""
    record = session.get(ExportHistoryRecord, last.get("id"))
    turn = record.query_history_id if record is not None else None
    if turn is None or (before_id is not None and turn >= before_id):
        return ""
    return (
        f"Last file made in this chat: {last.get('name')} (g{last.get('id')}), with {last.get('tool')} and these "
        f"arguments: {json.dumps(last.get('args'))[:3000]}"
    )


# ---------- the run ----------


def agent_stream(
    session: Session,
    payload,
    *,
    question: str,
    pending: dict | None = None,
    require_model: Callable[[], None] = lambda: None,
    search_answer: Callable[[str, AgentScope], Iterator[StreamEvent]] | None = None,
) -> Iterator[StreamEvent]:
    """Events for one request. `pending` is the question this message answers (pending_answer).
    `require_model` raises when the chat model cannot answer. `search_answer` writes a normal answer."""
    from app.tasks.correlate import _raw_dir, _text_llm

    chat = payload.conversation_id or ""
    state = load_state(session, chat)
    plan = _waiting_plan(state, question) if payload.confirm_task else None
    request, asked, answer, answered = question, False, "", ""
    origin = None  # the question this turn answers, kept with it so it can be regenerated
    if plan is not None:
        request, origin = plan["request"], plan.get("origin")
    elif pending is not None:
        request, asked, origin = pending["request"], True, pending
        if pending["kind"] == "scope":
            state.scope = scope_from_answer(question)
            save_state(session, chat, scope=state.scope)
        else:
            answer = question
            answered = f"You asked: {pending['question']}\nThe user answered: {question}"
    if origin is not None:
        yield {"event": "task", "data": origin}

    scope = resolve_scope(session, payload, state, _raw_dir)
    made_from_text = bool(state.last_task) and state.last_task.get("tool") == "make_document"
    toggled = getattr(payload, "mode", None) == "document" and not mentions_files(question)
    if scope is None and (
        carries_text(question) and (toggled or is_work_request(question))
        or toggled
        or (made_from_text and is_work_request(question))
    ):
        # the text to put in the file is in the message itself, or in the file made from it last time. No
        # documents are selected, so none may be read: id 0 matches nothing (an empty filter would mean the
        # whole library)
        scope = AgentScope(_raw_dir, (), (0,), payload.author, payload.title, chat, payload.before_history_id)
    if scope is None:
        text, choices = scope_question()
        save_state(session, chat, pending={"kind": "scope", "request": request, "choices": choices})
        yield _route("task_question", question)
        yield from _reply(text, {"question": text, "choices": choices})
        return

    require_model()
    edit_ids = list(payload.file_ids or [])
    run = AgentRun(
        session=session,
        scope=scope,
        llm=_text_llm,
        search=_searcher(session, scope),
        limits=report_limits(),
        request=request,
        has_edit_files=bool(edit_ids),
        confirmed=bool(payload.confirm_task),
        out_root=Path(settings.data_dir) / "outputs",
        publish=_publisher(session),
        asked=asked,
        answer=answer,
    )
    last = state.last_task or {}
    asks_for_a_file = is_work_request(request) or getattr(payload, "mode", None) == "document"
    if scope.file_ids == (0,) and last.get("tool") == "make_document" and asks_for_a_file and not carries_new_document(request):
        run.previous = made_text(last.get("args") or {})
        run.previous_format = str((last.get("args") or {}).get("format") or "")
    if plan is not None:
        outcome = yield from _build_plan(run, plan)
    elif run.previous:
        outcome = yield from _write_from_message(run, [])
    else:
        parts = [
            conversation_context(session, chat, payload.before_history_id),
            _last_task_text(session, state, payload.before_history_id),
            answered,
        ]
        context = "\n\n".join(p for p in parts if p)
        outcome = yield from run_loop(run, context)
        if _must_write_from_message(payload, run, outcome):
            outcome = yield from _write_from_message(run, outcome.steps)
        elif outcome.kind == "failed":
            outcome = yield from run_fallback(run, context, outcome.steps)
            if outcome.text == CANT_WORK_OUT_MESSAGE and not is_work_request(request):
                # a phrase that matched nothing, not a request put badly
                outcome = Outcome("done", NOT_FOUND_MESSAGE, steps=outcome.steps)

    # only now: a task that broke or was stopped can be answered or confirmed again
    if state.pending is not None:
        save_state(session, chat, pending=None)
    if run.files and run.last_task:
        last = run.files[-1]
        save_state(session, chat, last_task={**run.last_task, "id": last["id"], "name": last["name"]})
    yield from _finish(session, payload, run, outcome, question, search_answer, edit_ids, origin)


def _must_write_from_message(payload, run: AgentRun, outcome: Outcome) -> bool:
    """A file was asked for from the message alone (no documents may be read) and the model ended without one,
    or went looking for an answer instead: there is nothing to search, so the file is written from the text."""
    return (
        run.scope.file_ids == (0,)
        and not run.files
        and outcome.kind in ("failed", "done", "answer", "handover")
        and (
            bool(run.previous)  # a change to the document made last time
            or (
                (getattr(payload, "mode", None) == "document" or output_format_named(run.request) in ("docx", "pdf"))
                and carries_text(run.request)
            )
        )
    )


def _write_from_message(run: AgentRun, steps: list[dict]) -> Iterator[StreamEvent]:
    yield from begin_step(steps, "Writing the document from your text")
    result = yield from write_from_message(run)
    yield end_step(steps, result.failed)
    if result.failed:
        return Outcome("done", user_message(result.text), steps=steps)
    return finished(run, steps)


_NEW_DOCUMENT = re.compile(r"^\W*(?:please\s+)?(?:make|create|write|generate|prepare)\s+(?:me\s+)?(?:a|an|another)\s+(?:new\s+)?(?:\w+\s+){0,2}?(?:document|doc|file|pdf|report|letter|spreadsheet|excel)\b", re.IGNORECASE)


def carries_new_document(request: str) -> bool:
    """The request starts a new document ("make a Word document of ..."), so it does not change the last one."""
    return bool(_NEW_DOCUMENT.match(request))


def _waiting_plan(state: ChatState, question: str) -> dict | None:
    plan = state.pending
    if not isinstance(plan, dict) or plan.get("kind") != "plan" or plan.get("turn") != question:
        return None
    return plan if plan.get("tool") in PLANNED_TOOLS else None


def _build_plan(run: AgentRun, plan: dict) -> Iterator[StreamEvent]:
    """The plan the user confirmed, with exactly the arguments it was shown for."""
    steps: list[dict] = []
    yield from begin_step(steps, "Building the spreadsheet" if plan["tool"] == "build_spreadsheet" else "Writing the file")
    result = yield from run_tool(run, plan["tool"], plan["args"])
    yield end_step(steps, result.failed)
    if result.failed:
        return Outcome("done", user_message(result.text), steps=steps)
    return finished(run, steps)


def _finish(
    session: Session,
    payload,
    run: AgentRun,
    outcome: Outcome,
    question: str,
    search_answer: Callable[[str, AgentScope], Iterator[StreamEvent]] | None,
    edit_ids: list[int],
    origin: dict | None,
) -> Iterator[StreamEvent]:
    chat = payload.conversation_id or ""
    data = outcome.data or {}
    if outcome.kind == "question":
        save_state(session, chat, pending={"kind": "question", "request": run.request, **data})
        yield _route("task_question", question)
        yield from _reply("\n\n".join([*run.notes, outcome.text]), data)
    elif outcome.kind == "plan":
        waiting = {"kind": "plan", "turn": question, "request": run.request, **data}
        save_state(session, chat, pending={**waiting, "origin": origin} if origin else waiting)
        yield _route("task_plan", question)
        yield from _reply("\n\n".join([*run.notes, outcome.text]))
    elif outcome.kind == "handover" and data["kind"] == "edit":
        from app.editing.service import edit_events

        yield _route("edit", question)
        yield from edit_events(
            session,
            instruction=data["instruction"],
            file_ids=edit_ids,
            llm=run.llm,
            conversation_id=chat,
            before_history_id=payload.before_history_id,
        )
    elif outcome.kind == "handover":
        yield _route("report", question)
        events = report_stream(session, _report_payload(payload, run))
        if getattr(payload, "mode", None) != "document":
            yield from events
        else:
            # Make file is on: the report as a reply, then the same report as a file
            yield from _with_file(session, chat, run, question, events)
    elif outcome.kind == "answer" and search_answer is not None:
        yield _route("search", data["question"])
        if getattr(payload, "mode", None) != "document":
            yield from search_answer(data["question"], run.scope)
        else:
            # Make file is on: the answer from the documents, then the same answer as a file
            yield from _with_file(session, chat, run, question, search_answer(data["question"], run.scope))
    else:
        yield from _reply(outcome.text)


_CITATIONS = re.compile(r"[ \t]*(?:\[\d+(?:\s*,\s*\d+)*\]\s?)+(?<!\s)(?!\()")


def answer_markdown(question: str, answer: str, sources: list[str] = ()) -> tuple[str, str]:
    """(title, markdown) for an answer saved as a file. Its own "# heading" is the title, else the question.
    The [1] citation marks mean nothing outside the chat, so they go and the files are listed at the end."""
    body = _CITATIONS.sub("", answer.strip())
    first = body.split(chr(10), 1)[0]
    if first.startswith("# "):
        title, body = first[2:].strip(), body[len(first) :].strip()
    else:
        title = " ".join(question.split()).rstrip(" ?.!")
        title = (title[:80].rsplit(" ", 1)[0] if len(title) > 80 else title) or "Answer"
    text = f"# {title}" + chr(10) + chr(10) + safe_markdown(body)
    if sources:
        names = chr(10).join(f"- {name}" for name in source_names(list(sources)))
        text += chr(10) + chr(10) + "## Sources" + chr(10) + chr(10) + names
    return title, text


def _with_file(
    session: Session, chat: str, run: AgentRun, question: str, events: Iterator[StreamEvent]
) -> Iterator[StreamEvent]:
    """Passes an answer's or report's events on and, when it was written from documents, saves it as a file.
    A plan, a question back or "nothing found" is not grounded and makes no file."""
    answer: list[str] = []
    sources: list[str] = []
    grounded = False
    for event in events:
        data = event.get("data") or {}
        if event.get("event") == "token":
            answer.append(str(data.get("text", "")))
        elif event.get("event") == "meta":
            grounded = bool(data.get("grounded"))
            sources = [s for s in data.get("sources") or [] if isinstance(s, str)]
        yield event
    if grounded:
        yield from _answer_as_file(session, chat, run, question, "".join(answer), sources)


def _answer_as_file(
    session: Session, chat: str, run: AgentRun, question: str, answer: str, sources: list[str]
) -> Iterator[StreamEvent]:
    if not answer.strip() or answer.strip() == NOT_FOUND_MESSAGE:
        return
    title, markdown = answer_markdown(question, answer, sources)
    out_dir = run.out_root / uuid.uuid4().hex
    fmt, path = save_markdown(markdown, out_dir, safe_filename(title), output_format_named(run.request))
    data = run.publish(Built(path=path, fmt=fmt, note="", source="the answer above"))
    yield {"event": "file", "data": data}
    # so "add a line to it" changes this file next time
    task = {"tool": "make_document", "args": {"format": fmt, "title": title, "text": markdown[:20_000]}}
    save_state(session, chat, last_task={**task, "id": data["id"], "name": data["name"]})


def _report_payload(payload, run: AgentRun) -> SimpleNamespace:
    """The request as the report engine takes it, over the agent's scope."""
    return SimpleNamespace(
        question=run.full_request,
        folders=list(run.scope.folders),
        author=run.scope.author,
        title=run.scope.title,
        file_ids=list(run.scope.file_ids) or None,
        chat_only=False,
        conversation_id=payload.conversation_id,
        confirm_report=payload.confirm_report,
    )
