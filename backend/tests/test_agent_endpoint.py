"""Which messages reach the file agent through /query/stream. The agent itself is stubbed."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app.agent.runner as runner
import app.conversation.state as state_module
import app.history.store as store
import app.routing.router as router
import app.search.pgvector_retrieval as retrieval
import app.tasks.correlate as correlate
from app import main
from app.agent.intent import is_question
from app.config import settings
from app.conversation.state import ChatState
from app.search.ask import NOT_FOUND_MESSAGE
from app.search.retrieval import RetrievedChunk
from tests.test_agent_intent import NOT_WORK, WORK
from tests.test_report_endpoint import _docs, _post, client  # noqa: F401  (fixture)


@pytest.fixture
def chat(client, monkeypatch):  # noqa: F811
    holder = SimpleNamespace(post=lambda **kw: _post(client, **kw), state=ChatState("c"), agent=[], searched=[], saved=[], client=client, chunks=[])

    def agent_stream(session, payload, *, question, pending=None, **hooks):
        holder.agent.append((question, pending, payload))
        yield {"event": "step", "data": {"id": 1, "text": "Looking", "state": "running"}}
        yield {"event": "step", "data": {"id": 1, "text": "Looking", "state": "done"}}
        yield {"event": "meta", "data": {"sources": [], "grounded": False}}
        yield {"event": "file", "data": {"id": 34, "name": "a.xlsx"}}
        yield {"event": "token", "data": {"text": "made it"}}
        yield {"event": "extra", "data": {"cross_doc": None, "statistical": None}}

    def retrieve(session, embedding, **kw):
        holder.searched.append(kw["query_text"])
        return holder.chunks

    monkeypatch.setattr(runner, "agent_stream", agent_stream)
    monkeypatch.setattr(main, "_catalog_answer", MagicMock(return_value=None))
    monkeypatch.setattr(state_module, "load_state", lambda session, cid: holder.state)
    monkeypatch.setattr(state_module, "save_state", lambda session, cid, **f: holder.saved.append(f))
    monkeypatch.setattr(state_module, "note_files", lambda session, cid, ids: holder.saved.append({"files": ids}))
    monkeypatch.setattr(retrieval, "retrieve_top_k", retrieve)
    monkeypatch.setattr(correlate._embedder, "embed", lambda texts: [[0.0] * 3])
    monkeypatch.setattr(router, "_ask_model", MagicMock(side_effect=RuntimeError("no router")))
    monkeypatch.setattr(store, "report_context", lambda *a, **k: None)
    monkeypatch.setattr(settings, "file_agent", True)
    monkeypatch.setattr(settings, "smart_routing", True)
    return holder


def actions(events):
    return [d["action"] for n, d in events if n == "route"]


def text(events):
    return "".join(d["text"] for n, d in events if n == "token")


@pytest.mark.parametrize("message", WORK)
def test_work_never_becomes_a_search_of_its_own_wording(chat, message):
    events = chat.post(question=message, folders=["x"], conversation_id="c")
    assert chat.searched == []
    assert [q for q, _, _ in chat.agent] == [message] and actions(events) == ["task"]


@pytest.mark.parametrize("message", [m for m in NOT_WORK if is_question(m)])
def test_questions_are_searched(chat, message):
    chat.chunks = [RetrievedChunk("a.pdf", "", "text", 0.9)]
    chat.post(question=message, folders=["x"])
    assert chat.agent == [] and chat.searched == [message]


def test_a_plain_first_question_makes_no_extra_model_call(chat, monkeypatch):
    asked = MagicMock(side_effect=AssertionError("router asked"))
    monkeypatch.setattr(router, "_ask_model", asked)
    chat.chunks = [RetrievedChunk("a.pdf", "", "text", 0.9)]
    events = chat.post(question="who is the director?", folders=["x"])
    assert text(events) == "The full report."  # the fake model's streamed answer
    assert [kind for kind, _ in chat.client.llm.calls] == ["stream"]


def test_a_question_with_nothing_found_says_so(chat):
    events = chat.post(question="who is the director?", folders=["x"])
    assert text(events) == NOT_FOUND_MESSAGE and chat.agent == []


def test_a_phrase_with_nothing_found_goes_to_the_agent_once(chat, monkeypatch):
    monkeypatch.setattr(router, "_ask_model", lambda *a, **k: {"action": "answer", "query": "What is the seller name?"})
    events = chat.post(question="Seller name", folders=["x"])
    assert chat.searched == ["What is the seller name?"] and [q for q, _, _ in chat.agent] == ["Seller name"]
    assert actions(events) == ["search", "task"]


@pytest.mark.parametrize("reply", [{"action": "spreadsheet", "query": "x"}, {"action": "report", "query": "x"}])
def test_what_used_to_be_a_suggestion_goes_to_the_agent(chat, monkeypatch, reply):
    monkeypatch.setattr(router, "_ask_model", lambda *a, **k: reply)
    events = chat.post(question="vendor names and their phone numbers", folders=["x"])
    assert len(chat.agent) == 1 and not any(n == "suggestion" for n, _ in events)


def test_a_full_report_still_runs_the_report(chat, monkeypatch):
    from app.search import report

    monkeypatch.setattr(report, "load_report_documents", lambda *a, **k: _docs("cv.pdf"))
    events = chat.post(question="make a full report on Asha", folders=["x"])
    assert actions(events) == ["report"] and chat.agent == []
    chat.post(question="make a full report on Asha in excel", folders=["x"])
    assert len(chat.agent) == 1


def test_work_comes_before_the_file_list_shortcut(chat, monkeypatch):
    monkeypatch.setattr(main, "_catalog_answer", MagicMock(side_effect=AssertionError("catalog")))
    chat.post(question="give me an excel of all files", folders=["x"])
    assert len(chat.agent) == 1


def test_toggles_and_quoted_terms_never_reach_the_agent(chat, monkeypatch):
    import app.search.keyword as keyword
    import app.search.spreadsheet as spreadsheet

    done = [{"event": "meta", "data": {"sources": [], "grounded": False}}]
    monkeypatch.setattr(keyword, "keyword_events", lambda *a, **k: iter(done))
    monkeypatch.setattr(spreadsheet, "spreadsheet_stream", lambda *a, **k: iter(done))
    assert actions(chat.post(question='"make excel"', folders=["x"])) == ["keyword"]
    assert actions(chat.post(question="make a excel of x", mode="spreadsheet", folders=["x"])) == ["spreadsheet"]
    assert chat.agent == []


def test_a_change_to_the_report_stays_a_refinement_unless_a_table_file_is_named(chat, monkeypatch):
    monkeypatch.setattr(store, "report_context", lambda *a, **k: ("report on Asha", "old"))
    monkeypatch.setattr(main, "_report_refine_stream", lambda *a: iter([{"event": "token", "data": {"text": "refined"}}]))
    assert actions(chat.post(question="make it shorter", conversation_id="c", folders=["x"])) == ["report_refine"]
    assert chat.agent == []
    chat.post(question="make it an excel", conversation_id="c", folders=["x"])
    assert len(chat.agent) == 1


def test_with_nothing_selected_only_a_request_about_files_reaches_the_agent(chat):
    assert actions(chat.post(question="write me a poem", chat_only=True)) == ["chat"]
    assert actions(chat.post(question="make me laugh", chat_only=True)) == ["chat"]
    assert chat.agent == []
    chat.post(question="make a excel of John Smith", chat_only=True)
    chat.post(question="translate these files", chat_only=True)
    assert len(chat.agent) == 2
    chat.state = ChatState("c", scope={"all": True})
    chat.post(question="add the phone number", chat_only=True, conversation_id="c")
    assert len(chat.agent) == 3


PENDING = {"kind": "question", "request": "make a excel of John", "question": "Which John?", "choices": ["Pune", "Delhi"]}


def test_an_answer_to_the_agents_question_resumes_the_task(chat):
    chat.state = ChatState("c", pending=PENDING)
    events = chat.post(question="Pune", conversation_id="c", folders=["x"])
    assert chat.agent[0][1] == PENDING and actions(events) == ["task"]
    chat.post(question="the second one", conversation_id="c", chat_only=True)
    assert len(chat.agent) == 2


def test_something_else_drops_the_question(chat):
    chat.state = ChatState("c", pending=PENDING)
    chat.chunks = [RetrievedChunk("a.pdf", "", "text", 0.9)]
    chat.post(question="who is the director?", conversation_id="c", folders=["x"])
    assert chat.agent == [] and {"pending": None} in chat.saved
    chat.post(question="make a csv of vendors", conversation_id="c", folders=["x"])
    assert chat.agent[0][1] is None


def test_regenerating_ignores_a_waiting_question(chat):
    chat.state = ChatState("c", pending=PENDING)
    chat.chunks = [RetrievedChunk("a.pdf", "", "text", 0.9)]
    chat.post(question="Pune", conversation_id="c", folders=["x"], before_history_id=4)
    assert all(pending is None for _, pending, _ in chat.agent)
    assert {"pending": None} not in chat.saved


def test_confirming_goes_straight_to_the_agent(chat):
    chat.post(question="who is X?", confirm_task=True, folders=["x"])
    assert len(chat.agent) == 1 and chat.agent[0][2].confirm_task


def test_the_turn_keeps_its_files_and_steps(chat):
    chat.post(question="make a excel", file_ids=[7], conversation_id="c")
    kwargs = chat.client.record_query.call_args.kwargs
    assert kwargs["steps"] == [{"id": 1, "text": "Looking", "state": "done"}]
    assert kwargs["file_ids"] == [7] and kwargs["route"] == "task"
    assert {"files": [7]} in chat.saved
    assert store.link_exports.call_args.args[1:] == ([34], 42)


def test_the_model_server_being_down_is_reported(chat, monkeypatch):
    def agent_stream(session, payload, *, question, require_model, **kw):
        require_model()
        yield {}

    monkeypatch.setattr(runner, "agent_stream", agent_stream)
    monkeypatch.setattr(main, "_text_model_problem", lambda: "The AI model server can't be reached")
    events = chat.post(question="make a excel", folders=["x"])
    assert events[-1] == ("error", {"message": "The AI model server can't be reached", "code": "model_unavailable"})


def test_switched_off_everything_is_as_before(chat, monkeypatch):
    monkeypatch.setattr(settings, "file_agent", False)
    monkeypatch.setattr(router, "_ask_model", lambda *a, **k: {"action": "spreadsheet", "query": "x", "columns": ["Name"]})
    events = chat.post(question="make a excel of vendors", folders=["x"])
    assert actions(events) == ["suggest"] and chat.agent == []


def test_a_question_the_agent_works_out_is_searched_in_its_scope(chat, monkeypatch):
    from app.agent.scope import AgentScope

    seen = {}

    def agent_stream(session, payload, *, question, search_answer, **hooks):
        yield from search_answer("What did John earn?", AgentScope("/raw", ("HR",), (), None, None, "c"))

    def retrieve(session, embedding, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(runner, "agent_stream", agent_stream)
    monkeypatch.setattr(retrieval, "retrieve_top_k", retrieve)
    events = chat.post(question="make a excel of John", chat_only=True)
    assert seen["query_text"] == "What did John earn?" and seen["folders"] == ["HR"] and seen["file_ids"] is None
    assert text(events) == NOT_FOUND_MESSAGE


def test_a_question_in_a_chat_that_chose_its_documents_is_searched_in_them(chat):
    chat.chunks = [RetrievedChunk("a.pdf", "", "text", 0.9)]
    chat.post(question="who is John Smith?", chat_only=True, conversation_id="c")
    assert chat.searched == []  # nothing was chosen: a direct chat, as before
    chat.state = ChatState("c", scope={"folders": ["HR"]})
    events = chat.post(question="who is John Smith?", chat_only=True, conversation_id="c")
    assert chat.searched == ["who is John Smith?"] and actions(events) == ["search"]
    assert chat.client.record_query.call_args.kwargs["folders"] == ["HR"]
    assert chat.client.record_query.call_args.kwargs["chat_only"] is False


def test_the_summary_is_queued_only_after_the_reply_has_been_sent(chat, monkeypatch):
    order = []
    monkeypatch.setattr(main, "_summarize_later", lambda conversation_id: order.append(("summary", conversation_id)))
    monkeypatch.setattr(main.StreamingResponse, "stream_response", _noting(main.StreamingResponse.stream_response, order))
    chat.post(question="make a excel", folders=["x"], conversation_id="c")
    assert order == [("sent", None), ("summary", "c")]


def _noting(original, order):
    async def stream_response(self, send):
        await original(self, send)
        order.append(("sent", None))

    return stream_response


# ---------- found in review ----------


def test_regenerating_an_answered_turn_resumes_the_same_request(chat, monkeypatch):
    record = SimpleNamespace(id=4, conversation_id="c", question="Pune", task=PENDING)
    monkeypatch.setattr(store, "get_query", lambda session, i: record if i == 4 else None)
    chat.post(question="Pune", conversation_id="c", folders=["x"], before_history_id=4)
    assert chat.agent[0][1] == PENDING and chat.searched == []
    chat.post(question="Pune", conversation_id="other", folders=["x"], before_history_id=4)  # not that chat's turn
    assert len(chat.agent) == 1


def test_the_resumed_request_is_kept_with_the_turn(chat, monkeypatch):
    def agent_stream(session, payload, *, question, **hooks):
        yield {"event": "task", "data": PENDING}
        yield {"event": "token", "data": {"text": "x"}}

    monkeypatch.setattr(runner, "agent_stream", agent_stream)
    events = chat.post(question="make a excel", folders=["x"], conversation_id="c")
    assert chat.client.record_query.call_args.kwargs["task"] == PENDING
    assert not any(n == "task" for n, _ in events)  # bookkeeping, not for the browser


def test_text_pasted_into_a_direct_chat_is_worked_on_there(chat):
    message = "rewrite this text in a formal tone: hi bob, the thing is late and we are sorry about it all"
    assert actions(chat.post(question=message, chat_only=True)) == ["chat"]
    assert actions(chat.post(question="fix this letter:\nDear Sir, i has a question", chat_only=True)) == ["chat"]
    assert chat.agent == []


def test_a_long_quoted_text_never_reaches_the_agent(chat):
    quoted = '"make the supplier responsible for every delay that is caused by its own staff or agents abroad"'
    chat.chunks = [RetrievedChunk("a.pdf", "", "text", 0.9)]
    chat.post(question=quoted, folders=["x"])
    assert chat.agent == [] and chat.searched == [quoted]


def test_the_router_does_not_see_later_turns_on_a_regenerate(monkeypatch):
    import app.conversation.context as context

    seen = []
    monkeypatch.setattr(context, "recent_turns", lambda session, cid, before: seen.append((cid, before)) or [])
    main._recent_turns(None, "c", before_id=7)
    assert seen == [("c", 7)]
