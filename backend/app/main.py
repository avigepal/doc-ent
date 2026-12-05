import json
import logging
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import auth
from app.config import settings
from app.db import engine, get_session
from app.llm_models import ModelUnavailable, explain_model_error, text_model_problem
from app.queue_guard import UPLOAD_QUEUE
from app.search.report_runner import report_refine_stream as _report_refine_stream
from app.search.report_runner import report_stream as _report_stream
from app.pipeline_runner import (
    run_convert_enqueue,
    register_files,
    run_index_enqueue,
    run_retry_failed,
    run_scan,
    run_summarize_enqueue,
)


class QuestionRequest(BaseModel):
    question: str
    k: int = settings.search_top_k
    folders: list[str] = []  # top-level folder names under raw/; empty = whole corpus
    author: str | None = None  # case-insensitive substring match, e.g. "files by this author"
    title: str | None = None  # case-insensitive substring match
    # The dashboard's Scope bar has three states: "All" selected (whole
    # corpus, folders=[]), one or more folders selected (folders=[...]),
    # or nothing selected at all -- chat_only=True, which skips retrieval
    # entirely and talks to the model directly. folders is ignored when
    # chat_only is set.
    chat_only: bool = False
    # Files attached to this chat (the dashboard's upload button). When
    # given, the search covers exactly these files and folders is ignored.
    file_ids: list[int] | None = None
    # Client-generated UUID identifying which chat thread this question
    # belongs to (see dashboard/src/pages/Ask.tsx) -- "" groups it with
    # the other ungrouped legacy rows from before this field existed.
    conversation_id: str = ""
    # Set when regenerating an earlier reply: edits then continue from what
    # came before that reply, not from its own result.
    before_history_id: int | None = None
    # "report": the dashboard's Full report toggle -- read every document in
    # scope and write a complete report, whatever the message says (see
    # app/search/report.py). Without it, a message like "full report on X" is
    # recognised by the router instead.
    # "edit": the Edit file toggle -- the message is an instruction for the
    # attached file(s); editing is never guessed from the wording.
    # "spreadsheet": the Spreadsheet toggle -- every document in scope is read for the rows the message
    # asks for and the result is a new .xlsx (see app/search/spreadsheet.py).
    # "document": the Make file toggle -- the file agent makes a Word, PDF or Excel file from the message
    mode: Literal["report", "edit", "spreadsheet", "correlate", "document"] | None = None
    # the Spreadsheet toggle's options: the columns, in order (used exactly as typed), and whether a
    # row is one per document or one per item found in them (None: the model decides)
    sheet_columns: list[str] | None = None
    sheet_rows: Literal["document", "item"] | None = None
    # the user pressed "Read them all" on the plan shown for a report over a big folder
    confirm_report: bool = False
    # the user pressed "Build it" on the plan the file agent showed before reading many documents
    confirm_task: bool = False

app = FastAPI(title="Docent API")


@app.on_event("startup")
def _run_startup_migrations() -> None:
    """Applies schema additions to an already-running Postgres (init.sql
    only runs once, on a brand-new volume) — see app/migrations.py."""
    from app.migrations import run_migrations

    run_migrations(engine)


@app.on_event("startup")
def _warn_about_default_secrets() -> None:
    log = logging.getLogger(__name__)
    if not settings.login_password:
        log.warning("LOGIN_PASSWORD is not set: people log in with the BEARER_TOKEN. Set a separate LOGIN_PASSWORD.")
    if settings.bearer_token == "change-me-to-a-long-random-token" or settings.login_password == "change-me-login-password":
        log.warning("A secret is still the example value from .env.example: change BEARER_TOKEN and LOGIN_PASSWORD.")


@app.on_event("startup")
def _preload_task_modules() -> None:
    """The ingest endpoints import the Celery tasks lazily; the first upload
    after a restart then paid ~3 seconds of one-time imports before
    answering. Loading them at startup moves that cost out of the request."""
    import app.tasks.convert  # noqa: F401
    import app.tasks.index  # noqa: F401
    import app.tasks.summarize  # noqa: F401


def require_bearer_token(authorization: str | None = Header(default=None)) -> None:
    """Every API call needs `Authorization: Bearer ...`: the BEARER_TOKEN (programs) or a session token
    from /auth/login (the dashboard)."""
    presented = authorization[len("Bearer "):] if authorization and authorization.startswith("Bearer ") else ""
    if presented:
        if auth.same_secret(presented, settings.bearer_token):
            return
        password = auth.effective_password(settings.login_password, settings.bearer_token)
        if auth.valid_session_token(presented, password, settings.bearer_token):
            return
    raise HTTPException(status_code=401, detail="missing or invalid bearer token")


class LoginRequest(BaseModel):
    password: str


_login_throttle = auth.LoginThrottle()


@app.post("/auth/login")
def login(payload: LoginRequest, request: Request) -> dict:
    """The dashboard's login: the password is checked here, and a correct one is answered with a session
    token (good for SESSION_HOURS) that the dashboard then sends on every call. Repeated wrong passwords
    from one address are turned away for a minute."""
    import time

    client = request.client.host if request.client else "unknown"
    wait = _login_throttle.wait_seconds(client)
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"Too many wrong passwords. Try again in {wait} seconds.",
            headers={"Retry-After": str(wait)},
        )
    password = auth.effective_password(settings.login_password, settings.bearer_token)
    if not payload.password or not auth.same_secret(payload.password, password):
        _login_throttle.failed(client)
        time.sleep(0.4)  # a wrong guess costs a little, however it is sent
        raise HTTPException(status_code=401, detail="Wrong password")
    _login_throttle.succeeded(client)
    token, expires_at = auth.make_session_token(password, settings.bearer_token, settings.session_hours * 3600)
    return {"token": token, "expires_at": expires_at}


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


def _refuse_while_stopped() -> None:
    """The manual ingest calls queue bulk work, so they wait for Resume after
    Stop. Uploads (the Ask page's button, the Documents drop zone) don't use
    these endpoints and keep working while stopped."""
    from app.pipeline_control import is_paused

    if is_paused():
        raise HTTPException(status_code=409, detail="Processing is stopped. Press Resume on the Progress page first.")


def _scoped_folder(folder: str) -> str:
    """The folder an ingest step or progress view is limited to ("" = all of raw/).
    Refuses names that leave raw/ and folders that don't exist."""
    from app.ingestion.scope import BadFolder, clean_folder, folder_dir

    raw_dir = Path(settings.data_dir) / "raw"
    try:
        cleaned = clean_folder(folder)
        target = folder_dir(raw_dir, cleaned)
    except BadFolder as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if cleaned and not target.is_dir():
        raise HTTPException(status_code=404, detail=f'no folder "{cleaned}"')
    return cleaned


@app.post("/ingest/scan", dependencies=[Depends(require_bearer_token), Depends(_refuse_while_stopped)])
def ingest_scan(folder: str = "", session: Session = Depends(get_session)) -> dict:
    """Phase 1: walk DATA_DIR/raw (or just ?folder=, with its subfolders), hash +
    classify every file, upsert into Postgres, and return a pre-run summary.
    Does not touch the GPU — safe to run repeatedly (upsert on path). Same logic
    the auto-ingest beat task runs on a timer — see app/pipeline_runner.py."""
    return run_scan(session, _scoped_folder(folder))


@app.post("/ingest/convert", dependencies=[Depends(require_bearer_token), Depends(_refuse_while_stopped)])
def ingest_convert(folder: str = "", session: Session = Depends(get_session)) -> dict:
    """Phase 2: enqueue the implemented conversion tasks (convert_fast,
    convert_email_archive, convert_vision) for every discovered file routed
    to them, or only those under ?folder=. convert_ocr isn't wired up yet, so
    files on that queue are marked 'unsupported' by the scan."""
    return {"enqueued": run_convert_enqueue(session, folder=_scoped_folder(folder))}


@app.post("/ingest/summarize", dependencies=[Depends(require_bearer_token), Depends(_refuse_while_stopped)])
def ingest_summarize(session: Session = Depends(get_session)) -> dict:
    """Phase 3: enqueue summarize_file for every converted file that
    hasn't been summarized yet. Needs a live llama-server (settings.
    llama_text_url) to actually complete — enqueuing itself has no
    GPU/network dependency."""
    return {"enqueued": {"summarize": run_summarize_enqueue(session)}}


@app.post("/ingest/retry-failed", dependencies=[Depends(require_bearer_token), Depends(_refuse_while_stopped)])
def ingest_retry_failed(session: Session = Depends(get_session)) -> dict:
    """Re-queues every file that ended up "failed" (conversion ran out of
    retries). Use after fixing whatever made them fail."""
    reset = run_retry_failed(session)
    return {"reset": reset, "enqueued": run_convert_enqueue(session)}


