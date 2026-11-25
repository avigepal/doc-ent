"""The one-call planner used when the tool loop cannot do it."""

import json
from types import SimpleNamespace

import httpx
import pytest

import app.agent.fallback as fallback
from app.agent.fallback import CANT_WORK_OUT_MESSAGE, run_fallback
from app.agent.scope import AgentScope
from app.agent.tools import AgentRun, ToolResult
from app.search.report import ReportDocument, ReportLimits
from app.search.retrieval import RetrievedChunk


class LLM:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def chat(self, system, user, temperature=0.2, **kwargs):
        self.prompts.append(user)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply)


@pytest.fixture
def run(tmp_path, monkeypatch):
    rows = [SimpleNamespace(id=i, path=f"/raw/d{i}.pdf", mime_type="application/pdf", status="converted") for i in range(1, 6)]
    monkeypatch.setattr(fallback, "list_rows", lambda session, scope, contains, limit: (rows, 5))
    monkeypatch.setattr(
        fallback, "load_documents",
        lambda session, scope, ids: [ReportDocument(f"/raw/d{i}.pdf", [("", f"text{i} " + "x" * 4000)], i) for i in ids],
    )  # fmt: skip
    monkeypatch.setattr(fallback, "ids_by_path", lambda session, scope, paths: {f"/raw/d{i}.pdf": i for i in range(1, 6)})
    return AgentRun(
        session=None, scope=AgentScope("/raw", (), (), None, None, "c"), llm=None,
        search=lambda q, k, ids: [RetrievedChunk(f"/raw/d{i}.pdf", "", "t", 1.0) for i in (4, 4, 2, 3, 1)],
        limits=ReportLimits(5000, 50, 10**6, 1, 1), request="make a excel of John Smith", has_edit_files=True,
        confirmed=False, out_root=tmp_path, publish=lambda b: {},
    )  # fmt: skip


@pytest.fixture
def called(monkeypatch):
    calls = []

    def fake(run, name, args):
        calls.append((name, args))
        if False:
            yield
        if name == "run_workflow":
            return ToolResult("", "handover", args)
        run.files.append({"id": 1})
        run.notes.append("made it")
        return ToolResult("Made g1")

    monkeypatch.setattr(fallback, "run_tool", fake)
    return calls


def drive(run, reply, context=""):
    run.llm = LLM(reply)
    events = []
    generator = run_fallback(run, context)
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return stop.value, events


SHEET = {
    "workflow": "spreadsheet", "files": [], "format": "xlsx", "columns": [{"name": "Role", "kind": "text", "hint": "job"}],
    "one_row_per": "item", "subject": "John Smith", "question": "John Smith's jobs",
}  # fmt: skip


def test_the_planner_sees_names_a_small_sample_and_the_conversation(run, called):
    drive(run, SHEET, context="Earlier: payroll")
    prompt = run.llm.prompts[0]
    assert all(f"f{i} d{i}.pdf" in prompt for i in range(1, 6))
    assert prompt.count("<document_text") == 3 and "text4" in prompt and "text2" in prompt and "text3" in prompt
    assert "x" * 1500 not in prompt.replace("text", "")  # at most 1,500 characters of each, the word included
    assert "Earlier: payroll" in prompt and "make a excel of John Smith" in prompt


def test_a_spreadsheet_plan_builds_it_with_the_subject(run, called):
    outcome, events = drive(run, SHEET)
    [(name, args)] = called
    assert name == "build_spreadsheet"
    assert args["subject"] == "John Smith" and args["format"] == "xlsx" and args["one_row_per"] == "item"
    assert args["columns"] == [{"name": "Role", "kind": "text", "hint": "job"}] and "refs" not in args
    assert (outcome.kind, outcome.text) == ("done", "made it")
    assert [s["state"] for s in outcome.steps] == ["done", "done"]


def test_a_tables_plan_exports_them(run, called):
    run.request = "export the tables"
    drive(run, {"workflow": "tables", "files": ["f2"], "format": "csv"})
    assert called == [("export_tables", {"ref": "f2", "format": "csv"})]


def test_the_format_in_the_request_beats_the_planners(run, called):
    drive(run, {"workflow": "tables", "files": ["f2"], "format": "csv"})  # the request says excel
    assert called[0][1]["format"] == "xlsx"


@pytest.mark.parametrize("workflow", ["report", "edit"])
def test_reports_and_edits_are_handed_over(run, called, workflow):
    outcome, _ = drive(run, {"workflow": workflow})
    assert called == [("run_workflow", {"kind": workflow, "instruction": run.request})]
    assert outcome.kind == "handover"


def test_a_question_is_answered_by_search(run, called):
    outcome, _ = drive(run, {"workflow": "answer", "question": "What did John Smith earn?"})
    assert (outcome.kind, outcome.data) == ("answer", {"question": "What did John Smith earn?"})


@pytest.mark.parametrize(
    "reply",
    [
        {"workflow": "answer", "question": ""},
        {"workflow": "answer", "question": "Make a Excel of John  Smith."},  # the request itself is never searched
        {"workflow": "dance"},
        {"workflow": "tables", "files": []},
        "no json at all",
        "",
    ],
)
def test_when_nothing_works_out_the_reply_says_so(run, called, reply):
    outcome, _ = drive(run, reply)
    assert (outcome.kind, outcome.text) == ("done", CANT_WORK_OUT_MESSAGE) and called == []


def test_refs_the_planner_made_up_are_dropped(run, called):
    drive(run, {**SHEET, "files": ["f2", "f99", 7, "/etc/passwd"]})
    assert called[0][1]["refs"] == ["f2"]


def test_a_problem_is_told_without_tool_names(run, monkeypatch):
    def fake(run, name, args):
        if False:
            yield
        return ToolResult("Error: No document mentions Zed. Try another spelling, look with search_files, or ask the user.", failed=True)

    monkeypatch.setattr(fallback, "run_tool", fake)
    outcome, _ = drive(run, SHEET)
    assert outcome.kind == "done" and outcome.text == "I couldn't make that file. No document mentions Zed."
    assert outcome.steps[-1]["state"] == "failed"


def test_a_plan_is_passed_on(run, monkeypatch):
    def fake(run, name, args):
        if False:
            yield
        return ToolResult("30 documents", "plan", {"tool": name, "args": args})

    monkeypatch.setattr(fallback, "run_tool", fake)
    assert drive(run, SHEET)[0].kind == "plan"


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("down"),
        httpx.ReadTimeout("slow"),
        httpx.HTTPStatusError("loading", request=httpx.Request("POST", "http://x"), response=httpx.Response(503)),
    ],
)
def test_a_server_problem_is_not_blamed_on_the_wording(run, called, error):
    with pytest.raises(type(error)):
        drive(run, error)


def test_a_reason_that_names_a_file_is_kept(run):
    assert fallback.user_message("Error: salary_2024.pdf has no tables. Build one from its text with build_spreadsheet instead.") == (
        "I couldn't make that file. salary_2024.pdf has no tables."
    )
