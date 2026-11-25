"""Which documents a request may use.

Every tool works inside an AgentScope. A model names files by ref ("f12" for a document, "g34" for a file
this chat made); code turns the ref into a row only when it is inside the scope, so nothing a model or a
document says can reach another file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from sqlalchemy import and_, not_, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.conversation.state import ChatState, existing_files
from app.ingestion.folders import list_top_level_folders
from app.ingestion.uploads import UPLOAD_FOLDER_NAME
from app.models import ExportHistoryRecord, FileRecord, QueryHistoryRecord

SCOPE_QUESTION = "Which documents should I use?"
ALL_DOCUMENTS = "All documents"
MAX_FOLDER_CHOICES = 5

_DOC_REF = re.compile(r"f(\d{1,15})")
_MADE_REF = re.compile(r"g(\d{1,15})")


class BadRef(ValueError):
    """A file that does not exist or is outside the scope."""


@dataclass(frozen=True)
class AgentScope:
    raw_dir: str
    folders: tuple[str, ...]
    file_ids: tuple[int, ...]
    author: str | None
    title: str | None
    conversation_id: str
    # regenerating an earlier reply: files this chat made from that turn on are not visible
    before_id: int | None = None


def resolve_scope(session: Session, payload, state: ChatState, raw_dir: str) -> AgentScope | None:
    """The scope of a request: its attached files, else its folders or the whole library. With nothing
    selected: the chat's files, else the documents the user chose when asked. None when there is nothing."""

    def scope(folders: Sequence[str] = (), file_ids: Sequence[int] = ()) -> AgentScope:
        return AgentScope(
            raw_dir,
            tuple(folders),
            tuple(file_ids),
            payload.author,
            payload.title,
            payload.conversation_id or "",
            getattr(payload, "before_history_id", None),
        )

    if payload.file_ids:
        return scope(file_ids=payload.file_ids)
    if not payload.chat_only:
        return scope(folders=payload.folders or ())
    kept = existing_files(session, state.file_ids)
    if kept:
        return scope(file_ids=kept)
    if state.scope:
        return scope(folders=state.scope.get("folders") or ())
    return None


def _under(raw_dir: str, folder: str):
    base = raw_dir.rstrip("/\\")
    # stored paths use the separator of the machine that scanned them
    return or_(
        *(FileRecord.path.startswith(f"{base}{sep}{folder}{sep}", autoescape=True) for sep in ("/", "\\"))
    )


def scope_conditions(scope: AgentScope) -> list:
    conditions = []
    if scope.file_ids:
        conditions.append(FileRecord.id.in_(scope.file_ids))
    elif scope.folders:
        conditions.append(or_(*(_under(scope.raw_dir, folder) for folder in scope.folders)))
    else:
        # the library: other chats' attachments are not part of it
        conditions.append(not_(_under(scope.raw_dir, UPLOAD_FOLDER_NAME)))
    if scope.author:
        conditions.append(FileRecord.author.icontains(scope.author, autoescape=True))
    if scope.title:
        conditions.append(FileRecord.title.icontains(scope.title, autoescape=True))
    return conditions


def _ref_id(pattern: re.Pattern, ref) -> int:
    match = pattern.fullmatch(ref) if isinstance(ref, str) else None
    if match is None:
        raise BadRef(f"{ref!r} is not a file reference. Use one from list_files, search_files or find_subject.")
    return int(match.group(1))


def resolve_docs(session: Session, scope: AgentScope, refs: Sequence[str]) -> list[FileRecord]:
    ids = list(dict.fromkeys(_ref_id(_DOC_REF, ref) for ref in refs))
    rows = session.execute(select(FileRecord).where(FileRecord.id.in_(ids), *scope_conditions(scope))).scalars()
    found = {row.id: row for row in rows}
    missing = [f"f{i}" for i in ids if i not in found]
    if missing:
        raise BadRef(f"{', '.join(missing)} is not one of the documents you may use.")
    return [found[i] for i in ids]


def made_before(scope: AgentScope) -> list:
    return [] if scope.before_id is None else [QueryHistoryRecord.id < scope.before_id]


def resolve_made(session: Session, scope: AgentScope, ref: str, made_ids: Sequence[int] = ()) -> ExportHistoryRecord:
    """A file this chat made earlier, or one this run just recorded (`made_ids`)."""
    export_id = _ref_id(_MADE_REF, ref)
    if export_id in made_ids:
        record = session.get(ExportHistoryRecord, export_id)
    else:
        record = session.execute(
            select(ExportHistoryRecord)
            .join(QueryHistoryRecord, QueryHistoryRecord.id == ExportHistoryRecord.query_history_id)
            .where(
                and_(
                    ExportHistoryRecord.id == export_id,
                    QueryHistoryRecord.conversation_id == scope.conversation_id,
                    QueryHistoryRecord.conversation_id != "",
                    *made_before(scope),
                )
            )
        ).scalar_one_or_none()
    if record is None:
        raise BadRef(f"{ref} is not a file made in this chat.")
    return record


# ---------- when nothing is selected ----------


def library_folders() -> list[str]:
    return list_top_level_folders(Path(settings.data_dir) / "raw")


def scope_question() -> tuple[str, list[str]]:
    return SCOPE_QUESTION, [ALL_DOCUMENTS, *library_folders()[:MAX_FOLDER_CHOICES]]


def scope_from_answer(answer: str) -> dict | None:
    """What the user chose ("All documents", a folder's name), or None when it is something else."""
    text = re.sub(r"^the\s+|\s+(?:folder|documents|files)$", "", " ".join(answer.lower().split()).strip(" ."))
    if text in ("all", "everything", "all of them"):
        return {"all": True}
    for folder in library_folders():
        if folder.lower() == text or folder.lower() == answer.strip().lower():
            return {"folders": [folder]}
    return None