@app.post("/ingest/stop", dependencies=[Depends(require_bearer_token)])
def ingest_stop() -> dict:
    """The Progress page's Stop button: no more files are queued, the queues
    are emptied, and the timer stays quiet until /ingest/resume. Files being
    converted right now finish; nothing is deleted."""
    from app.pipeline_control import stop

    return stop()


@app.post("/ingest/resume", dependencies=[Depends(require_bearer_token)])
def ingest_resume() -> dict:
    """Undo Stop. The remaining files are queued again the next time "Ingest
    new files" runs."""
    from app.pipeline_control import resume

    resume()
    return {"paused": False}


@app.post("/ingest/index", dependencies=[Depends(require_bearer_token), Depends(_refuse_while_stopped)])
def ingest_index(session: Session = Depends(get_session)) -> dict:
    """Phase 4: chunk + embed every converted file that has no chunks yet,
    so search can find it. Needs the embedding server (settings.
    llama_embed_url) to complete. Also runs automatically each
    auto-ingest cycle."""
    return {"enqueued": {"index": run_index_enqueue(session)}}


@app.get("/folders", dependencies=[Depends(require_bearer_token)])
def folders_endpoint(session: Session = Depends(get_session)) -> dict:
    """Top-level folders under raw/ with per-folder ingestion status, for
    the dashboard's Ask-page sidebar. Folder names come from the
    filesystem (works even before a scan has run, e.g. a folder just
    created); status counts come from the DB and default to all-zero
    for a folder nothing has been scanned into yet."""
    from app.ingestion.folder_status_query import get_folder_statuses
    from app.ingestion.folders import list_top_level_folders

    raw_dir = Path(settings.data_dir) / "raw"
    disk_folders = list_top_level_folders(raw_dir)
    statuses_by_name = {s.name: s for s in get_folder_statuses(session, str(raw_dir))}

    folders = []
    for name in disk_folders:
        s = statuses_by_name.get(name)
        folders.append({
            "name": name,
            "total_files": s.total_files if s else 0,
            "discovered": s.discovered if s else 0,
            "converted": s.converted if s else 0,
            "summarized": s.summarized if s else 0,
            "unsupported": s.unsupported if s else 0,
            "processing": s.processing if s else False,
            "has_failures": s.has_failures if s else False,
        })

    return {"folders": folders}


@app.get("/folders/{name}/files", dependencies=[Depends(require_bearer_token)])
def folder_files_endpoint(name: str, session: Session = Depends(get_session)) -> dict:
    """Per-file metadata (status, mime, size, plus the document-intrinsic
    title/author/page_count/doc_created_at pulled at convert time — see
    app/tasks/convert.py:_apply_document_metadata) for everything under
    one folder. Fields are null until that file's been converted, or if
    the backend that converted it couldn't determine them."""
    from sqlalchemy import or_, select

    from app.models import FileRecord
    from app.search.folder_filter import build_folder_like_patterns

    raw_dir = str(Path(settings.data_dir) / "raw")
    patterns = build_folder_like_patterns(raw_dir, [name])
    if not patterns:
        return {"files": []}

    rows = session.execute(
        select(FileRecord).where(or_(*(FileRecord.path.like(p) for p in patterns)))
    ).scalars().all()

    return {
        "files": [
            {
                "path": r.path,
                "status": r.status,
                "mime_type": r.mime_type,
                "size_bytes": r.size_bytes,
                "title": r.title,
                "author": r.author,
                "page_count": r.page_count,
                "doc_created_at": r.doc_created_at.isoformat() if r.doc_created_at else None,
                "discovered_at": r.discovered_at.isoformat(),
            }
            for r in rows
        ]
    }


class CreateFolderRequest(BaseModel):
    name: str


@app.post("/folders", dependencies=[Depends(require_bearer_token)])
def create_folder_endpoint(payload: CreateFolderRequest) -> dict:
    """Lets the dashboard create a new top-level folder under raw/ directly
    — same sanitization as export filenames (app/export/adhoc.py) so a
    folder name can never escape raw/ via '..' or path separators. Once
    created, drop files into it via SSH/SFTP/FileZilla straight into
    HOST_DATA_DIR/raw/<name> on the server, or the dashboard's "+" upload;
    auto-ingest (or a manual Scan) picks it up like any other folder."""
    from app.export.adhoc import safe_filename

    raw_dir = Path(settings.data_dir) / "raw"
    folder_name = safe_filename(payload.name)
    (raw_dir / folder_name).mkdir(parents=True, exist_ok=True)
    return {"created": folder_name}


def _recent_turns(
    session: Session, conversation_id: str, limit: int = 3, before_id: int | None = None
) -> list[tuple[str, str]]:
    """The last few (question, answer) pairs of this chat, oldest first --
    what the router needs to resolve a follow-up like "tell me more".
    `before_id`: only what came before the reply being regenerated."""
    from app.conversation.context import recent_turns

    return [(t.question, t.answer) for t in recent_turns(session, conversation_id, before_id)[-limit:]]


def _attachment_names(session: Session, file_ids: list[int] | None) -> list[str]:
    if not file_ids:
        return []
    from sqlalchemy import select

    from app.models import FileRecord

    paths = session.execute(select(FileRecord.path).where(FileRecord.id.in_(file_ids))).scalars().all()
    return [Path(p).name for p in paths]


def _report_followup(session: Session, payload: "QuestionRequest") -> tuple[str, str] | None:
    """(the original report request, the latest report text) when this message
    is a change to the report this chat just produced ("make it shorter")."""
    from app.history.store import report_context
    from app.routing.router import looks_like_report_refinement

    if payload.chat_only or payload.mode == "report" or not looks_like_report_refinement(payload.question):
        return None
    return report_context(session, payload.conversation_id, payload.before_history_id)


def _catalog_answer(session: Session, payload: "QuestionRequest", raw_dir: str) -> dict | None:
    """Questions about the library itself ("list all files", "how many
    documents") are answered from the files table, scoped like a normal
    query (selected folders / author / title). None means "not a library
    question" -- the caller runs the usual search. See app/search/catalog.py."""
    from app.search.catalog import format_catalog_answer, is_catalog_question, list_catalog

    if payload.chat_only or not is_catalog_question(payload.question):
        return None

    entries = list_catalog(session, raw_dir, payload.folders, payload.author, payload.title, payload.file_ids)
    answer, sources = format_catalog_answer(
        entries, payload.folders, payload.author, payload.title, attached=bool(payload.file_ids)
    )
    return {
        "question": payload.question,
        "answer": answer,
        "sources": sources,
        "grounded": True,
        "cross_doc": None,
        "statistical": None,
    }


@app.post("/query", dependencies=[Depends(require_bearer_token)])
def query_endpoint(payload: QuestionRequest, session: Session = Depends(get_session)) -> dict:
    """Phase 4: the single unified entry point the dashboard calls — one
    retrieval, reused for a grounded answer AND cross-document/statistical
    correlation (whichever apply). Runs synchronously (request/response).
    Needs a live llama-server (text + embeddings) and populated pgvector
    embeddings. See app/tasks/correlate.py:query.

    The result is recorded to query_history server-side (not in the
    browser) so it survives the tab closing, and `history_id` comes back
    so a follow-up /export can link to this query."""
    from app.history.store import record_query
    from app.tasks.correlate import _raw_dir, query

    catalog_result = _catalog_answer(session, payload, _raw_dir)
    result = catalog_result or query(
        payload.question,
        k=payload.k,
        folders=payload.folders,
        author=payload.author,
        title=payload.title,
        chat_only=payload.chat_only,
        file_ids=payload.file_ids,
    )
    history_id = record_query(
        session,
        question=payload.question,
        result=result,
        folders=payload.folders,
        author=payload.author,
        title=payload.title,
        chat_only=payload.chat_only,
        conversation_id=payload.conversation_id,
    )
    return {**result, "history_id": history_id}


@app.post("/report-jobs/{job_id}/cancel", dependencies=[Depends(require_bearer_token)])
def cancel_report_job(job_id: str, session: Session = Depends(get_session)) -> dict:
    """Stops a full report running in a worker (the dashboard's Stop button): at once
    if it has not started, else at its next check."""
    from app.search.report_jobs import DbJobStore

    store = DbJobStore(session)
    if store.get(job_id) is None:
        raise HTTPException(status_code=404, detail="No such report job")
    return {"stopping": store.request_cancel(job_id)}


logger = logging.getLogger(__name__)


def _summarize_later(conversation_id: str) -> None:
    """Asks a worker to fold the chat's older turns into its summary. Runs after the reply was sent, so a
    slow broker never holds it open. Never an error for the user: without it, the next reply is only written
    with fewer old turns."""
    if not conversation_id:
        return
    try:
        from app.conversation.context import summary_due
        from app.db import SessionLocal

        with SessionLocal() as session:
            due = summary_due(session, conversation_id)
        if due:
            from app.tasks.conversation import refresh

            refresh.apply_async(args=[conversation_id], queue="correlate", retry=False)
    except Exception:
        logger.warning("could not queue the conversation summary", exc_info=True)


