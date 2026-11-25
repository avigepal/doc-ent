from app.search.query import run_chat, run_query, stream_query
from app.search.retrieval import RetrievedChunk


class FakeLLM:
    def __init__(self, response: str = "answer", stream_pieces: list[str] | None = None):
        self.calls: list[tuple[str, str]] = []
        self.response = response
        self.stream_pieces = stream_pieces if stream_pieces is not None else list(response)

    def chat(self, system: str, user: str, temperature: float = 0.2) -> str:
        self.calls.append((system, user))
        return self.response

    def chat_stream(self, system: str, user: str, temperature: float = 0.2):
        self.calls.append((system, user))
        yield from self.stream_pieces


def _chunk(file_path, text, score=0.9):
    return RetrievedChunk(file_path=file_path, heading="H", text=text, score=score)


def test_run_query_combines_grounded_answer_with_no_correlation_for_single_source():
    llm = FakeLLM("the answer")
    chunks = [_chunk("a.pdf", "relevant text")]

    result = run_query("what is x?", chunks, {}, llm)

    assert result.answer == "the answer"
    assert result.grounded is True
    assert result.sources == ["a.pdf"]
    assert result.cross_doc is None
    assert result.statistical is None


def test_run_query_includes_cross_doc_when_multiple_sources_retrieved():
    llm = FakeLLM("combined [1][2]")
    chunks = [_chunk("a.pdf", "text a"), _chunk("b.pdf", "text b")]

    result = run_query("how do these relate?", chunks, {}, llm)

    assert result.cross_doc is not None
    assert result.cross_doc.sources == ["a.pdf", "b.pdf"]


def test_run_query_not_grounded_when_nothing_clears_threshold():
    llm = FakeLLM()
    chunks = [_chunk("a.pdf", "irrelevant", score=0.05)]

    result = run_query("what is x?", chunks, {}, llm, similarity_threshold=0.3)

    assert result.grounded is False
    assert result.sources == []


def test_run_chat_skips_retrieval_and_talks_to_model_directly():
    llm = FakeLLM("hi there")

    result = run_chat("hello", llm)

    assert result.answer == "hi there"
    assert result.grounded is False
    assert result.sources == []
    assert result.cross_doc is None
    assert result.statistical is None
    # no corpus context in the prompt -- just the question itself
    assert llm.calls == [(llm.calls[0][0], "hello")]


def test_stream_query_chat_only_yields_meta_then_tokens_then_extra():
    llm = FakeLLM(stream_pieces=["hi", " there"])

    events = list(stream_query("hello", [], {}, llm, chat_only=True))

    assert events[0] == {"event": "meta", "data": {"sources": [], "grounded": False}}
    assert events[1] == {"event": "token", "data": {"text": "hi"}}
    assert events[2] == {"event": "token", "data": {"text": " there"}}
    assert events[3] == {"event": "extra", "data": {"cross_doc": None, "statistical": None}}


def test_stream_query_streams_the_answer_and_leaves_cross_doc_to_the_compare_button():
    llm = FakeLLM(stream_pieces=["the ", "answer"])
    chunks = [_chunk("a.pdf", "text a"), _chunk("b.pdf", "text b")]

    # a comparison-style question over two files used to trigger a second model call
    events = list(stream_query("how do these relate?", chunks, {}, llm, chat_only=False))

    assert events[0] == {"event": "meta", "data": {"sources": ["a.pdf", "b.pdf"], "grounded": True}}
    tokens = [e["data"]["text"] for e in events if e["event"] == "token"]
    assert tokens == ["the ", "answer"]
    extra = events[-1]
    assert extra["event"] == "extra"
    assert extra["data"]["cross_doc"] is None
    assert len(llm.calls) == 1  # the answer only; no cross-document call


def test_stream_query_with_compare_adds_cross_doc_findings_for_the_same_passages():
    llm = FakeLLM("they agree [1][2]", stream_pieces=["they agree"])
    chunks = [_chunk("a.pdf", "text a"), _chunk("b.pdf", "text b")]

    events = list(stream_query("how do these relate?", chunks, {}, llm, compare=True))

    assert events[-1]["data"]["cross_doc"]["answer"] == "they agree [1][2]"
    assert events[-1]["data"]["cross_doc"]["sources"] == ["a.pdf", "b.pdf"]
    assert len(llm.calls) == 2  # the answer, then the comparison over the same passages


def test_stream_query_with_compare_on_one_file_has_nothing_to_compare():
    llm = FakeLLM("answer", stream_pieces=["answer"])

    events = list(stream_query("how do these relate?", [_chunk("a.pdf", "text a")], {}, llm, compare=True))

    assert events[-1]["data"]["cross_doc"] is None
    assert len(llm.calls) == 1


