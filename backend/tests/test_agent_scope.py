"""Which documents a request may use, and resolving the refs a tool is given. Live Postgres, rolled back."""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

import app.agent.scope as scope_module
from app.agent.scope import (
    AgentScope,
    BadRef,
    resolve_docs,
    resolve_made,
    resolve_scope,
    scope_conditions,
    scope_from_answer,
    scope_question,
)
from app.config import settings
from app.conversation.state import ChatState
from app.history.store import record_export, record_query
from app.models import FileRecord

RAW = "/zz_scope_test/raw"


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


@pytest.fixture()
def files(session):
    ids = {}
    for path in [
        f"{RAW}/hr/cv.pdf",
        f"{RAW}/legal_docs/lease.pdf",
        f"{RAW}/legalXdocs/other.pdf",
        f"{RAW}/uploads/chat.pdf",
        f"{RAW}\\uploads\\win.pdf",
        f"{RAW}\\hr\\win_cv.pdf",
        f"{RAW}/uploads_2024/kept.pdf",
        f"{RAW}/loose.pdf",
    ]:
        record = FileRecord(path=path, sha256=path, mime_type="application/pdf", size_bytes=1, queue="convert_fast", status="converted")
        session.add(record)
        session.flush()
        ids[path.removeprefix(RAW)[1:].replace("\\", "/")] = record.id
    return ids


def payload(**kwargs):
    base = dict(folders=[], file_ids=None, author=None, title=None, chat_only=False, conversation_id="c")
    return SimpleNamespace(**{**base, **kwargs})


def names(session, scope):
    paths = session.execute(select(FileRecord.path).where(FileRecord.path.startswith(RAW, autoescape=True), *scope_conditions(scope)))
    return sorted(p.removeprefix(RAW)[1:].replace("\\", "/") for p in paths.scalars())


def test_attached_files_win_over_folders(session, files):
    scope = resolve_scope(session, payload(folders=["hr"], file_ids=[files["uploads/chat.pdf"]]), ChatState("c"), RAW)
    assert names(session, scope) == ["uploads/chat.pdf"]


def test_everything_leaves_out_other_chats_uploads(session, files):
    scope = resolve_scope(session, payload(), ChatState("c"), RAW)
    found = names(session, scope)
    assert "uploads/chat.pdf" not in found and "uploads/win.pdf" not in found
    assert "uploads_2024/kept.pdf" in found and "loose.pdf" in found and "hr/win_cv.pdf" in found


def test_a_folder_name_with_a_wildcard_matches_only_itself(session, files):
    scope = resolve_scope(session, payload(folders=["legal_docs"]), ChatState("c"), RAW)
    assert names(session, scope) == ["legal_docs/lease.pdf"]
    assert names(session, resolve_scope(session, payload(folders=["hr"]), ChatState("c"), RAW)) == ["hr/cv.pdf", "hr/win_cv.pdf"]


def test_nothing_selected_uses_the_chats_files_then_the_chosen_scope(session, files):
    nothing = payload(chat_only=True)
    cv = files["hr/cv.pdf"]
    assert resolve_scope(session, nothing, ChatState("c"), RAW) is None
    assert names(session, resolve_scope(session, nothing, ChatState("c", file_ids=[cv, 999_999_999]), RAW)) == ["hr/cv.pdf"]
    assert resolve_scope(session, nothing, ChatState("c", file_ids=[999_999_999]), RAW) is None
    assert names(session, resolve_scope(session, nothing, ChatState("c", scope={"folders": ["hr"]}), RAW)) == ["hr/cv.pdf", "hr/win_cv.pdf"]
    assert "loose.pdf" in names(session, resolve_scope(session, nothing, ChatState("c", scope={"all": True}), RAW))


def test_refs_are_checked_against_the_scope(session, files):
    scope = resolve_scope(session, payload(folders=["hr"]), ChatState("c"), RAW)
    cv = files["hr/cv.pdf"]
    assert [r.id for r in resolve_docs(session, scope, [f"f{cv}"])] == [cv]
    for bad in [f"f{files['loose.pdf']}", "/etc/passwd", "f12; drop", "f999999999", "f" + "9" * 30, "", "g1", None, 12]:
        with pytest.raises(BadRef):
            resolve_docs(session, scope, [bad])


def test_refs_keep_their_order_and_repeat_once(session, files):
    scope = resolve_scope(session, payload(), ChatState("c"), RAW)
    a, b = files["loose.pdf"], files["hr/cv.pdf"]
    assert [r.id for r in resolve_docs(session, scope, [f"f{a}", f"f{b}", f"f{a}"])] == [a, b]


def test_only_this_chats_files_can_be_used_again(session, tmp_path):
    path = tmp_path / "a.xlsx"
    path.write_bytes(b"x")

    def export(chat):
        turn = record_query(session, question="q", result={}, conversation_id=chat) if chat else None
        return record_export(session, query_history_id=turn, filename="a", fmt="xlsx", stored_path=path)

    scope = AgentScope(RAW, (), (), None, None, "c")
    mine, other, this_run = export("c"), export("d"), export(None)
    assert resolve_made(session, scope, f"g{mine}").id == mine
    assert resolve_made(session, scope, f"g{this_run}", made_ids=(this_run,)).id == this_run
    for bad in [f"g{other}", f"g{this_run}", "g999999999", "f1", "g1/../x"]:
        with pytest.raises(BadRef):
            resolve_made(session, scope, bad)


def test_a_regenerated_reply_does_not_see_later_files(session, tmp_path):
    path = tmp_path / "a.xlsx"
    path.write_bytes(b"x")
    turn = record_query(session, question="q", result={}, conversation_id="c")
    export = record_export(session, query_history_id=turn, filename="a", fmt="xlsx", stored_path=path)
    from app.agent.tools import made_rows

    for before, visible in [(None, True), (turn + 1, True), (turn, False)]:
        scope = AgentScope(RAW, (), (), None, None, "c", before_id=before)
        assert bool(made_rows(session, scope)) is visible
        if visible:
            assert resolve_made(session, scope, f"g{export}").id == export
        else:
            with pytest.raises(BadRef):
                resolve_made(session, scope, f"g{export}")


def test_a_chat_without_an_id_owns_no_files(session, tmp_path):
    path = tmp_path / "a.xlsx"
    path.write_bytes(b"x")
    turn = record_query(session, question="q", result={}, conversation_id="")
    export = record_export(session, query_history_id=turn, filename="a", fmt="xlsx", stored_path=path)
    with pytest.raises(BadRef):
        resolve_made(session, AgentScope(RAW, (), (), None, None, ""), f"g{export}")


def test_the_question_offers_everything_and_a_few_folders(monkeypatch):
    monkeypatch.setattr(scope_module, "library_folders", lambda: [f"f{i}" for i in range(9)])
    question, choices = scope_question()
    assert question == "Which documents should I use?"
    assert choices == ["All documents", "f0", "f1", "f2", "f3", "f4"]


def test_the_answer_becomes_a_scope(monkeypatch):
    monkeypatch.setattr(scope_module, "library_folders", lambda: ["HR", "Legal docs"])
    assert scope_from_answer("All documents") == {"all": True}
    assert scope_from_answer(" all ") == {"all": True}
    assert scope_from_answer("legal docs") == {"folders": ["Legal docs"]}
    assert scope_from_answer("the hr folder") == {"folders": ["HR"]}
    assert scope_from_answer("make me a poem") is None
