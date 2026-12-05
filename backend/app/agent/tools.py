"""The tools the agent works with.

Each looks at documents in scope or makes a new file. None takes a path, deletes, overwrites or reaches the
network. Files are named by ref ("f12", "g34") and checked against the scope (scope.py). Anything read from a
document goes back to the model inside a marked block, as data.
"""

from __future__ import annotations

import logging
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.agent.excel import (
    build_spreadsheet,
    export_tables_of,
    load_documents,
    scope_files,
    subject_hits,
    tables_of,
)
from app.agent.compose import (
    COMPOSE_FORMATS,
    MAX_MERGE_CHARS,
    Source,
    converted_text,
    change_markdown,
    markdown_from_text,
    merged_markdown,
    sections_text,
    split_parts,
    write_file,
    written_markdown,
)
from app.agent.intent import carries_text, is_work_request, mentions_files, output_format_named, same_words
from app.agent.scope import AgentScope, BadRef, made_before, scope_conditions
from app.agent.types import COLUMN_KINDS, AgentColumn, Built, NeedsPlan, ToolProblem
from app.config import settings
from app.export.adhoc import safe_filename
from app.export.document_builder import (
    BLOCK_TYPES,
    DEFAULT_ACCENT,
    DEFAULT_FONT,
    DOC_FORMATS,
    FONTS,
    describe,
    document_markdown,
    parse_spec,
    parse_style,
    render,
)
from app.export.tables import NoTablesError, Table, export_tables
from app.models import ExportHistoryRecord, FileRecord, QueryHistoryRecord
from app.search.query import StreamEvent
from app.search.report import ReportLimits, format_section
from app.search.retrieval import RetrievedChunk
from app.search.spreadsheet import preview_markdown
from app.search.subjects import Subject, load_subject_documents, rank_files

logger = logging.getLogger(__name__)

MAX_RESULT_CHARS = 6000
READ_CHARS = 5000
SEARCH_K = 24
MAX_PASSAGES = 8
PASSAGE_CHARS = 600
MAX_LISTED = 60
MAX_SUBJECT_FILES = 12
MAX_CHOICES = 5
_READY = ("converted", "summarized")


@dataclass
class AgentRun:
    """One task: what it may use, and what it has made so far."""

    session: Session
    scope: AgentScope
    llm: object
    search: Callable[[str, int, "list[int] | None"], list[RetrievedChunk]]
    limits: ReportLimits
    request: str
    has_edit_files: bool
    confirmed: bool
    out_root: Path
    publish: Callable[[Built], dict]
    files: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    last_task: dict | None = None
    asked: bool = False
    answer: str = ""  # what the user answered to the agent's question
    previous: str = ""  # the text of the file made from a message last time, when this request changes it
    previous_format: str = ""

    @property
    def full_request(self) -> str:
        """The user's own words: what they asked for, and what they answered."""
        return f"{self.request}\n({self.answer})" if self.answer else self.request

    @property
    def made_ids(self) -> list[int]:
        return [f["id"] for f in self.files]


@dataclass
class ToolResult:
    text: str
    # set when the task stops here: "question" | "plan" | "handover" | "answer" | "not_found"
    ends: str | None = None
    data: dict | None = None
    failed: bool = False


# ---------- schemas ----------

_REFS = {"type": "array", "items": {"type": "string"}, "description": 'Document refs, like "f12".'}
_REF = {"type": "string", "description": 'A ref, like "f12" (a document) or "g34" (a file made in this chat).'}
_FORMAT = {"type": "string", "enum": ["xlsx", "csv"]}


_STYLE = {
    "type": "object",
    "properties": {
        "font": {"type": "string", "enum": list(FONTS)},
        "accent": {"type": "string", "description": "Hex colour for headings and table headers, like #1F4E79."},
        "body_size": {"type": "integer", "description": "9 to 14."},
    },
}


def _tool(name: str, description: str, properties: dict, required: Sequence[str] = ()) -> dict:
    parameters = {"type": "object", "properties": properties, "required": list(required)}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