def test_stream_query_not_grounded_skips_streaming_and_correlation():
    llm = FakeLLM()
    chunks = [_chunk("a.pdf", "irrelevant", score=0.05)]

    events = list(stream_query("what is x?", chunks, {}, llm, chat_only=False, similarity_threshold=0.3))

    assert events[0] == {"event": "meta", "data": {"sources": [], "grounded": False}}
    assert events[1]["event"] == "token"
    assert "couldn't find" in events[1]["data"]["text"]
    assert events[2] == {"event": "extra", "data": {"cross_doc": None, "statistical": None}}
    assert llm.calls == []  # never called chat/chat_stream -- threshold check short-circuits first


def test_run_query_skips_cross_doc_on_an_ordinary_question_even_with_multiple_sources():
    llm = FakeLLM("answer")
    chunks = [_chunk("a.pdf", "text a"), _chunk("b.pdf", "text b")]

    result = run_query("how do I enable wake-on-lan?", chunks, {}, llm)

    assert result.cross_doc is None
    assert len(llm.calls) == 1  # only the grounded answer, no second model call


def test_stream_query_never_ends_with_an_empty_answer():
    from app.search.query import EMPTY_ANSWER_MESSAGE

    llm = FakeLLM(stream_pieces=[])  # the model streams back no text at all
    chunks = [_chunk("a.pdf", "text a")]

    events = list(stream_query("what is x?", chunks, {}, llm))

    tokens = [e["data"]["text"] for e in events if e["event"] == "token"]
    assert tokens == [EMPTY_ANSWER_MESSAGE]


def test_stream_query_chat_only_also_falls_back_when_the_model_is_silent():
    from app.search.query import EMPTY_ANSWER_MESSAGE

    llm = FakeLLM(stream_pieces=[])

    events = list(stream_query("hello", [], {}, llm, chat_only=True))

    assert [e["data"]["text"] for e in events if e["event"] == "token"] == [EMPTY_ANSWER_MESSAGE]


def test_documents_only_chat_never_answers_from_its_own_knowledge(monkeypatch):
    from app.config import settings
    from app.search import query

    class Capture:
        system = None

        def chat_stream(self, system, user, temperature=0.2):
            Capture.system = system
            yield "Hi"

    monkeypatch.setattr(settings, "documents_only", True)
    list(query.stream_query("who won the 2024 election?", [], {}, Capture(), chat_only=True))
    assert Capture.system == query.DOCUMENTS_ONLY_CHAT_PROMPT

    monkeypatch.setattr(settings, "documents_only", False)
    list(query.stream_query("hello", [], {}, Capture(), chat_only=True))
    assert Capture.system == query.CHAT_SYSTEM_PROMPT


def test_attached_files_below_the_threshold_are_still_answered_from():
    from app.search import query
    from app.search.retrieval import RetrievedChunk

    class LLM:
        def chat(self, system, user, temperature=0.2, **kw):
            return "{}"

        def chat_stream(self, system, user, temperature=0.2):
            yield "From your documents."

    chunks = [RetrievedChunk(file_path="a.pdf", heading="", text="x", score=0.1)]
    events = list(query.stream_query("q", chunks, {}, LLM(), similarity_threshold=0.0))
    assert events[0]["data"]["grounded"] is True
    assert "".join(e["data"]["text"] for e in events if e["event"] == "token") == "From your documents."


# ---------- the conversation so far ----------

EARLIER_RULE = "Earlier turns only explain what the question refers to. They are not a source."


def test_the_answer_model_sees_the_conversation_before_the_question():
    llm = FakeLLM("ok")
    list(stream_query("and his phone?", [_chunk("a.pdf", "text")], {}, llm, conversation="Earlier: X"))
    system, user = llm.calls[0]
    assert user.index("Earlier: X") < user.index("Question:")
    assert EARLIER_RULE in system


def test_without_a_conversation_the_prompts_are_unchanged():
    plain, empty = FakeLLM("ok"), FakeLLM("ok")
    list(stream_query("q", [_chunk("a.pdf", "text")], {}, plain))
    list(stream_query("q", [_chunk("a.pdf", "text")], {}, empty, conversation=""))
    assert plain.calls == empty.calls
    assert plain.calls[0][1] == "Question: q\n\nSources:\n[1] (from a.pdf — H)\ntext"
    assert EARLIER_RULE not in plain.calls[0][0]


def test_a_direct_chat_also_sees_the_conversation():
    llm = FakeLLM("ok")
    list(stream_query("and then?", [], {}, llm, chat_only=True, conversation="Earlier: X"))
    assert "Earlier: X" in llm.calls[0][1] and "and then?" in llm.calls[0][1]


def test_an_answer_written_in_sections_sees_the_conversation():
    from app.search.answer_spec import AnswerSpec
    from app.search.sectioned import Section, section_events

    llm = FakeLLM("ok")
    list(section_events("q", "ctx", AnswerSpec(), [Section("A", "a")], llm, conversation="Earlier: X"))
    system, user = llm.calls[0]
    assert "Earlier: X" in user and EARLIER_RULE in system
