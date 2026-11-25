"""What the server remembers about a chat (app/conversation/state.py), on a live Postgres inside a
transaction that is rolled back (skipped when no database is reachable)."""

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.config import settings
from app.conversation.state import ChatState, existing_files, load_state, note_files, save_state
from app.history.store import delete_conversation, delete_query, record_query
from app.models import FileRecord, QueryHistoryRecord

CHAT = "zz-state-test"


@pytest.fixture()
def session():
    try:
        engine = create_engine(settings.database_url, connect_args={"connect_timeout": 2})
        connection = engine.connect()
        connection.execute(text("select 1"))
        connection.rollback()
    except Exception:
        pytest.skip("no Postgres reachable")
    transaction = connection.begin()
    db = Session(bind=connection)
    try:
        yield db
    finally:
        db.close()
        transaction.rollback()
        connection.close()


def test_an_unknown_chat_has_an_empty_state(session):
    assert load_state(session, CHAT) == ChatState(CHAT)


def test_saved_fields_come_back_and_the_rest_are_left_alone(session):
    save_state(session, CHAT, summary="about invoices", summary_through_id=7)
    save_state(session, CHAT, pending={"kind": "question"}, scope={"all": True}, last_task={"tool": "x"})
    state = load_state(session, CHAT)
    assert (state.summary, state.summary_through_id) == ("about invoices", 7)
    assert state.pending == {"kind": "question"}
    assert state.scope == {"all": True}
    assert state.last_task == {"tool": "x"}
    save_state(session, CHAT, pending=None)
    assert load_state(session, CHAT).pending is None
    assert load_state(session, CHAT).summary == "about invoices"


def test_a_chat_without_an_id_keeps_no_state(session):
    save_state(session, "", summary="x")
    assert load_state(session, "").summary == ""


def test_files_are_collected_over_the_chat(session):
    note_files(session, CHAT, [1, 2])
    note_files(session, CHAT, [2, 3])
    note_files(session, CHAT, [])
    assert load_state(session, CHAT).file_ids == [1, 2, 3]


def test_only_files_that_still_exist_count(session):
    record = FileRecord(
        path="/zz_state_test/raw/a.pdf", sha256="h", mime_type="application/pdf", size_bytes=1, queue="convert_fast"
    )
    session.add(record)
    session.flush()
    assert existing_files(session, [record.id, 999_999_999]) == [record.id]
    assert existing_files(session, []) == []


def _turn(session, question="q", **kwargs):
    return record_query(session, question=question, result={"answer": "a"}, conversation_id=CHAT, **kwargs)


def test_a_turn_keeps_its_files_and_steps(session):
    steps = [{"id": 1, "text": "Looking", "state": "done"}]
    turn = _turn(session, file_ids=[4], steps=steps)
    record = session.get(QueryHistoryRecord, turn)
    assert record.file_ids == [4] and record.steps == steps
    plain = session.get(QueryHistoryRecord, _turn(session))
    assert plain.file_ids == [] and plain.steps is None


def test_deleting_the_chat_deletes_its_state(session):
    _turn(session)
    save_state(session, CHAT, summary="x")
    delete_conversation(session, CHAT)
    assert load_state(session, CHAT) == ChatState(CHAT)


def test_deleting_a_summarized_message_drops_the_summary(session):
    first, second = _turn(session, "one"), _turn(session, "two")
    save_state(session, CHAT, summary="about one", summary_through_id=first, pending={"request": "two"})
    delete_query(session, second)
    assert load_state(session, CHAT).summary == "about one"
    assert load_state(session, CHAT).pending is None  # it may repeat what the deleted message asked
    delete_query(session, first)
    state = load_state(session, CHAT)
    assert (state.summary, state.summary_through_id) == ("", 0)
