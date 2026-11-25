"""Smart routing (SMART_ROUTING): the model picks answer / keyword / compare / chat, and only SUGGESTS a
full report, a spreadsheet or an edit, which the user starts with a button."""

import json
from unittest.mock import MagicMock

import pytest

from app.routing.router import Suggestion, decide_route
from app.routing.suggestions import suggestion_events
from tests.test_router import FakeRouterLLM


def _route(message, reply, *, files=False, history=(), documents_only=True):
    llm = FakeRouterLLM(json.dumps(reply) if isinstance(reply, dict) else reply)
    decision = decide_route(
        message,
        has_attachments=files,
        history=list(history),
        llm=llm,
        attachment_names=["a.pdf"] if files else [],
        documents_only=documents_only,
        model_routing=True,
    )
    return decision, llm


def test_a_plain_first_question_skips_the_model():
    decision, llm = _route("who is the director of Mahiti Trust?", {"action": "chat", "query": "x"})
    assert decision.action == "search" and llm.calls == []


def test_a_short_phrase_goes_to_the_model_and_becomes_a_question():
    decision, llm = _route("Seller name", {"action": "answer", "query": "What is the seller name?"})
    assert (decision.action, decision.query) == ("search", "What is the seller name?")
    assert len(llm.calls) == 1


def test_a_first_question_that_mentions_a_spreadsheet_is_the_models_call():
    reply = {"action": "spreadsheet", "query": "x", "columns": ["Organisation", " FCRA status ", "organisation"], "rows": "document"}
    decision, llm = _route("can you make an excel of each NGO with its FCRA status?", reply)
    assert decision.action == "suggest"
    assert decision.suggestion == Suggestion("spreadsheet", ("Organisation", "FCRA status"), "document")


def test_a_report_request_is_suggested_without_a_model_call():
    decision, llm = _route("make a full report on Gagan Sethi", {"action": "answer", "query": "x"})
    assert decision.action == "suggest" and decision.suggestion.mode == "report" and llm.calls == []


def test_the_model_can_choose_a_keyword_lookup_with_just_the_term():
    decision, _ = _route("ZX-90417 in the contracts", {"action": "keyword", "query": "ZX-90417"})
    assert (decision.action, decision.query) == ("keyword", "ZX-90417")


def test_the_model_can_choose_a_comparison():
    decision, _ = _route(
        "and between the two?", {"action": "compare", "query": "How do report A and B differ?"}, history=[("a", "b")]
    )
    assert (decision.action, decision.query) == ("compare", "How do report A and B differ?")


def test_an_edit_is_suggested_only_for_an_attached_file_and_a_change_request():
    decision, _ = _route("translate it to Hindi", {"action": "edit", "query": "x"}, files=True)
    assert decision.action == "suggest" and decision.suggestion.mode == "edit"
    # no file attached, or the message doesn't ask for a change: a model that says "edit" is guessing
    assert _route("translate it to Hindi", {"action": "edit", "query": "x"}, history=[("a", "b")])[0].action == "search"
    assert _route("ok", {"action": "edit", "query": "x"}, files=True)[0].action == "search"


def test_a_routing_failure_falls_back_to_search():
    decision, _ = _route("Seller name", "not json at all")
    assert (decision.action, decision.source) == ("search", "fallback")


def test_without_smart_routing_the_model_cannot_pick_the_new_actions():
    llm = FakeRouterLLM(json.dumps({"action": "spreadsheet", "query": "every invoice"}))
    decision = decide_route("and the invoices", has_attachments=False, history=[("a", "b")], llm=llm)
    assert decision.action == "search"


def test_the_suggestion_reply_explains_and_offers_one_button():
    events = list(suggestion_events("excel of NGOs", Suggestion("spreadsheet", ("Name", "FCRA"), "document")))
    assert [e["event"] for e in events] == ["meta", "token", "suggestion", "extra"]
    assert "Name, FCRA" in events[1]["data"]["text"] and "one row per document" in events[1]["data"]["text"]
    assert events[2]["data"] == {
        "mode": "spreadsheet",
        "label": "Build the spreadsheet",
        "question": "excel of NGOs",
        "columns": ["Name", "FCRA"],
        "rows": "document",
    }


# ---------- through /query/stream ----------

from tests.test_report_endpoint import _post, client  # noqa: E402,F401  (fixture)


@pytest.fixture
def smart(client, monkeypatch):
    from app import main
    from app.config import settings

    monkeypatch.setattr(settings, "smart_routing", True)
    monkeypatch.setattr(settings, "file_agent", False)
    monkeypatch.setattr(main, "_catalog_answer", MagicMock(return_value=None))
    return client


def _with_router_reply(monkeypatch, reply):
    import app.routing.router as router

    monkeypatch.setattr(router, "_ask_model", lambda *a, **k: reply)


def test_a_spreadsheet_request_is_offered_not_built(smart, monkeypatch):
    import app.search.spreadsheet as spreadsheet

    monkeypatch.setattr(spreadsheet, "spreadsheet_stream", MagicMock(side_effect=AssertionError("built without asking")))
    _with_router_reply(monkeypatch, {"action": "spreadsheet", "query": "x", "columns": ["Name"]})
    events = _post(smart, question="put every NGO in an excel sheet", folders=["ngos"])
    names = [n for n, _ in events]
    assert ("route", "suggest") in [(n, d.get("action")) for n, d in events]
    offer = next(d for n, d in events if n == "suggestion")
    assert offer["mode"] == "spreadsheet" and offer["columns"] == ["Name"]
    assert names[-1] == "done"
    assert smart.llm.calls == []  # nothing was read or written by the model


def test_a_short_phrase_is_answered_not_looked_up(smart, monkeypatch):
    import app.search.keyword as keyword
    import app.tasks.correlate as correlate
    import app.search.pgvector_retrieval as retrieval
    from app.search.retrieval import RetrievedChunk

    monkeypatch.setattr(keyword, "keyword_events", MagicMock(side_effect=AssertionError("looked up")))
    _with_router_reply(monkeypatch, {"action": "answer", "query": "What is the seller name?"})
    monkeypatch.setattr(correlate._embedder, "embed", lambda texts: [[0.0] * 3])
    seen = {}

    def fake_retrieve(session, emb, **kw):
        seen["query"] = kw["query_text"]
        return [RetrievedChunk(file_path="deed.pdf", heading="", text="Seller: Asha Rao", score=0.9)]

    monkeypatch.setattr(retrieval, "retrieve_top_k", fake_retrieve)
    events = _post(smart, question="Seller name", folders=["deeds"])
    assert seen["query"] == "What is the seller name?"
    assert any(n == "token" for n, _ in events) and events[-1][0] == "done"


def test_a_quoted_term_is_always_a_lookup(smart, monkeypatch):
    import app.routing.router as router
    import app.search.keyword as keyword

    monkeypatch.setattr(router, "_ask_model", MagicMock(side_effect=AssertionError("model asked")))
    monkeypatch.setattr(keyword, "keyword_events", lambda *a, **k: iter([{"event": "meta", "data": {"sources": [], "grounded": False}}]))
    events = _post(smart, question='"ZX-90417"', folders=["x"])
    assert ("route", "keyword") in [(n, d.get("action")) for n, d in events]