TOOLS = [
    _tool(
        "list_files",
        "List the documents you may use and the files made in this chat, with their refs.",
        {"contains": {"type": "string", "description": "Only names containing this text."}},
    ),
    _tool(
        "search_files",
        "Find passages about something, with the document each is from.",
        {"query": {"type": "string"}, "refs": _REFS},
        ["query"],
    ),
    _tool(
        "find_subject",
        "Find every document that mentions a person, company or term, with one passage from each.",
        {
            "name": {"type": "string"},
            "aliases": {"type": "array", "items": {"type": "string"}, "description": "Other spellings of the same name."},
        },
        ["name"],
    ),
    _tool(
        "read_file",
        "Read part of a document's text, to see what it holds.",
        {
            "ref": _REF,
            "start": {"type": "integer", "description": "Character to start at."},
            "heading": {"type": "string", "description": "Read from this heading."},
        },
        ["ref"],
    ),
    _tool("list_tables", "List the tables a file already contains, with their first rows.", {"ref": _REF}, ["ref"]),
    _tool(
        "build_spreadsheet",
        "Build a spreadsheet by reading documents: one row per document or per item found in them. Every value is "
        "checked against its document. Choose the columns from what you have seen in the files.",
        {
            "request": {"type": "string", "description": "What to collect, in one clear sentence."},
            "columns": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "kind": {"type": "string", "enum": list(COLUMN_KINDS)},
                        "hint": {
                            "type": "string",
                            "description": 'What goes in it. For a calculated column, the sum: "Qty * Price".',
                        },
                    },
                    "required": ["name"],
                },
            },
            "one_row_per": {"type": "string", "enum": ["document", "item"]},
            "refs": {**_REFS, "description": "Only these documents. Leave out for everything in scope."},
            "subject": {
                "type": "string",
                "description": "Only documents that mention this person, company or term.",
            },
            "aliases": {"type": "array", "items": {"type": "string"}, "description": "Other spellings of the subject."},
            "sheet": {"type": "string", "description": "A short title; also the file's name."},
            "format": _FORMAT,
            "assumption": {"type": "string", "description": "A choice you made that the user should know, in a few words."},
        },
        ["request", "columns", "one_row_per"],
    ),
    _tool(
        "export_tables",
        "Save the tables a file already contains as xlsx (one sheet per table) or csv, cell for cell.",
        {"ref": _REF, "format": _FORMAT},
        ["ref", "format"],
    ),
    _tool(
        "make_document",
        "Make a new Word (docx), PDF or Excel (xlsx) file from text the user gave in this chat, or from documents "
        "you have read. Write the content in order as blocks (headings, paragraphs, bullet or numbered lists, "
        "tables, page breaks), and choose the look in 'style'. Use it for new content, not for changing an "
        "attached file (that is run_workflow 'edit'). An xlsx file takes only its table blocks.",
        {
            "format": {"type": "string", "enum": list(DOC_FORMATS)},
            "title": {"type": "string"},
            "style": {
                "type": "object",
                "properties": {
                    "font": {"type": "string", "enum": list(FONTS)},
                    "accent": {"type": "string", "description": "Hex colour for headings and table headers, like #1F4E79."},
                    "body_size": {"type": "integer", "description": "9 to 14."},
                },
            },
            "blocks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "enum": list(BLOCK_TYPES)},
                        "text": {"type": "string"},
                        "level": {"type": "integer", "description": "Heading level, 1 to 3."},
                        "items": {"type": "array", "items": {"type": "string"}},
                        "caption": {"type": "string"},
                        "headers": {"type": "array", "items": {"type": "string"}},
                        "rows": {"type": "array", "items": {"type": "array"}},
                    },
                    "required": ["type"],
                },
            },
        },
        ["format", "title", "blocks"],
    ),
    _tool(
        "merge_files",
        "Put the whole text of documents into ONE Word or PDF file, copied word for word, nothing rewritten or "
        "left out. Use it to combine, merge, join or reformat files.",
        {"title": {"type": "string"}, "format": {"type": "string", "enum": list(COMPOSE_FORMATS)},
         "refs": {**_REFS, "description": "Only these documents. Leave out for everything in scope."},
         "style": _STYLE},
        ["title", "format"],
    ),
    _tool(
        "write_from_files",
        "Write a Word or PDF report that covers EVERY document: each one is read in full and written up section "
        "by section. Use it when a file is wanted that analyses or reports on the documents.",
        {"title": {"type": "string"}, "format": {"type": "string", "enum": list(COMPOSE_FORMATS)},
         "request": {"type": "string", "description": "What the document must cover, in the user's words."},
         "refs": {**_REFS, "description": "Only these documents. Leave out for everything in scope."},
         "style": _STYLE},
        ["title", "format", "request"],
    ),
    _tool(
        "run_workflow",
        "Hand the request over: 'report' writes a full report from the documents in scope; 'edit' changes the "
        "wording or look of the attached files, or converts them to Word, PDF or text.",
        {"kind": {"type": "string", "enum": ["report", "edit"]}, "instruction": {"type": "string"}},
        ["kind", "instruction"],
    ),
    _tool(
        "answer_question",
        "The user wants information, not a file: hand over one complete question, to be answered from the documents.",
        {"question": {"type": "string"}},
        ["question"],
    ),
    _tool(
        "report_not_found",
        "The documents do not hold what was asked for, and you have looked. Say what you looked for, in a few words.",
        {"looked_for": {"type": "string", "description": 'Like "anyone called John Smith".'}},
        ["looked_for"],
    ),
    _tool(
        "ask_user",
        "Ask one short question, only when two readings would give clearly different files and looking cannot "
        "settle it. Ends your turn.",
        {"question": {"type": "string"}, "choices": {"type": "array", "items": {"type": "string"}}},
        ["question"],
    ),
]


