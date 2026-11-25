import pytest


@pytest.fixture(autouse=True)
def _chat_model_is_available(monkeypatch):
    """/query/stream checks the model server before answering. No test may reach a real one, so the
    check says a model is ready unless a test stubs app.main._text_model_problem itself."""
    import app.main as main

    monkeypatch.setattr(main, "_text_model_problem", lambda: None)
    # after a reply, /query/stream asks a worker for a summary: no test may reach a real database or broker
    monkeypatch.setattr(main, "_summarize_later", lambda *args: None)