def _is_quoted(message: str) -> bool:
    text = message.strip()
    return len(text) >= 2 and text[0] in "\"'“‘" and text[-1] in "\"'”’"


def _text_model_problem() -> str | None:
    """Why the chat model cannot answer right now, or None. Its own function so tests can stub it."""
    return text_model_problem()


@app.post("/query/stream", dependencies=[Depends(require_bearer_token)])
def query_stream_endpoint(payload: QuestionRequest, session: Session = Depends(get_session)) -> StreamingResponse:
    """SSE variant of /query: the main answer streams token-by-token as
    the model generates it, instead of the client waiting for the whole
    response. Event stream shape (see app/search/query.py:stream_query):
    one "meta" (sources + grounded), then "token" events (concatenate
    their text for the full answer), then one "extra" (cross_doc/
    statistical, both null for chat_only/ungrounded), then one "done"
    (history_id) once this endpoint has recorded the completed turn —
    same recording /query does, just after the stream finishes instead
    of before responding."""
    from app.agent import runner as agent_runner
    from app.agent.intent import carries_text, is_question, is_work_request, mentions_files, output_format_named
    from app.agent.runner import TABLE_FORMATS, pending_answer
    from app.agent.scope import resolve_scope
    from app.conversation.context import conversation_context
    from app.conversation.state import load_state, note_files, save_state
    from app.editing.service import edit_events, need_file_events
    from app.history.store import get_query, link_exports, record_query
    from app.routing.router import ROUTE_LABELS, RouteDecision, decide_route, looks_like_report
    from app.search.answer_spec import parse_answer_spec
    from app.search.catalog import catalog_events
    from app.search.email_graph import email_events, parse_mail_question, parse_relation_question, relation_events
    from app.search.keyword import keyword_events, parse_keyword_query
    from app.search.pgvector_retrieval import retrieve_top_k
    from app.search.correlate import wants_cross_document
    from app.search.query import SIMILARITY_THRESHOLD, stream_query
    from app.search.scoped_retrieval import retrieve_covering_files, threshold_for
    from app.tasks.correlate import _embedder, _raw_dir, _text_llm

    def require_model() -> None:
        # Checked before any step that needs the chat model, so a missing model is reported
        # plainly instead of surfacing as an empty answer or a raw connection error.
        problem = _text_model_problem()
        if problem:
            raise ModelUnavailable(problem)

    def event_source():
        nonlocal payload
        answer_parts: list[str] = []
        meta = {"sources": [], "grounded": False}
        extra = {"cross_doc": None, "statistical": None, "graph": None}
        export_ids: list[int] = []
        steps: dict[int, dict] = {}  # what the file agent did, by step number
        task: dict | None = None  # the agent's question this message answered
        route_action = ""
        recorded_id: int | None = None  # set when a worker already saved the report to History

        def sse(evt: dict) -> str:
            return f"event: {evt['event']}\ndata: {json.dumps(evt['data'])}\n\n"

        def conversation() -> str:
            # the chat so far, for the model that writes the reply
            return conversation_context(session, payload.conversation_id, payload.before_history_id)

        def task_route(query: str) -> str:
            data = {"action": "task", "label": ROUTE_LABELS["task"], "query": query, "source": "rules"}
            return sse({"event": "route", "data": data})

        def agent_events(query: str, pending: dict | None = None):
            return agent_runner.agent_stream(
                session,
                payload,
                question=query,
                pending=pending,
                require_model=require_model,
                search_answer=lambda standalone, scope: search_events(
                    standalone, "agent", folders=list(scope.folders), file_ids=list(scope.file_ids) or None
                ),
            )

        def search_events(
            query: str,
            source: str,
            compare: bool = False,
            folders: list[str] | None = None,
            file_ids: list[int] | None = None,
        ):
            """The normal answer: search with the standalone version of the question, so a follow-up like
            "more about this" retrieves what it refers to."""
            # "in detail", "as a table with columns ...": the wording sets the answer's shape,
            # and a detailed answer reads more passages (app/search/answer_spec.py)
            spec = parse_answer_spec(payload.question)
            [query_embedding] = _embedder.embed([query])

            def search(k: int, ids: list[int] | None):
                return retrieve_top_k(
                    session,
                    query_embedding,
                    k=k,
                    raw_dir=_raw_dir,
                    folders=folders,
                    author=payload.author,
                    title=payload.title,
                    query_text=query,
                    file_ids=ids,
                )

            # attached files each get their share of passages (app/search/scoped_retrieval.py)
            chunks = retrieve_covering_files(search, spec.retrieval_k(payload.k), file_ids)
            threshold = threshold_for(file_ids, SIMILARITY_THRESHOLD)
            found = bool(chunks) and max(c.score for c in chunks) >= threshold
            # (source "message": the user's own message, not a question the agent worked out)
            may_ask_agent = source == "message" and settings.file_agent and not _is_quoted(payload.question)
            if not found and may_ask_agent and not compare and not is_question(payload.question):
                # a phrase that matches nothing as it stands: the agent looks at what it could mean, once
                label = ROUTE_LABELS["task"]
                yield {"event": "route", "data": {"action": "task", "label": label, "query": payload.question, "source": "rules"}}
                yield from agent_events(payload.question)
                return
            # Correlate (and questions that ask about relationships or numbers) read the whole scope:
            # widely retrieved passages for the comparison, and every spreadsheet for the statistics.
            compare_chunks = None
            tables = {}
            if compare or wants_cross_document(query):
                from app.search.numeric_tables import load_numeric_tables

                compare_chunks = retrieve_covering_files(search, settings.correlate_candidates, file_ids)
                tables = load_numeric_tables(session, _raw_dir, folders, file_ids)
            yield from stream_query(
                query,
                chunks,
                tables,
                _text_llm,
                spec=spec,
                compare=compare,
                compare_chunks=compare_chunks,
                similarity_threshold=threshold,
                conversation=conversation(),
            )

        def route_event(action: str, query: str) -> str:
            return sse({"event": "route", "data": {"action": action, "label": "", "query": query, "source": "rules"}})

        try:
            question = payload.question
            # the dashboard's "Full report" toggle: whatever the message says, read every
            # document in scope (no catalog shortcut, keyword lookup or routing)
            forced_report = payload.mode == "report"
            forced_edit = payload.mode == "edit"
            forced_sheet = payload.mode == "spreadsheet"
            # the "Correlate" toggle: a normal grounded answer, plus findings compared across the documents it drew on
            forced_correlate = payload.mode == "correlate"
            # the Make file toggle always goes to the file agent, which decides the file from the message
            forced_document = payload.mode == "document"
            forced = forced_report or forced_edit or forced_sheet or forced_correlate
            # the file agent does what a message asks for (app/agent); a toggle or a quoted term is never its call
            agent_on = settings.file_agent and (not forced or forced_document)
            pending = None  # the agent's question this message answers
            to_agent = agent_on and (payload.confirm_task or forced_document)
            if agent_on and payload.before_history_id and payload.conversation_id:
                # regenerating a message that answered the agent: it resumes the same request
                again = get_query(session, payload.before_history_id)
                if (
                    again is not None
                    and again.conversation_id == payload.conversation_id
                    and again.question == question
                    and isinstance(again.task, dict)
                ):
                    pending, to_agent = again.task, True
            if agent_on and not to_agent and not _is_quoted(question):
                state = load_state(session, payload.conversation_id)
                if payload.chat_only and (state.scope or state.file_ids):
                    # nothing is selected, but this chat already has its documents: they are what it is about
                    kept = resolve_scope(session, payload, state, _raw_dir)
                    if kept is not None:
                        payload = payload.model_copy(
                            update={
                                "chat_only": False,
                                "folders": list(kept.folders),
                                "file_ids": list(kept.file_ids) or None,
                            }
                        )
                if not payload.before_history_id and isinstance(state.pending, dict):
                    pending = pending_answer(state, question)
                    if pending is None and state.pending.get("kind") != "plan":
                        save_state(session, payload.conversation_id, pending=None)
                to_agent = pending is not None
            table_file = agent_on and output_format_named(question) in TABLE_FORMATS
            # a change to the report this chat just made ("make it shorter") reuses its notes
            followup = None if (forced or to_agent or table_file) else _report_followup(session, payload)
            if agent_on and not to_agent and followup is None and not _is_quoted(question):
                # with nothing selected, only a request that is about files is work; the rest is chat
                # a named output format is a file request even when the text to put in it is in the message
                # ("make a word doc titled Notes: ..."); other text-bearing messages are chat
                about_files = not payload.chat_only or bool(output_format_named(question)) or (
                    not carries_text(question) and mentions_files(question)
                )
                to_agent = (
                    about_files and is_work_request(question) and (table_file or not looks_like_report(question))
                )
            catalog = None if (forced or followup or to_agent) else _catalog_answer(session, payload, _raw_dir)
            if to_agent:
                route_action = "task"
                yield task_route(question)
                events = agent_events(question, pending)
            elif forced_sheet:
                from app.search.spreadsheet import spreadsheet_stream

                require_model()
                route_action = "spreadsheet"
                yield sse(
                    {
                        "event": "route",
                        "data": {
                            "action": "spreadsheet",
                            "label": ROUTE_LABELS["spreadsheet"],
                            "query": question,
                            "source": "user",
                        },
                    }
                )
                events = spreadsheet_stream(session, payload)
            elif forced_edit:
                has_files = bool(payload.file_ids)
                if has_files:
                    require_model()
                route_action = "edit" if has_files else "need_file"
                yield sse(
                    {
                        "event": "route",
                        "data": {
                            "action": route_action,
                            "label": ROUTE_LABELS[route_action],
                            "query": question,
                            "source": "user",
                        },
                    }
                )
                events = (
                    edit_events(
                        session,
                        instruction=question,
                        file_ids=payload.file_ids or [],
                        llm=_text_llm,
                        conversation_id=payload.conversation_id,
                        before_history_id=payload.before_history_id,
                    )
                    if has_files
                    else need_file_events()
                )
            elif followup:
                require_model()
                route_action = "report_refine"
                yield sse(
                    {
                        "event": "route",
                        "data": {
                            "action": "report_refine",
                            "label": ROUTE_LABELS["report_refine"],
                            "query": question,
                            "source": "rules",
                        },
                    }
                )
                events = _report_refine_stream(session, payload, *followup)
            elif forced_report:
                require_model()
                route_action = "report"
                yield sse(
                    {
                        "event": "route",
                        "data": {
                            "action": "report",
                            "label": ROUTE_LABELS["report"],
                            "query": question,
                            "source": "user",
                        },
                    }
                )
                events = _report_stream(session, payload)
            elif catalog is not None:
                route_action = "catalog"
                yield route_event(route_action, question)
                events = catalog_events(catalog["answer"], catalog["sources"])
            elif payload.chat_only:
                require_model()
                route_action = "chat"
                yield route_event(route_action, question)
                events = stream_query(question, [], {}, _text_llm, chat_only=True, conversation=conversation())
            else:
                # The model decides what the message needs (search / edit a file / chat) --
                # but only when the rules can't; see app/routing/router.py.
                # A word or two ("mac") is a lookup, not a question: list where it appears.
                keyword_query = None if forced_correlate else parse_keyword_query(question)

                def keyword_stream_for(terms):
                    return keyword_events(
                        session, terms, _raw_dir, payload.folders, payload.author, payload.title, payload.file_ids
                    )

                # With model routing a word or two is the model's call ("seller name" is a question, not a
                # lookup); only a "quoted term" is always a lookup. Without it, any short phrase is.
                rule_keyword = keyword_query if (keyword_query and (not settings.smart_routing or _is_quoted(question))) else None
                keyword_stream = keyword_stream_for(rule_keyword) if rule_keyword else None
                # "who mailed whom": answered from the stored email rows when the scope has emails
                mail_stream = None
                if keyword_stream is None and not forced_correlate:
                    mail_question = parse_mail_question(question)
                    if mail_question is not None:
                        mail_stream = email_events(
                            session, mail_question, _raw_dir, payload.folders, payload.file_ids
                        )
                    elif (relation_question := parse_relation_question(question)) is not None:
                        # "relation between alice, bob and carol": the same rows, drawn as a chart
                        mail_stream = relation_events(
                            session, relation_question, _raw_dir, payload.folders, payload.file_ids
                        )
                if keyword_stream is None and mail_stream is None:
                    # every remaining route (search, chat, report) writes with the model
                    problem = _text_model_problem()
                    if problem and keyword_query is None:
                        raise ModelUnavailable(problem)
                    if problem:
                        # no model to ask: a short phrase is still looked up (that needs no model)
                        keyword_stream = keyword_stream_for(keyword_query)
                if forced_correlate:
                    decision = RouteDecision("search", question, "user")
                elif keyword_stream is not None:
                    decision = RouteDecision("keyword", question, "rules")
                elif mail_stream is not None:
                    decision = RouteDecision("emails", question, "rules")
                else:
                    decision = decide_route(
                        question,
                        has_attachments=bool(payload.file_ids),
                        history=_recent_turns(session, payload.conversation_id, before_id=payload.before_history_id),
                        llm=_text_llm,
                        attachment_names=_attachment_names(session, payload.file_ids),
                        documents_only=settings.documents_only,
                        model_routing=settings.smart_routing,
                        agent=agent_on and not _is_quoted(question),
                    )
                    if decision.action == "keyword":
                        # the model's terms, or the message's own when it gave none that can be looked up
                        terms = parse_keyword_query(decision.query) or keyword_query
                        if terms is None:
                            decision = RouteDecision("search", question, decision.source)
                        else:
                            keyword_stream = keyword_stream_for(terms)
                    elif decision.source == "fallback" and keyword_query is not None:
                        # the model could not be asked: a short phrase is looked up, as without model routing
                        decision = RouteDecision("keyword", question, "rules")
                        keyword_stream = keyword_stream_for(keyword_query)
                route_action = decision.action
                yield sse(
                    {
                        "event": "route",
                        "data": {
                            "action": decision.action,
                            "label": ROUTE_LABELS.get(decision.action, ""),
                            "query": decision.query,
                            "source": decision.source,
                        },
                    }
                )

                if decision.action == "keyword":
                    events = keyword_stream
                elif decision.action == "emails":
                    events = mail_stream
                elif decision.action == "report":
                    events = _report_stream(session, payload)
                elif decision.action == "task":
                    events = agent_events(question)
                elif decision.action == "chat":
                    events = stream_query(question, [], {}, _text_llm, chat_only=True, conversation=conversation())
                elif decision.action == "suggest" and decision.suggestion is not None:
                    from app.routing.suggestions import suggestion_events

                    events = suggestion_events(question, decision.suggestion)
                else:
                    events = search_events(
                        decision.query,
                        "message",
                        compare=forced_correlate or decision.action == "compare",
                        folders=payload.folders,
                        file_ids=payload.file_ids,
                    )

            for evt in events:
                if evt["event"] == "meta":
                    meta = evt["data"]
                elif evt["event"] == "token":
                    answer_parts.append(evt["data"]["text"])
                elif evt["event"] == "extra":
                    extra = evt["data"]
                elif evt["event"] == "route":
                    route_action = evt["data"]["action"]  # e.g. a report that turned into a plan
                elif evt["event"] == "recorded":
                    recorded_id = evt["data"]["history_id"]
                    continue  # bookkeeping for this endpoint, not for the client
                elif evt["event"] == "task":
                    task = evt["data"]
                    continue  # kept with the turn, not for the client
                elif evt["event"] == "file":
                    export_ids.append(evt["data"]["id"])
                elif evt["event"] == "step":
                    steps[evt["data"]["id"]] = evt["data"]
                yield sse(evt)
        except ModelUnavailable as exc:
            yield sse({"event": "error", "data": {"message": str(exc), "code": "model_unavailable"}})
            return
        except Exception as exc:
            logger.warning("query stream failed", exc_info=True)
            explained = explain_model_error(exc)
            data = {"message": explained, "code": "model_unavailable"} if explained else {"message": str(exc)}
            yield sse({"event": "error", "data": data})
            return

        if recorded_id is not None:
            yield f"event: done\ndata: {json.dumps({'history_id': recorded_id})}\n\n"
            return

        result = {
            "question": payload.question,
            "answer": "".join(answer_parts),
            "sources": meta.get("sources", []),
            "grounded": meta.get("grounded", False),
            **extra,
        }
        history_id = record_query(
            session,
            question=payload.question,
            result=result,
            folders=payload.folders,
            author=payload.author,
            title=payload.title,
            chat_only=payload.chat_only,
            conversation_id=payload.conversation_id,
            route=route_action,
            # a chat with files attached searched exactly those; History shows them as its scope
            attached_filenames=_attachment_names(session, payload.file_ids),
            file_ids=payload.file_ids,
            steps=list(steps.values()) or None,
            task=task,
        )
        note_files(session, payload.conversation_id, payload.file_ids)
        link_exports(session, export_ids, history_id)
        yield f"event: done\ndata: {json.dumps({'history_id': history_id})}\n\n"

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        background=BackgroundTask(_summarize_later, payload.conversation_id),
    )