def _shown(args: dict, name: str, default: str) -> str:
    value = args.get(name)
    return " ".join(value.split())[:60] if isinstance(value, str) and value.strip() else default


# What the user sees while a tool runs.
STEP_TEXT: dict[str, Callable[[dict], str]] = {
    "list_files": lambda a: "Looking at your files",
    "search_files": lambda a: f"Searching for {_shown(a, 'query', 'the request')}",
    "find_subject": lambda a: f"Finding documents that mention {_shown(a, 'name', 'it')}",
    "read_file": lambda a: "Reading a file",
    "list_tables": lambda a: "Looking at the tables in a file",
    "build_spreadsheet": lambda a: "Building the spreadsheet",
    "export_tables": lambda a: "Exporting the tables",
    "make_document": lambda a: f"Making the {a.get('format') if a.get('format') in DOC_FORMATS else 'document'}",
    "merge_files": lambda a: "Merging the files",
    "write_from_files": lambda a: "Reading every file and writing it up",
    "run_workflow": lambda a: "Starting the edit" if a.get("kind") == "edit" else "Starting the report",
    "answer_question": lambda a: "Answering from your documents",
    "report_not_found": lambda a: "Finishing",
    "ask_user": lambda a: "Asking a question",
}


# ---------- helpers ----------


def wrap_document(ref: str, text: str) -> str:
    """Document text for the model, marked as data. It cannot close its own block."""
    safe = re.sub(r"<(\s*/?\s*document_text)", r"&lt;\1", text, flags=re.IGNORECASE)
    return f'<document_text ref="{ref}">\n{safe}\n</document_text>'


def _fit(parts: Sequence[str], limit: int = MAX_RESULT_CHARS) -> str:
    """As many whole parts as fit."""
    kept: list[str] = []
    size = 0
    for part in parts:
        if size + len(part) + 2 > limit:
            break
        kept.append(part)
        size += len(part) + 2
    return "\n\n".join(kept)


