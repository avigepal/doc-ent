"""The conversation a reply is written with (app/conversation/context.py)."""

from types import SimpleNamespace

import pytest

import app.conversation.context as context
from app.conversation.context import TURN_CHARS, Turn, format_context, pick_turns, refresh_summary
from app.conversation.state import ChatState


def _record(id, question="q", answer="a", sources=()):
    return SimpleNamespace(id=id, question=question, answer=answer, sources=list(sources))


def test_the_last_six_turns_oldest_first():
    records = [_record(i, f"q{i}") for i in range(9, 0, -1)]  # newest first, as stored
    assert [r.id for r in pick_turns(records, None)] == [4, 5, 6, 7, 8, 9]


def test_a_regenerated_reply_sees_only_what_came_before_it():
    records = [_record(i, f"q{i}") for i in range(5, 0, -1)]
    assert [r.id for r in pick_turns(records, 3)] == [1, 2]


def test_a_regenerated_turn_counts_once_with_its_newest_answer():
    records = [_record(4, "next"), _record(3, "same", "new"), _record(2, "same", "old"), _record(1, "first")]
    assert [(r.id, r.answer) for r in pick_turns(records, None)] == [(1, "a"), (3, "new"), (4, "a")]


def test_format_is_empty_when_there_is_nothing():
    assert format_context([], "") == ""


def test_format_cuts_long_answers_and_names_files_and_sources():
    turns = [Turn(1, "make it", "x" * (TURN_CHARS + 500), ["John.xlsx"], ["/data/raw/hr/cv.pdf"])]
    text = format_context(turns, "Discussed invoices.")
    assert "Discussed invoices." in text
    assert "x" * TURN_CHARS in text and "x" * (TURN_CHARS + 1) not in text
    assert "John.xlsx" in text and "cv.pdf" in text and "/data/raw" not in text


@pytest.fixture
def chat(monkeypatch):
    holder = SimpleNamespace(state=ChatState("c"), records=[], saved=[])
    monkeypatch.setattr(context, "load_state", lambda session, cid: holder.state)
    monkeypatch.setattr(context, "save_state", lambda session, cid, **f: holder.saved.append(f))
    monkeypatch.setattr(context, "list_queries", lambda session, limit, conversation_id: holder.records[:limit])
    monkeypatch.setattr(context, "exports_by_query", lambda session, ids: {})
    return holder


def test_the_summary_is_used_unless_it_reaches_past_a_regenerated_reply(chat):
    chat.records = [_record(i, f"q{i}") for i in range(9, 0, -1)]
    chat.state = ChatState("c", summary="OLD FACTS", summary_through_id=5)
    assert "OLD FACTS" in context.conversation_context(None, "c", None)
    assert "OLD FACTS" in context.conversation_context(None, "c", 8)
    assert "OLD FACTS" not in context.conversation_context(None, "c", 5)
    assert "OLD FACTS" not in context.conversation_context(None, "c", 3)


def test_a_chat_without_an_id_has_no_context(chat):
    assert context.conversation_context(None, "", None) == ""


class LLM:
    def __init__(self, reply="new summary", error=None):
        self.calls, self.reply, self.error = [], reply, error

    def chat(self, system, user, temperature=0.2, **kwargs):
        self.calls.append(user)
        if self.error:
            raise self.error
        return self.reply


def test_nothing_is_summarized_while_the_chat_is_short(chat):
    chat.records = [_record(i, f"q{i}") for i in range(6, 0, -1)]
    llm = LLM()
    refresh_summary(None, "c", llm)
    assert llm.calls == [] and chat.saved == []


def test_turns_that_fall_out_of_the_window_are_summarized_once(chat):
    chat.records = [_record(i, f"question-{i}") for i in range(9, 0, -1)]
    chat.state = ChatState("c", summary="before", summary_through_id=1)
    llm = LLM()
    refresh_summary(None, "c", llm)
    assert len(llm.calls) == 1
    assert "before" in llm.calls[0] and "question-2" in llm.calls[0] and "question-3" in llm.calls[0]
    assert "question-1" not in llm.calls[0] and "question-4" not in llm.calls[0]
    assert chat.saved == [{"summary": "new summary", "summary_through_id": 3}]
    chat.state = ChatState("c", summary="new summary", summary_through_id=3)
    refresh_summary(None, "c", llm)
    assert len(llm.calls) == 1


@pytest.mark.parametrize("llm", [LLM(error=RuntimeError("down")), LLM(reply="  ")])
def test_a_failed_summary_changes_nothing(chat, llm):
    chat.records = [_record(i, f"q{i}") for i in range(9, 0, -1)]
    refresh_summary(None, "c", llm)
    assert chat.saved == []