class CompareRequest(QuestionRequest):
    # the stored reply to attach the findings to, so they survive a reload
    history_id: int | None = None


@app.post("/query/compare", dependencies=[Depends(require_bearer_token)])
def query_compare_endpoint(payload: CompareRequest, session: Session = Depends(get_session)) -> dict:
    """The "Compare across documents" button under an answer: searches again
    with the same question and scope, and asks the model how the matching
    documents relate to each other. On demand because on an ordinary question
    it only restates the answer and doubles the wait. `cross_doc` is null when
    fewer than two documents match well enough to compare."""
    from app.history.store import set_cross_doc
    from app.search.correlate import COMPARE_MIN_SCORE, compare_documents
    from app.search.pgvector_retrieval import retrieve_top_k
    from app.search.scoped_retrieval import retrieve_covering_files, threshold_for
    from app.tasks.correlate import _embedder, _raw_dir, _text_llm

    if payload.chat_only:
        raise HTTPException(status_code=400, detail="there are no documents to compare in a direct chat")

    problem = _text_model_problem()
    if problem:
        raise HTTPException(status_code=503, detail=problem)

    [query_embedding] = _embedder.embed([payload.question])

    def search(k: int, file_ids: list[int] | None):
        return retrieve_top_k(
            session,
            query_embedding,
            k=k,
            raw_dir=_raw_dir,
            folders=payload.folders,
            author=payload.author,
            title=payload.title,
            query_text=payload.question,
            file_ids=file_ids,
        )

    # every attached file is searched on its own, so each one has passages to compare
    chunks = retrieve_covering_files(search, payload.k, payload.file_ids)
    min_score = threshold_for(payload.file_ids, COMPARE_MIN_SCORE)
    result = compare_documents(payload.question, chunks, _text_llm, min_score=min_score)
    if result is None:
        return {"cross_doc": None}

    cross_doc = {"answer": result.answer, "sources": result.sources}
    if payload.history_id is not None:
        set_cross_doc(session, payload.history_id, cross_doc)
    return {"cross_doc": cross_doc}