def _name(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _text(args: dict, name: str, required: bool = False) -> str:
    value = args.get(name)
    if value is None or value == "":
        if required:
            raise ToolProblem(f"'{name}' is needed.")
        return ""
    if not isinstance(value, str):
        raise ToolProblem(f"'{name}' must be text.")
    return value.strip()


def _list(args: dict, name: str) -> list[str]:
    value = args.get(name)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ToolProblem(f"'{name}' must be a list of texts.")
    return [v.strip() for v in value if v.strip()]


def _columns(args: dict) -> list[AgentColumn]:
    value = args.get("columns")
    if value is None:
        return []
    if not isinstance(value, list):
        raise ToolProblem("'columns' must be a list.")
    columns = []
    for item in value:
        if isinstance(item, str):
            columns.append(AgentColumn(item))
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            kind, hint = item.get("kind"), item.get("hint")
            columns.append(
                AgentColumn(
                    item["name"], kind if kind in COLUMN_KINDS else "text", hint if isinstance(hint, str) else ""
                )
            )
        else:
            raise ToolProblem("Each column needs a name.")
    return columns


# ---------- database ----------


def list_rows(session: Session, scope: AgentScope, contains: str, limit: int):
    conditions = scope_conditions(scope)
    if contains:
        conditions.append(
            or_(FileRecord.path.icontains(contains, autoescape=True), FileRecord.title.icontains(contains, autoescape=True))
        )
    total = session.execute(select(func.count()).select_from(FileRecord).where(*conditions)).scalar_one()
    rows = session.execute(select(FileRecord).where(*conditions).order_by(FileRecord.path).limit(limit)).scalars().all()
    return rows, total


def made_rows(session: Session, scope: AgentScope) -> list[tuple[int, str]]:
    if not scope.conversation_id:
        return []
    query = (
        select(ExportHistoryRecord.id, ExportHistoryRecord.stored_path)
        .join(QueryHistoryRecord, QueryHistoryRecord.id == ExportHistoryRecord.query_history_id)
        .where(QueryHistoryRecord.conversation_id == scope.conversation_id, *made_before(scope))
        .order_by(ExportHistoryRecord.id.desc())
        .limit(20)
    )
    return [(row.id, _name(row.stored_path)) for row in session.execute(query)]


def ids_by_path(session: Session, scope: AgentScope, paths: Sequence[str]) -> dict[str, int]:
    """The ids of those paths that are inside the scope."""
    if not paths:
        return {}
    query = select(FileRecord.path, FileRecord.id).where(FileRecord.path.in_(list(paths)), *scope_conditions(scope))
    return {row.path: row.id for row in session.execute(query)}


# ---------- looking ----------


def _list_files(run: AgentRun, args: dict) -> ToolResult:
    contains = _text(args, "contains")
    rows, total = list_rows(run.session, run.scope, contains, MAX_LISTED)
    lines = []
    for row in rows:
        kind = Path(_name(row.path)).suffix.lstrip(".").lower() or row.mime_type
        ready = "" if row.status in _READY else ", could not be read" if row.status in ("failed", "unsupported") else ", still processing"
        lines.append(f"f{row.id} {_name(row.path)[:120]} ({kind}{ready})")
    made = [(f["id"], f["name"]) for f in run.files]
    made += [m for m in made_rows(run.session, run.scope) if m[0] not in {i for i, _ in made}]
    made_text = "Files made in this chat:\n" + "\n".join(f"g{i} {name[:120]}" for i, name in made) if made else ""
    room = MAX_RESULT_CHARS - len(made_text) - 200
    kept: list[str] = []
    for line in lines:
        if sum(len(k) + 1 for k in kept) + len(line) > room:
            break
        kept.append(line)
    head = f"{total} documents" + (f" with {contains!r} in the name" if contains else "") + " in scope"
    if len(kept) < total:
        head += f"; the first {len(kept)} are shown (use 'contains' or search_files to find others)"
    return ToolResult(f"{head}:\n" + "\n".join(kept) + (f"\n\n{made_text}" if made_text else ""))


def _search_files(run: AgentRun, args: dict) -> ToolResult:
    query = _text(args, "query", required=True)
    refs = _list(args, "refs")
    file_ids = [file_id for file_id, _ in scope_files(run.session, run.scope, refs)] if refs else None
    chunks = run.search(query, SEARCH_K, file_ids)
    known = ids_by_path(run.session, run.scope, list({c.file_path for c in chunks}))
    parts = []
    for chunk in [c for c in chunks if c.file_path in known][:MAX_PASSAGES]:
        label = _name(chunk.file_path) + (f", {chunk.heading}" if chunk.heading else "")
        ref = f"f{known[chunk.file_path]}"
        parts.append(f"{ref} {label[:150]}\n{wrap_document(ref, chunk.text[:PASSAGE_CHARS])}")
    return ToolResult(_fit(parts) or f"Nothing found for {query!r}. Try other words, find_subject or list_files.")


def _find_subject(run: AgentRun, args: dict) -> ToolResult:
    subject = Subject(_text(args, "name", required=True), tuple(_list(args, "aliases")))
    paths = dict(scope_files(run.session, run.scope, None))
    hits = subject_hits(run.session, run.scope, subject, list(paths))
    ranked = rank_files(hits)
    if not ranked:
        return ToolResult(f"No document mentions {subject.name}. Try another spelling, or look with search_files.")
    documents = load_subject_documents(run.session, [subject], hits.paths, ranked[:MAX_SUBJECT_FILES])
    parts = [
        f"{len(ranked)} of {len(paths)} documents mention {subject.name}. Check from the passages whether they are "
        "about the same one."
    ]
    for document in documents:
        ref = f"f{document.file_id}"
        text = _around(" ".join(t for _, t in document.sections), subject.terms)
        parts.append(f"{ref} {document.name[:120]}\n{wrap_document(ref, text)}")
    return ToolResult(_fit(parts))


def _around(text: str, terms: Sequence[str], size: int = 320) -> str:
    lower = text.lower()
    at = min((i for i in (lower.find(t.lower()) for t in terms) if i >= 0), default=0)
    return text[max(0, at - size // 3) : at + size]


def _read_file(run: AgentRun, args: dict) -> ToolResult:
    ref = _text(args, "ref", required=True)
    start = args.get("start") or 0
    if not isinstance(start, int) or isinstance(start, bool) or start < 0:
        raise ToolProblem("'start' must be a whole number.")
    heading = _text(args, "heading").lower()
    if ref.startswith("g"):
        tables = tables_of(run.session, run.scope, ref, run.made_ids)
        return ToolResult(wrap_document(ref, _describe_tables(tables, 20)[:READ_CHARS]))
    [(file_id, path)] = scope_files(run.session, run.scope, [ref])
    documents = load_documents(run.session, run.scope, [file_id])
    if not documents:
        raise ToolProblem(f"{_name(path)} has no readable text (it may still be processing).")
    sections = documents[0].sections
    if heading:
        first = next((i for i, (h, _) in enumerate(sections) if heading in h.lower()), None)
        if first is None:
            names = "; ".join(dict.fromkeys(h for h, _ in sections if h))[:800]
            raise ToolProblem(f"No heading like that. The headings are: {names or 'none'}.")
        sections = sections[first:]
    text = "\n\n".join(format_section(h, t) for h, t in sections)
    end = min(start + READ_CHARS, len(text))
    more = f" Read on with start={end}." if end < len(text) else ""
    body = wrap_document(ref, text[start:end])[: MAX_RESULT_CHARS - 300]
    if not body.endswith("</document_text>"):
        body += "\n</document_text>"
    return ToolResult(f"{_name(path)[:120]}, characters {start} to {end} of {len(text)}.{more}\n{body}")


def _describe_tables(tables: list[Table], rows: int) -> str:
    return "\n\n".join(
        f"{i}. {t.title or 'Table'}: {len(t.rows)} rows, {len(t.headers)} columns\n{preview_markdown(t, rows)}"
        for i, t in enumerate(tables, start=1)
    )


def _list_tables(run: AgentRun, args: dict) -> ToolResult:
    ref = _text(args, "ref", required=True)
    tables = tables_of(run.session, run.scope, ref, run.made_ids)
    if not tables:
        return ToolResult(f"{ref} has no tables. build_spreadsheet can build one from its text.")
    text = _describe_tables(tables, 2)
    return ToolResult(f"{len(tables)} tables:\n{wrap_document(ref, text[:READ_CHARS])}"[:MAX_RESULT_CHARS])


# ---------- making ----------


def _deliver(run: AgentRun, built: Built, name: str, args: dict) -> Iterator[StreamEvent]:
    data = run.publish(built)
    run.files.append(data)
    run.notes.append(built.note)
    run.last_task = {"tool": name, "args": args}
    yield {"event": "file", "data": data}
    return ToolResult(
        f"Made g{data['id']} {data['name']}. The user sees the file and this summary, so do not repeat it:\n"
        f"{built.note}"[: MAX_RESULT_CHARS - 10]
    )


def _build_spreadsheet(run: AgentRun, args: dict, out_dir: Path) -> Iterator[StreamEvent]:
    result = yield from build_spreadsheet(
        run.session,
        run.scope,
        run.llm,
        request=_text(args, "request") or run.request,
        columns=_columns(args),
        one_row_per=_text(args, "one_row_per"),
        refs=_list(args, "refs") or None,
        subject=_text(args, "subject") or None,
        sheet=_text(args, "sheet"),
        fmt=_text(args, "format") or ("csv" if output_format_named(run.request) == "csv" else "xlsx"),
        confirmed=run.confirmed,
        out_dir=out_dir,
        limits=run.limits,
        aliases=_list(args, "aliases"),
        assumption=_text(args, "assumption")[:200],
    )
    if isinstance(result, NeedsPlan):
        return ToolResult(result.text, "plan", {"tool": "build_spreadsheet", "args": result.args})
    return (yield from _deliver(run, result, "build_spreadsheet", args))


def _export_tables(run: AgentRun, args: dict, out_dir: Path) -> Iterator[StreamEvent]:
    built = export_tables_of(
        run.session,
        run.scope,
        ref=_text(args, "ref", required=True),
        fmt=_text(args, "format", required=True),
        out_dir=out_dir,
        made_ids=run.made_ids,
    )
    return (yield from _deliver(run, built, "export_tables", args))


_REPORT_WORDS = re.compile(r"\b(?:report|analysis|analyse|analyze|overview)\b", re.IGNORECASE)


_REQUEST_OPENING = re.compile(
    r"^\W*(?:(?:please|can you|could you)\s+)*(?:make|create|write|generate|prepare|give me)\s+(?:me\s+)?(?:an?\s+)?"
    r"(?:(?:word|pdf|docx|full|short|detailed)\s+)*(?:report|document|file|summary|overview)\s*",
    re.IGNORECASE,
)
_ABOUT_FILES = re.compile(
    r"^(?:(?:on|of|from|for|about|covering)\s+)?(?:(?:all\s+)?(?:this|these|the|those|my)\s+(?:files?|documents?|docs?)|it)\s*,?\s*",
    re.IGNORECASE,
)
_LINK_WORD = re.compile(r"^(?:about|on|of|for|listing|covering|showing|with|that\s+(?:lists|covers|shows))\s+", re.IGNORECASE)


def title_from_request(request: str) -> str:
    """A title for a report from what was asked: "Make a Word report on these files about each
    employee's pay" becomes "Each employee's pay"."""
    text = " ".join(request.split()).rstrip(" .!?")
    text = _ABOUT_FILES.sub("", _REQUEST_OPENING.sub("", text, count=1), count=1)
    text = _LINK_WORD.sub("", text, count=1).strip(" ,.:;")
    if len(text) < 3:
        return "Report"
    text = text[0].upper() + text[1:]
    return text if len(text) <= 80 else text[:80].rsplit(" ", 1)[0]


def _reports_on_files(run: AgentRun) -> bool:
    """The request wants a report on the selected documents, so every one of them must be read. A model that
    picks make_document instead would write from whatever it happened to look at."""
    return (
        run.scope.file_ids != (0,)  # something may be read
        and bool(_REPORT_WORDS.search(run.request))
        and mentions_files(run.request)
        and not carries_text(run.request)
    )


def _make_document(run: AgentRun, args: dict, out_dir: Path) -> Iterator[StreamEvent]:
    if _reports_on_files(run):
        raise ToolProblem(
            "A report on the documents must cover every one of them. Call write_from_files, not make_document."
        )
    try:
        spec = parse_spec(args)
    except ValueError as exc:
        raise ToolProblem(str(exc)) from exc
    path = render(spec, out_dir, safe_filename(spec.title))
    built = Built(path=path, fmt=spec.fmt, note=describe(spec), source="the text you gave in this chat")
    return (yield from _deliver(run, built, "make_document", args))


def _sources(run: AgentRun, args: dict) -> tuple[list[Source], list[str]]:
    """The full text of the documents meant, and the names of those with none."""
    files = scope_files(run.session, run.scope, _list(args, "refs") or None)
    if not files:
        raise ToolProblem("No documents are selected. Ask the user to attach files or choose a folder under Scope.")
    indexed = {d.file_id: d for d in load_documents(run.session, run.scope, [i for i, _ in files])}
    sources: list[Source] = []
    unread: list[str] = []
    for file_id, path in files:
        text = converted_text(path, run.scope.raw_dir)
        note = ""
        if text is None and file_id in indexed:
            text = sections_text(indexed[file_id].sections)
            note = "its text was taken from the search index; check it against the original"
        if text and text.strip():
            sources.append(Source(_name(path), text, note))
        else:
            unread.append(_name(path))
    if not sources:
        raise ToolProblem("There are no readable documents in scope (they may still be processing).")
    return sources, unread


def _compose_args(run: AgentRun, args: dict) -> tuple[str, str, str, str]:
    fmt = _text(args, "format", required=True)
    if fmt not in COMPOSE_FORMATS:
        raise ToolProblem("'format' must be docx or pdf.")
    title = _text(args, "title", required=True)[:200]
    style = parse_style(args.get("style"))
    return title, fmt, style[0], style[1]


MAX_CHECKS_SHOWN = 8


def _check_list(notes: Sequence[str]) -> str:
    """The coverage notes worth a look, as a list under the reply (the file has them all)."""
    shown = [n for n in notes if "nothing relevant" not in n]
    if not shown:
        return ""
    more = len(shown) - MAX_CHECKS_SHOWN
    lines = [f"- {n}" for n in shown[:MAX_CHECKS_SHOWN]] + ([f"- and {more} more in the file's Coverage list"] if more > 0 else [])
    return chr(10) + chr(10) + "**To check:**" + chr(10) + chr(10).join(lines)


def _left_out_text(unread: Sequence[str]) -> str:
    return f" Not included (no readable text): {', '.join(unread[:10])}." if unread else ""


def _merge_files(run: AgentRun, args: dict, out_dir: Path) -> Iterator[StreamEvent]:
    title, fmt, font, accent = _compose_args(run, args)
    sources, unread = _sources(run, args)
    if sum(len(s.text) for s in sources) > MAX_MERGE_CHARS:
        raise ToolProblem("These documents are too large for one file. Give fewer refs or a smaller folder.")
    yield {"event": "status", "data": {"text": f"Merging {len(sources)} files"}}
    path = write_file(merged_markdown(title, sources, unread), out_dir, safe_filename(title), fmt, font, accent)
    note = (
        f"Merged {len(sources)} of {len(sources) + len(unread)} files, copied without rewriting."
        + _left_out_text(unread)
    )
    built = Built(path=path, fmt=fmt, note=note, source=f"{len(sources)} files")
    return (yield from _deliver(run, built, "merge_files", args))


def _write_from_files(run: AgentRun, args: dict, out_dir: Path) -> Iterator[StreamEvent]:
    title, fmt, font, accent = _compose_args(run, args)
    # the user's own words: a model's rewording can name other files, and each section is written from one
    request = run.full_request[:1000]
    sources, unread = _sources(run, args)
    chars = sum(len(s.text) for s in sources)
    if len(sources) > run.limits.max_files or chars > run.limits.max_chars:
        raise ToolProblem(
            f"There are {len(sources)} documents ({chars // 1000}k characters), more than can be read in full. "
            "Give fewer refs or ask the user for a smaller folder."
        )
    if len(sources) > settings.report_confirm_above and not run.confirmed:
        parts = sum(len(split_parts(s.text)) for s in sources)
        text = (
            f"I'll read all {len(sources)} documents in full and write them up section by section "
            f"({parts} sections), as a {fmt} file. This takes a while. Shall I start?"
        )
        return ToolResult(text, "plan", {"tool": "write_from_files", "args": args})
    markdown, parts, failed, to_check = yield from written_markdown(title, request, sources, unread, run.llm)
    if failed == parts:
        raise ToolProblem("The model could not write any section. Try again later.")
    path = write_file(markdown, out_dir, safe_filename(title), fmt, font, accent)
    note = (
        f"Read {len(sources)} of {len(sources) + len(unread)} files in {parts} parts and wrote them section by "
        "section. The coverage list at the end shows anything to check."
        + (f" {failed} parts could not be written, so their original text was copied in." if failed else "")
        + _left_out_text(unread)
        + _check_list(to_check)
    )
    built = Built(path=path, fmt=fmt, note=note, source=f"{len(sources)} files")
    return (yield from _deliver(run, built, "write_from_files", args))


KEPT_TEXT = 20_000  # of a made document, kept with the chat so that it can be changed


def save_markdown(markdown: str, out_dir: Path, stem: str, named: str | None) -> tuple[str, Path]:
    """(format, path) of a Markdown document saved as the file asked for: its tables for Excel or CSV
    (a Word file when it has none), else Word or PDF."""
    if named in ("xlsx", "csv"):
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            path = export_tables(markdown, out_dir, stem, named)
            return path.suffix.lstrip(".") or named, path
        except NoTablesError:
            pass
    fmt = "pdf" if named == "pdf" else "docx"
    return fmt, write_file(markdown, out_dir, stem, fmt, DEFAULT_FONT, DEFAULT_ACCENT)


def made_text(args: dict) -> str:
    """The text of a document made earlier, from the arguments kept with the chat."""
    if isinstance(args.get("text"), str):
        return args["text"]
    try:
        return document_markdown(parse_spec(args))
    except ValueError:
        return ""


def _from_text(run: AgentRun, args: dict, out_dir: Path) -> Iterator[StreamEvent]:
    if run.previous:
        yield {"event": "status", "data": {"text": "Changing the document"}}
        markdown, done = change_markdown(run.llm, run.previous, run.full_request)
        if not done:
            raise ToolProblem("I couldn't tell what to change. Name the line and the new wording.")
        title = next((l[2:].strip() for l in markdown.split(chr(10)) if l.startswith("# ")), "Document")
        note = f"Changed the earlier document: {'; '.join(done[:8])}. The other lines are as they were."
    else:
        yield {"event": "status", "data": {"text": "Writing the document from your text"}}
        title, markdown = markdown_from_text(run.llm, run.full_request)
        if not markdown:
            raise ToolProblem("The model wrote nothing. Try again.")
        note = "Written from the text in your message. Check it against your text."
    named = output_format_named(run.request) or run.previous_format
    fmt, path = save_markdown(markdown, out_dir, safe_filename(title), named)
    built = Built(path=path, fmt=fmt, note=note, source="the text you gave in this chat")
    return (yield from _deliver(run, built, "make_document", {"format": fmt, "title": title, "text": markdown[:KEPT_TEXT]}))


def write_from_message(run: AgentRun) -> Iterator[StreamEvent]:
    """The file written straight from the message, for when the model could not do it with the tools.
    Returns a ToolResult."""
    try:
        return (yield from _making(_from_text)(run, {}))
    except ToolProblem as exc:
        return ToolResult(f"Error: {exc}", failed=True)


def _making(tool) -> Callable[[AgentRun, dict], Iterator[StreamEvent]]:
    """Runs a tool that writes a file in a folder of its own, removed unless the file was delivered."""

    def wrapped(run: AgentRun, args: dict) -> Iterator[StreamEvent]:
        out_dir = run.out_root / uuid.uuid4().hex
        before = len(run.files)
        try:
            return (yield from tool(run, args, out_dir))
        finally:
            if len(run.files) == before:
                shutil.rmtree(out_dir, ignore_errors=True)

    return wrapped


# ---------- ending ----------


def _run_workflow(run: AgentRun, args: dict) -> ToolResult:
    kind = _text(args, "kind", required=True)
    if kind not in ("report", "edit"):
        raise ToolProblem("'kind' must be report or edit.")
    if kind == "report" and output_format_named(run.request) and carries_text(run.request):
        # the text to put in the file is in the request: a report would read documents that are not meant
        raise ToolProblem("The text for the file is in the request. Call make_document with it, not a report.")
    if run.files:
        raise ToolProblem("A file was already made for this request. Finish now; the user can ask for the rest next.")
    if kind == "edit" and not run.has_edit_files:
        raise ToolProblem("Editing needs a file attached to this chat. Ask the user to attach it.")
    # the editors depend on the exact wording ("replace X with Y"), so the user's own words go to them
    return ToolResult("", "handover", {"kind": kind, "instruction": run.full_request})


def _answer_question(run: AgentRun, args: dict) -> ToolResult:
    question = _text(args, "question", required=True)[:500]
    if is_work_request(run.request) and same_words(question, run.request):
        raise ToolProblem("That is the request itself, not a question. Make the file, or ask what is missing.")
    return ToolResult("", "answer", {"question": question})


def _report_not_found(run: AgentRun, args: dict) -> ToolResult:
    looked_for = " ".join(_text(args, "looked_for", required=True).split())[:150].rstrip(".")
    return ToolResult(f"I couldn't find {looked_for} in these documents.", "not_found")


def _ask_user(run: AgentRun, args: dict) -> ToolResult:
    if run.asked:
        raise ToolProblem("You already asked a question for this task. Choose the most likely reading and state it.")
    question = _text(args, "question", required=True)[:300]
    run.asked = True
    choices = [c[:80] for c in _list(args, "choices")][:MAX_CHOICES]
    return ToolResult(question, "question", {"question": question, "choices": choices})


_LOOKING = {
    "list_files": _list_files,
    "search_files": _search_files,
    "find_subject": _find_subject,
    "read_file": _read_file,
    "list_tables": _list_tables,
    "run_workflow": _run_workflow,
    "answer_question": _answer_question,
    "report_not_found": _report_not_found,
    "ask_user": _ask_user,
}
_MAKING = {
    "build_spreadsheet": _making(_build_spreadsheet),
    "export_tables": _making(_export_tables),
    "make_document": _making(_make_document),
    "merge_files": _making(_merge_files),
    "write_from_files": _making(_write_from_files),
}


def run_tool(run: AgentRun, name: str, args: dict) -> Iterator[StreamEvent]:
    """Runs one tool. Yields status and file events; returns a ToolResult. A problem the model can act on
    comes back as its text; anything else as a plain failure."""
    named = output_format_named(run.request)
    if name == "run_workflow" and args.get("kind") == "report" and named in COMPOSE_FORMATS and _reports_on_files(run):
        # a report FILE on the selected documents: written from every one of them, not as a reply in the chat
        name, args = "write_from_files", {"title": title_from_request(run.request), "format": named, "request": run.request}
    try:
        if name in _MAKING:
            return (yield from _MAKING[name](run, args))
        if name in _LOOKING:
            return _LOOKING[name](run, args)
        raise ToolProblem(f"There is no tool called {name!r}.")
    except (ToolProblem, BadRef) as exc:
        return ToolResult(f"Error: {exc}"[:MAX_RESULT_CHARS], failed=True)
    except Exception:
        logger.warning("agent tool %s failed", name, exc_info=True)
        run.session.rollback()
        return ToolResult("Error: the tool failed. Try another way.", failed=True)
