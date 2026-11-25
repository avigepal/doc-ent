"""Scoring a live run of the file agent (app/evaluation/agent_eval.py)."""

from app.evaluation.agent_eval import fill, load_cases, read_events, score_case

CASE = {"question": "make a excel", "file": ["xlsx"]}


def events(*items):
    return [(n, d) for n, d in items]


def test_the_expected_file_was_made():
    score = score_case(CASE, events(("route", {"action": "task"}), ("file", {"fmt": "xlsx"}), ("done", {})), 2.0)
    assert score == {
        "question": "make a excel", "file_ok": True, "route_ok": True, "question_ok": True, "error": "", "seconds": 2.0, "ok": True,
    }  # fmt: skip


def test_the_wrong_format_or_no_file():
    assert not score_case(CASE, events(("file", {"fmt": "csv"}), ("done", {})), 1)["file_ok"]
    assert not score_case(CASE, events(("done", {})), 1)["ok"]


def test_a_file_nobody_asked_for():
    case = {"question": "who is X?", "file": None, "route": ["search", "chat"]}
    assert score_case(case, events(("route", {"action": "search"}), ("done", {})), 1)["ok"]
    assert not score_case(case, events(("route", {"action": "task"}), ("file", {"fmt": "xlsx"})), 1)["file_ok"]
    assert not score_case(case, events(("route", {"action": "task"}), ("done", {})), 1)["route_ok"]


def test_a_question_where_none_was_expected():
    asked = events(("choices", {"question": "Which?"}), ("done", {}))
    assert not score_case(CASE, asked, 1)["question_ok"]
    assert score_case({**CASE, "file": None, "may_ask": True}, asked, 1)["question_ok"]


def test_an_error():
    score = score_case(CASE, events(("error", {"message": "model down"})), 1)
    assert score["error"] == "model down" and not score["ok"]


def test_events_are_read_from_the_stream():
    raw = b'event: route\ndata: {"action": "task"}\n\nevent: done\ndata: {"history_id": 1}\n\n'
    assert read_events(raw.splitlines(keepends=True)) == [("route", {"action": "task"}), ("done", {"history_id": 1})]


def test_the_cases_are_complete_once_a_person_is_filled_in():
    cases = [fill(c, "Asha Rao") for c in load_cases()]
    assert len(cases) >= 8 and all("{" not in q for c in cases for q in c["turns"])
    assert any("Asha Rao" in c["turns"][0] for c in cases)