class SuggestRequest(BaseModel):
    question: str
    answer: str
    sources: list[str] = []
    # the stored reply to attach the questions to, so they survive a reload
    history_id: int | None = None


@app.post("/query/suggest", dependencies=[Depends(require_bearer_token)])
def query_suggest_endpoint(payload: SuggestRequest, session: Session = Depends(get_session)) -> dict:
    """Five related questions to offer under a finished answer. Asked for after
    the answer is shown, so it never delays it; any failure just means no
    suggestions (an empty list), never an error in the chat."""
    from app.history.store import set_suggestions
    from app.search.suggest import suggest_followups
    from app.tasks.correlate import _text_llm

    if not payload.answer.strip():
        return {"suggestions": []}
    try:
        suggestions = suggest_followups(payload.question, payload.answer, payload.sources, _text_llm)
    except Exception:
        logging.getLogger(__name__).warning("could not suggest follow-up questions", exc_info=True)
        return {"suggestions": []}
    if suggestions and payload.history_id is not None:
        set_suggestions(session, payload.history_id, suggestions)
    return {"suggestions": suggestions}


MAX_UPLOAD_FILES = 50
MAX_UPLOAD_TOTAL_BYTES = 100 * 1024 * 1024  # 100MB


@app.post("/emails/backfill", dependencies=[Depends(require_bearer_token)])
def emails_backfill_endpoint(all_files: bool = False, session: Session = Depends(get_session)) -> dict:
    """Records who wrote to whom for email files that were converted before that was kept, by reading the
    raw files again (no model). Only files without rows yet, unless all_files=true. See ingestion/email_store.py."""
    from app.ingestion.email_store import backfill_email_links

    return backfill_email_links(session, only_missing=not all_files)


@app.get("/emails/messages", dependencies=[Depends(require_bearer_token)])
def emails_messages_endpoint(
    sender: str = "",
    recipient: str = "",
    after: str = "",
    before: str = "",
    folder: str = "",
    offset: int = 0,
    limit: int = 50,
    session: Session = Depends(get_session),
) -> dict:
    """Emails filtered by sender, recipient (To or Cc), sent date (YYYY-MM-DD, both ends
    inclusive) and folder. One entry per message, newest first. See app/search/email_filter.py."""
    from app.search.email_filter import EmailFilter, list_emails, parse_day

    try:
        flt = EmailFilter(
            sender=sender.strip(),
            recipient=recipient.strip(),
            after=parse_day(after),
            before=parse_day(before),
            folder=_scoped_folder(folder),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return list_emails(session, flt, Path(settings.data_dir) / "raw", offset=max(0, offset), limit=max(1, limit))


@app.post("/ingest/upload", dependencies=[Depends(require_bearer_token)])
def ingest_upload_endpoint(
    files: list[UploadFile] = File(...),
    session: Session = Depends(get_session),
) -> dict:
    """The dashboard's "+" attach button: persists the uploaded file(s)
    into a dedicated raw/uploads/ folder — never into whatever folder is
    selected in Scope, or any other corpus folder — then registers just
    those files and queues their conversion immediately (conversion queues
    indexing itself when it finishes, so they become searchable without
    waiting for the auto-ingest timer). Deliberately NOT a full corpus
    scan, and a plain `def` so FastAPI runs the blocking file/DB work in
    its thread pool instead of stalling every other request.
    See app/ingestion/uploads.py."""
    from app.ingestion.uploads import UPLOAD_FOLDER_NAME, safe_upload_filename, unique_destination

    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(status_code=400, detail=f"too many files (max {MAX_UPLOAD_FILES})")

    upload_dir = Path(settings.data_dir) / "raw" / UPLOAD_FOLDER_NAME
    upload_dir.mkdir(parents=True, exist_ok=True)

    saved_names = []
    saved_paths = []
    total_bytes = 0
    for f in files:
        content = f.file.read()
        total_bytes += len(content)
        if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"uploads exceed {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)}MB total",
            )
        dest = unique_destination(upload_dir, safe_upload_filename(f.filename or "upload"))
        dest.write_bytes(content)
        saved_names.append(dest.name)
        saved_paths.append(dest)

    file_ids = register_files(session, saved_paths)
    # the dedicated upload lane: its own worker converts AND indexes these,
    # so they don't wait behind whatever bulk ingest has queued
    convert_enqueued = run_convert_enqueue(session, file_ids, queue=UPLOAD_QUEUE)

    return {
        "folder": UPLOAD_FOLDER_NAME,
        "uploaded": saved_names,
        "file_ids": file_ids,
        "registered": len(file_ids),
        "convert_enqueued": convert_enqueued,
    }


@app.delete("/ingest/uploads", dependencies=[Depends(require_bearer_token)])
def clear_uploads_endpoint(session: Session = Depends(get_session)) -> dict:
    """Empties the uploads folder -- the dashboard calls this when a new chat
    starts, since uploads are that chat's attachments. Removes the files, their
    converted text, summaries, chunks and job records. Only ever touches the
    dedicated uploads folder, never a corpus folder. See uploads.py."""
    from app.ingestion.uploads import delete_uploads

    return {"deleted": delete_uploads(session, settings.data_dir)}


@app.delete("/ingest/uploads/{file_id}", dependencies=[Depends(require_bearer_token)])
def delete_upload_endpoint(file_id: int, session: Session = Depends(get_session)) -> dict:
    """Removes one attached file (the chip's X). Only files in the uploads
    folder can be deleted this way."""
    from app.ingestion.uploads import delete_uploads

    return {"deleted": delete_uploads(session, settings.data_dir, [file_id])}


@app.get("/ingest/upload/status", dependencies=[Depends(require_bearer_token)])
def ingest_upload_status(ids: str, session: Session = Depends(get_session)) -> dict:
    """Where freshly uploaded files are (queued / converting / indexing /
    ready / failed / unsupported), for the Ask page's upload notice. `ids`
    is the comma-separated file_ids the upload response returned. See
    app/ingestion/upload_status.py."""
    from app.ingestion.upload_status import TERMINAL_STAGES, get_upload_status

    try:
        file_ids = [int(part) for part in ids.split(",") if part.strip()][:MAX_UPLOAD_FILES]
    except ValueError:
        raise HTTPException(status_code=400, detail="ids must be comma-separated integers")

    files = get_upload_status(session, file_ids)
    return {"files": files, "done": all(f["stage"] in TERMINAL_STAGES for f in files)}


