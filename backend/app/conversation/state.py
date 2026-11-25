"""A chat's stored state (the conversation_state table): its files, summary, waiting question, chosen
scope and last built file. Deleted with the chat (app/history/store.py)."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import ConversationStateRecord, FileRecord

_FIELDS = ("file_ids", "summary", "summary_through_id", "pending", "scope", "last_task")


@dataclass
class ChatState:
    conversation_id: str
    file_ids: list[int] = field(default_factory=list)
    summary: str = ""
    summary_through_id: int = 0
    pending: dict | None = None
    scope: dict | None = None
    last_task: dict | None = None


def load_state(session: Session, conversation_id: str) -> ChatState:
    """The chat's state; an empty one when there is none (or the chat has no id)."""
    if not conversation_id:
        return ChatState("")
    record = session.execute(
        select(ConversationStateRecord)
        .where(ConversationStateRecord.conversation_id == conversation_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if record is None:
        return ChatState(conversation_id)
    return ChatState(conversation_id, **{name: getattr(record, name) for name in _FIELDS})


def save_state(session: Session, conversation_id: str, **fields) -> None:
    """Sets the given fields and leaves the others as they are."""
    unknown = set(fields) - set(_FIELDS)
    if unknown:
        raise ValueError(f"unknown state fields: {sorted(unknown)}")
    if not conversation_id or not fields:
        return
    session.execute(
        pg_insert(ConversationStateRecord)
        .values(conversation_id=conversation_id, **fields)
        .on_conflict_do_update(index_elements=["conversation_id"], set_={**fields, "updated_at": func.now()})
    )
    session.commit()


def note_files(session: Session, conversation_id: str, file_ids: list[int] | None) -> None:
    """Adds files attached to a message to the chat's files."""
    if not conversation_id or not file_ids:
        return
    known = load_state(session, conversation_id).file_ids
    merged = list(dict.fromkeys([*known, *file_ids]))
    if merged != known:
        save_state(session, conversation_id, file_ids=merged)


def existing_files(session: Session, file_ids: list[int]) -> list[int]:
    """The ids that are still files, in the order given."""
    if not file_ids:
        return []
    found = set(session.execute(select(FileRecord.id).where(FileRecord.id.in_(file_ids))).scalars())
    return [i for i in file_ids if i in found]