@app.post("/query/upload", dependencies=[Depends(require_bearer_token)])
async def query_upload_endpoint(
    question: str = Form(...),
    files: list[UploadFile] = File(...),
    author: str | None = Form(None),  # case-insensitive substring match, same as /query's author
    title: str | None = Form(None),  # case-insensitive substring match, same as /query's title
    session: Session = Depends(get_session),
) -> dict:
    """Kept for direct API use (the dashboard's "+" attach button now
    calls /ingest/upload instead, which persists into raw/uploads/ — see
    app/ingestion/uploads.py): convert the uploaded file(s) on the spot
    and answer strictly from them — these files are never written into
    DATA_DIR/raw or the corpus, they exist only for this one question.
    Needs a live llama-server (text) — unlike /query, this doesn't need
    embeddings/pgvector at all, since there's no retrieval: every
    uploaded file is included directly.

    author/title give this the same filtering /query has: each attached
    file's own extracted metadata is checked against the filter, and a
    non-matching file is excluded from the answer — this is "which of my
    attached files" rather than "which of the corpus", but the filter
    semantics (case-insensitive substring) are identical either way. See
    app/search/adhoc_upload.py."""
    from app.search.adhoc_upload import convert_upload_to_chunks
    from app.search.query import run_query
    from app.tasks.correlate import _correlation_report_to_dict, _text_llm

    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(status_code=400, detail=f"too many files (max {MAX_UPLOAD_FILES})")

    all_chunks = []
    total_bytes = 0
    for f in files:
        content = await f.read()
        total_bytes += len(content)
        if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"uploads exceed {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)}MB total",
            )
        all_chunks.extend(
            convert_upload_to_chunks(
                f.filename or "upload", content, f.content_type, author_filter=author, title_filter=title
            )
        )

    if not all_chunks and (author or title):
        raise HTTPException(
            status_code=400,
            detail="no attached file matched the given author/title filter",
        )

    # similarity_threshold=0.0: uploaded chunks are always scored 1.0 (explicitly
    # provided by the user) and should never be filtered out as "not found".
    result = run_query(question, all_chunks, tables={}, llm=_text_llm, similarity_threshold=0.0)

    from app.history.store import record_query

    payload = {
        "question": result.question,
        "answer": result.answer,
        "sources": result.sources,
        "grounded": result.grounded,
        **_correlation_report_to_dict(result),
    }
    history_id = record_query(
        session,
        question=question,
        result=payload,
        author=author,
        title=title,
        attached_filenames=[f.filename or "upload" for f in files],
    )
    return {**payload, "history_id": history_id}


@app.post("/ask", dependencies=[Depends(require_bearer_token)])
def ask_endpoint(payload: QuestionRequest) -> dict:
    """Phase 4: grounded Ask only, no correlation. Kept for direct API use
    — the dashboard calls /query instead. See app/tasks/correlate.py:ask."""
    from app.tasks.correlate import ask

    return ask(payload.question, k=payload.k, folders=payload.folders, author=payload.author, title=payload.title)


@app.post("/correlate", dependencies=[Depends(require_bearer_token)])
def correlate_endpoint(payload: QuestionRequest) -> dict:
    """Phase 4: correlation only, no grounded answer. Kept for direct API
    use — the dashboard calls /query instead. See
    app/tasks/correlate.py:correlate."""
    from app.tasks.correlate import correlate

    return correlate(
        payload.question,
        k=settings.correlate_candidates,
        folders=payload.folders,
        author=payload.author,
        title=payload.title,
        file_ids=payload.file_ids,
    )


@app.post("/correlate/jobs", dependencies=[Depends(require_bearer_token)])
def start_correlate_job(payload: QuestionRequest) -> dict:
    """Run a correlation in the background (the correlate worker) and return a job id at once. Poll
    GET /correlate/jobs/{job_id} for the result. Use this for big folders; /correlate waits for the answer."""
    from app.tasks.correlate import correlate

    job = correlate.delay(
        payload.question,
        k=settings.correlate_candidates,
        folders=payload.folders,
        author=payload.author,
        title=payload.title,
        file_ids=payload.file_ids,
    )
    return {"job_id": job.id, "state": job.state}


class ViewRequest(BaseModel):
    name: str
    question: str
    folders: list[str] = []
    interval_hours: int | None = None  # None = run only when asked


@app.get("/views", dependencies=[Depends(require_bearer_token)])
def list_saved_views(session: Session = Depends(get_session)) -> dict:
    from app.views_store import list_views

    return {"views": list_views(session)}


@app.post("/views", dependencies=[Depends(require_bearer_token)])
def create_saved_view(payload: ViewRequest, session: Session = Depends(get_session)) -> dict:
    from app.views_store import create_view

    if not payload.name.strip() or not payload.question.strip():
        raise HTTPException(status_code=400, detail="a view needs a name and a question")
    try:
        return create_view(session, payload.name, payload.question, payload.folders, payload.interval_hours)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.delete("/views/{view_id}", dependencies=[Depends(require_bearer_token)])
def delete_saved_view(view_id: int, session: Session = Depends(get_session)) -> dict:
    from app.views_store import delete_view

    if not delete_view(session, view_id):
        raise HTTPException(status_code=404, detail="no such view")
    return {"deleted": view_id}


@app.post("/views/{view_id}/run", dependencies=[Depends(require_bearer_token)])
def run_saved_view(view_id: int) -> dict:
    """Start a view's correlation in the background; poll GET /correlate/jobs/{job_id} for the result.
    The finished result is also kept on the view as last_result."""
    from app.tasks.correlate import run_view

    job = run_view.delay(view_id)
    return {"job_id": job.id, "state": job.state}


@app.get("/llm/text-models", dependencies=[Depends(require_bearer_token)])
def list_text_model_status() -> dict:
    """The chat models the llama-server knows, each with whether it is loaded now. Embedding and
    reranker models are left out."""
    from app.llm_models import ModelServerError, list_text_models

    try:
        return {"models": list_text_models()}
    except ModelServerError as err:
        raise HTTPException(status_code=503, detail=str(err))


@app.post("/llm/text-models/{model_id}/load", dependencies=[Depends(require_bearer_token)])
def load_text_model_endpoint(model_id: str) -> dict:
    """Load one chat model and unload the other chat models first."""
    from app.llm_models import ModelServerError, load_text_model

    try:
        load_text_model(model_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no chat model named {model_id}")
    except ModelServerError as err:
        raise HTTPException(status_code=502, detail=str(err))
    return {"loaded": model_id}


@app.post("/llm/text-models/{model_id}/unload", dependencies=[Depends(require_bearer_token)])
def unload_text_model_endpoint(model_id: str) -> dict:
    from app.llm_models import ModelServerError, unload_text_model

    try:
        unload_text_model(model_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no chat model named {model_id}")
    except ModelServerError as err:
        raise HTTPException(status_code=502, detail=str(err))
    return {"unloaded": model_id}


@app.get("/correlate/jobs/{job_id}", dependencies=[Depends(require_bearer_token)])
def correlate_job_status(job_id: str) -> dict:
    from app.celery_app import celery_app

    job = celery_app.AsyncResult(job_id)
    if job.failed():
        return {"job_id": job_id, "state": "FAILURE", "error": str(job.result)}
    if job.successful():
        return {"job_id": job_id, "state": "SUCCESS", "result": job.result}
    return {"job_id": job_id, "state": job.state}


class ExportRequest(BaseModel):
    # Either relative_path (export an existing file under summaries/) or
    # content (export arbitrary text on the spot, e.g. a query result the
    # dashboard built client-side) — exactly one of the two.
    relative_path: str | None = None
    content: str | None = None
    filename: str = "export"
    fmt: str = "pdf"
    # Set by the dashboard from the /query response so the export shows up
    # on the History page linked to the query that produced it.
    history_id: int | None = None


_EXPORT_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "json": "application/json",
    # the tables of an answer (CSV: a .zip when the answer has several)
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "zip": "application/zip",
    # files generated by the edit feature keep their own format
    "md": "text/markdown",
    "txt": "text/plain",
    "csv": "text/csv",
    "yaml": "application/yaml",
    "yml": "application/yaml",
    "toml": "application/toml",
    "xml": "application/xml",
    "log": "text/plain",
    "jsonl": "application/x-ndjson",
    "ndjson": "application/x-ndjson",
}


@app.post("/export", dependencies=[Depends(require_bearer_token)])
def export_endpoint(payload: ExportRequest, session: Session = Depends(get_session)) -> FileResponse:
    """Phase 5/7: export to PDF (default) / docx / json via pandoc and
    stream the file straight back as a download — no separate download
    step or endpoint. Needs pandoc + a PDF engine (tectonic/xelatex)
    installed — see app/export/pandoc_export.py and app/export/adhoc.py.
    fmt "csv" / "xlsx" export the answer's tables instead (app/export/tables.py)."""
    from app.export.tables import NoTablesError

    exports_root = Path(settings.data_dir) / "exports"

    if payload.content is not None:
        from app.export.adhoc import prepare_adhoc_export

        try:
            output_path = prepare_adhoc_export(payload.content, payload.filename, exports_root, fmt=payload.fmt)
        except NoTablesError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    elif payload.relative_path is not None:
        from app.export.pandoc_export import export_markdown

        summaries_root = Path(settings.data_dir) / "summaries"
        source = summaries_root / payload.relative_path
        if not source.exists():
            raise HTTPException(status_code=404, detail=f"no summary at {payload.relative_path}")
        output_path = export_markdown(source, exports_root / Path(payload.relative_path).parent, fmt=payload.fmt)
    else:
        raise HTTPException(status_code=400, detail="either content or relative_path is required")

    from app.history.store import record_export

    record_export(
        session,
        query_history_id=payload.history_id,
        filename=payload.filename,
        fmt=output_path.suffix.lstrip(".") or payload.fmt,  # a CSV of several tables is really a .zip
        stored_path=output_path,
    )

    return FileResponse(
        output_path,
        media_type=_EXPORT_MEDIA_TYPES.get(output_path.suffix.lstrip("."), "application/octet-stream"),
        filename=output_path.name,
    )


@app.get("/history/queries", dependencies=[Depends(require_bearer_token)])
def history_queries_endpoint(
    limit: int = 50,
    offset: int = 0,
    detail: bool = False,
    conversation_id: str | None = None,
    session: Session = Depends(get_session),
) -> dict:
    """Paged query history, newest first. Summary shape by default — call
    /history/queries/{id} for one stored answer, or pass detail=true here
    to get every answer body in one call. Pass conversation_id to scope
    this to one chat thread (used by the Ask page to restore that
    specific thread on reload without an N+1 fetch); omit it for the
    History page's cross-conversation list."""
    from app.history.serialization import query_record_to_detail, query_record_to_summary
    from app.history.store import exports_by_query, list_queries

    records = list_queries(session, limit=min(limit, 200), offset=offset, conversation_id=conversation_id)
    if not detail:
        return {"queries": [query_record_to_summary(r) for r in records]}
    files = exports_by_query(session, [r.id for r in records])
    return {"queries": [query_record_to_detail(r, files.get(r.id)) for r in records]}


@app.get("/history/conversations", dependencies=[Depends(require_bearer_token)])
def history_conversations_endpoint(limit: int = 50, session: Session = Depends(get_session)) -> dict:
    """The Ask page's sidebar chat list: one row per conversation_id,
    titled by its opening question, newest-active first. See
    app/history/store.py:list_conversations."""
    from app.history.store import list_conversations

    rows = list_conversations(session, limit=min(limit, 200))
    return {
        "conversations": [
            {
                "conversation_id": r["conversation_id"],
                "title": r["title"],
                "last_at": r["last_at"].isoformat() if r["last_at"] else None,
                "message_count": r["message_count"],
                "pinned": r["pinned"],
            }
            for r in rows
        ]
    }


class PinRequest(BaseModel):
    pinned: bool


@app.put("/history/conversations/{conversation_id}/pin", dependencies=[Depends(require_bearer_token)])
def history_conversation_pin_endpoint(
    conversation_id: str, payload: PinRequest, session: Session = Depends(get_session)
) -> dict:
    from app.history.store import set_conversation_pinned

    set_conversation_pinned(session, conversation_id, payload.pinned)
    return {"conversation_id": conversation_id, "pinned": payload.pinned}


@app.delete("/history/conversations/{conversation_id}", dependencies=[Depends(require_bearer_token)])
def history_conversation_delete_endpoint(conversation_id: str, session: Session = Depends(get_session)) -> dict:
    from app.history.store import delete_conversation

    deleted = delete_conversation(session, conversation_id)
    if deleted == 0:
        raise HTTPException(status_code=404, detail="no such conversation")
    return {"deleted": conversation_id, "messages": deleted}


@app.get("/history/queries/{history_id}", dependencies=[Depends(require_bearer_token)])
def history_query_detail_endpoint(
    history_id: int, session: Session = Depends(get_session)
) -> dict:
    """Full stored snapshot, so the History page can re-render a past
    result without re-running the model."""
    from app.history.serialization import query_record_to_detail
    from app.history.store import exports_by_query, get_query

    record = get_query(session, history_id)
    if record is None:
        raise HTTPException(status_code=404, detail="no such history entry")
    return query_record_to_detail(record, exports_by_query(session, [record.id]).get(record.id))


@app.delete("/history/queries/{history_id}", dependencies=[Depends(require_bearer_token)])
def history_query_delete_endpoint(
    history_id: int, session: Session = Depends(get_session)
) -> dict:
    from app.history.store import delete_query

    if not delete_query(session, history_id):
        raise HTTPException(status_code=404, detail="no such history entry")
    return {"deleted": history_id}


@app.get("/history/exports", dependencies=[Depends(require_bearer_token)])
def history_exports_endpoint(
    limit: int = 50, offset: int = 0, session: Session = Depends(get_session)
) -> dict:
    from app.history.serialization import export_record_to_dict
    from app.history.store import list_exports

    records = list_exports(session, limit=min(limit, 200), offset=offset)
    return {"exports": [export_record_to_dict(r) for r in records]}


@app.get("/history/exports/{export_id}/preview", dependencies=[Depends(require_bearer_token)])
def history_export_preview_endpoint(export_id: int, session: Session = Depends(get_session)):
    """A made file as a safe HTML page, to look at before downloading (app/export/preview.py)."""
    from fastapi.responses import HTMLResponse

    from app.export.preview import CONTENT_SECURITY_POLICY, preview_html
    from app.history.store import get_export

    record = get_export(session, export_id)
    if record is None:
        raise HTTPException(status_code=404, detail="no such export")
    path = Path(record.stored_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail="the file is no longer on disk")
    try:
        html = preview_html(path, record.fmt or path.suffix.lstrip("."))
    except ValueError as exc:
        raise HTTPException(status_code=415, detail=str(exc))
    except Exception:
        logger.warning("preview of export %s failed", export_id, exc_info=True)
        raise HTTPException(status_code=422, detail="this file couldn't be shown; download it instead")
    headers = {"Content-Security-Policy": CONTENT_SECURITY_POLICY, "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
    return HTMLResponse(html, headers=headers)


@app.get("/history/exports/{export_id}/download", dependencies=[Depends(require_bearer_token)])
def history_export_download_endpoint(
    export_id: int, session: Session = Depends(get_session)
) -> FileResponse:
    """Re-streams a previously generated export from disk. Exports live
    under DATA_DIR/exports, so this is a real re-download rather than a
    re-render — which is why history is in Postgres and not localStorage."""
    from app.history.store import get_export

    record = get_export(session, export_id)
    if record is None:
        raise HTTPException(status_code=404, detail="no such export")

    path = Path(record.stored_path)
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="exported file is no longer on disk — re-run the export to regenerate it",
        )

    return FileResponse(
        path,
        media_type=_EXPORT_MEDIA_TYPES.get(record.fmt, "application/octet-stream"),
        filename=path.name,
    )


class AcceptedChanges(BaseModel):
    accepted: list[int]


@app.post("/history/exports/{export_id}/changes", dependencies=[Depends(require_bearer_token)])
def history_export_changes_endpoint(
    export_id: int, payload: AcceptedChanges, session: Session = Depends(get_session)
) -> dict:
    """Review an edited Word file: rebuild it from the original with only the accepted
    changes (indices from the file's change list), in place, and return the file card."""
    from app.editing.changes import ChangesUnavailable, apply_accepted
    from app.history.serialization import generated_file_to_dict
    from app.history.store import get_export

    record = get_export(session, export_id)
    path = Path(record.stored_path) if record else None
    if record is None or path is None or not path.exists():
        raise HTTPException(status_code=404, detail="no such file")
    try:
        apply_accepted(path, payload.accepted)
    except ChangesUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    record.size_bytes = path.stat().st_size
    session.commit()
    return generated_file_to_dict(record)


@app.get("/files/sections", dependencies=[Depends(require_bearer_token)])
def file_sections_endpoint(
    file_id: int | None = None,
    path: str | None = None,
    around: int | None = None,
    span: int = 12,
    q: str | None = None,
    phrase: bool = False,
    session: Session = Depends(get_session),
) -> dict:
    """The sections of one document, for the dashboard's viewer: a window of
    `span` sections on each side of `around` (or of the section that matches
    `q` best, when no section is given). Search results and answer sources
    open here. See app/search/viewer.py."""
    from app.search.viewer import load_sections

    result = load_sections(session, file_id=file_id, path=path, around=around, span=min(max(span, 1), 40), q=q, phrase=phrase)
    if result is None:
        raise HTTPException(status_code=404, detail="no such document, or it has no searchable text yet")
    return result


@app.get("/files/original", dependencies=[Depends(require_bearer_token)])
def file_original_endpoint(
    file_id: int | None = None,
    path: str | None = None,
    session: Session = Depends(get_session),
) -> FileResponse:
    """The file as it was ingested, for the viewer's Original tab. PDFs and
    images open in the browser; any other type is a download. See app/search/original.py."""
    from urllib.parse import quote

    from app.search.original import INLINE_TYPES, find_record, original_path

    record = find_record(session, file_id, path)
    target = original_path(record.path, Path(settings.data_dir) / "raw") if record else None
    if target is None:
        raise HTTPException(status_code=404, detail="no original file for this document")
    inline = record.mime_type in INLINE_TYPES
    return FileResponse(
        target,
        media_type=record.mime_type if inline else "application/octet-stream",
        headers={
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(target.name)}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/ingestion/progress", dependencies=[Depends(require_bearer_token)])
def ingestion_progress_endpoint(pipeline_limit: int = 100, folder: str = "", session: Session = Depends(get_session)) -> dict:
    """What the pipeline is doing right now: overall + per-folder counts,
    jobs currently running (with elapsed time), failures with their
    error, and the most recent completions. ?folder= limits every number and
    list to that folder and its subfolders. Backs the Progress page, which
    polls it. See app/ingestion/progress.py."""
    from app.ingestion.progress_query import get_ingestion_progress

    from app.ingestion.progress import PIPELINE_LIMIT, PIPELINE_LIMIT_MAX

    return get_ingestion_progress(
        session,
        str(Path(settings.data_dir) / "raw"),
        folder=_scoped_folder(folder),
        pipeline_limit=max(PIPELINE_LIMIT, min(pipeline_limit, PIPELINE_LIMIT_MAX)),
    )


@app.get("/stats", dependencies=[Depends(require_bearer_token)])
def stats_endpoint(session: Session = Depends(get_session)) -> dict:
    """Overview metrics for the dashboard home page."""
    from app.stats_query import get_overview_stats

    return get_overview_stats(session, Path(settings.data_dir) / "raw")


# Not "/documents": that is also the dashboard page's URL, so a refresh or
# bookmark of the page would hit this endpoint and show raw JSON instead of
# the app. Every API path must stay distinct from a dashboard route.
@app.get("/documents/list", dependencies=[Depends(require_bearer_token)])
def documents_endpoint(
    folder: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 200,
    offset: int = 0,
    sort: str = "discovered_at",
    dir: str = "desc",
    session: Session = Depends(get_session),
) -> dict:
    """One page of ingested files with their metadata, sorted on the server.
    Backs the Documents page's table; `total` is the whole match count."""
    from app.ingestion.documents_query import list_documents

    documents, total = list_documents(
        session,
        raw_dir=str(Path(settings.data_dir) / "raw"),
        folder=folder,
        status=status,
        search=q,
        limit=max(1, min(limit, 500)),
        offset=max(0, offset),
        sort=sort,
        descending=dir != "asc",
    )
    return {"documents": documents, "total": total}


class DocumentIdsRequest(BaseModel):
    ids: list[int]


class DeleteMatchingRequest(BaseModel):
    """The Documents page's filters; all empty means the whole library."""

    folder: str | None = None
    status: str | None = None
    q: str | None = None


MAX_BULK_DOCUMENTS = 500


def _checked_ids(payload: DocumentIdsRequest) -> list[int]:
    if not payload.ids:
        raise HTTPException(status_code=400, detail="no documents selected")
    if len(payload.ids) > MAX_BULK_DOCUMENTS:
        raise HTTPException(status_code=400, detail=f"too many documents (max {MAX_BULK_DOCUMENTS})")
    return payload.ids


@app.post("/documents/upload", dependencies=[Depends(require_bearer_token)])
def documents_upload_endpoint(
    folder: str = Form(...),
    files: list[UploadFile] = File(...),
    session: Session = Depends(get_session),
) -> dict:
    """The Documents page's drop zone: saves the files into a corpus folder
    under raw/ (created if it doesn't exist yet), then registers them and
    queues their conversion on the upload lane right away. Unlike
    /ingest/upload these are permanent corpus files, not a chat's
    attachments, so the "uploads" folder (which a new chat empties) is refused."""
    from app.export.adhoc import safe_filename
    from app.ingestion.uploads import UPLOAD_FOLDER_NAME, safe_upload_filename, unique_destination

    folder_name = safe_filename(folder)
    if not folder_name or folder_name == UPLOAD_FOLDER_NAME:
        raise HTTPException(status_code=400, detail=f'pick a folder other than "{UPLOAD_FOLDER_NAME}"')
    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(status_code=400, detail=f"too many files (max {MAX_UPLOAD_FILES})")

    target_dir = Path(settings.data_dir) / "raw" / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    saved_paths = []
    total_bytes = 0
    for f in files:
        content = f.file.read()
        total_bytes += len(content)
        if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"uploads exceed {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)}MB total",
            )
        dest = unique_destination(target_dir, safe_upload_filename(f.filename or "upload"))
        dest.write_bytes(content)
        saved_paths.append(dest)

    file_ids = register_files(session, saved_paths)
    convert_enqueued = run_convert_enqueue(session, file_ids, queue=UPLOAD_QUEUE)
    return {
        "folder": folder_name,
        "uploaded": [p.name for p in saved_paths],
        "file_ids": file_ids,
        "convert_enqueued": convert_enqueued,
    }


@app.post("/documents/delete", dependencies=[Depends(require_bearer_token)])
def documents_delete_endpoint(payload: DocumentIdsRequest, session: Session = Depends(get_session)) -> dict:
    """Deletes the selected documents from disk and the index. Irreversible;
    the dashboard asks for confirmation first."""
    from app.ingestion.documents_actions import delete_documents

    return {"deleted": delete_documents(session, settings.data_dir, _checked_ids(payload))}


@app.get("/documents/tree", dependencies=[Depends(require_bearer_token)])
def documents_tree_endpoint(parent: str = "", session: Session = Depends(get_session)) -> dict:
    """One level of the Documents page's folder tree: the folders directly under `parent`
    ("" for the top) with their file counts. Folders open one at a time."""
    from app.ingestion.documents_query import folder_children

    return folder_children(session, str(Path(settings.data_dir) / "raw"), parent)


@app.post("/documents/delete-matching", dependencies=[Depends(require_bearer_token)])
def documents_delete_matching_endpoint(payload: DeleteMatchingRequest, session: Session = Depends(get_session)) -> dict:
    """Delete all: every document the filters match goes from disk and the index.
    Irreversible; the dashboard asks first (and wants DELETE typed when nothing is filtered)."""
    from app.ingestion.documents_actions import delete_matching

    return {
        "deleted": delete_matching(
            session, settings.data_dir, folder=payload.folder, status=payload.status, search=payload.q
        )
    }


@app.post("/folders/{name}/clear", dependencies=[Depends(require_bearer_token)])
def clear_folder_endpoint(name: str, session: Session = Depends(get_session)) -> dict:
    """Deletes every file in one corpus folder from disk and the index and
    leaves the empty folder. Irreversible; the dashboard asks first."""
    from app.ingestion.documents_actions import FolderNotFound, InvalidFolderName, clear_folder

    try:
        return {"deleted": clear_folder(session, settings.data_dir, name)}
    except InvalidFolderName:
        raise HTTPException(status_code=400, detail="that folder can't be cleared")
    except FolderNotFound:
        raise HTTPException(status_code=404, detail="no such folder")


@app.post("/documents/reprocess", dependencies=[Depends(require_bearer_token)])
def documents_reprocess_endpoint(payload: DocumentIdsRequest, session: Session = Depends(get_session)) -> dict:
    """Runs the selected documents through conversion and indexing again
    (after fixing the cause of a failure, or changing the OCR settings)."""
    from app.ingestion.documents_actions import reprocess_documents

    ids = reprocess_documents(session, _checked_ids(payload))
    convert_enqueued = run_convert_enqueue(session, ids, queue=UPLOAD_QUEUE) if ids else {}
    return {"reprocessed": len(ids), "convert_enqueued": convert_enqueued}


# Phase 7: serve the built React dashboard as static files so the whole
# app is one process, one port. Registered last so it doesn't shadow the
# API routes above (FastAPI matches routes in registration order). In
# the Docker image, DASHBOARD_DIST_DIR points at the dashboard-build
# stage's output (see backend/Dockerfile); for local `uvicorn` dev it
# falls back to dashboard/dist relative to this repo, which is fine to
# be missing (before `npm run build` has run once) — the dashboard is
# served by Vite's own dev server (localhost:5173) then.
#
# A plain StaticFiles mount at "/" would swallow every path itself and
# 404 on anything that isn't a real file on disk — breaking a refresh or
# direct link to a client-side route like /ask. This catch-all serves
# the exact file when one exists (JS/CSS/icons under assets/, favicon,
# etc.) and falls back to index.html otherwise, letting React Router's
# BrowserRouter handle the rest client-side.
_dashboard_dist = (
    Path(settings.dashboard_dist_dir)
    if settings.dashboard_dist_dir
    else Path(__file__).resolve().parent.parent.parent / "dashboard" / "dist"
)
if _dashboard_dist.exists():

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_dashboard(full_path: str) -> FileResponse:
        candidate = _dashboard_dist / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(_dashboard_dist / "index.html")
